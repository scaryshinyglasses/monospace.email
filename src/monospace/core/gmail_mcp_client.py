"""Synchronous Streamable HTTP MCP JSON-RPC client for Google's Gmail MCP server.

Speaks MCP over HTTPS to ``https://gmailmcp.googleapis.com/mcp/v1`` (full toolset) and
``https://gmailmcp.googleapis.com/mcp/v1self`` (self-mode, no form elicitation).
Uses ``httpx`` (already a core dependency) so it works cleanly in worker threads.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

BASE_URL = "https://gmailmcp.googleapis.com/mcp"
PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "monospace.email", "version": "0.1.0"}


class GmailMcpError(Exception):
    pass


class ElicitationRequiredError(GmailMcpError):
    """Raised when Google's Gmail MCP server requests interactive form-elicitation approval."""

    def __init__(self, message: str, schema: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.schema = schema or {}


def _parse_sse(text: str, req_id: int) -> dict[str, Any]:
    """Parse Streamable HTTP ``text/event-stream`` frames, detecting elicitation requests."""
    events: list[dict[str, Any]] = []
    buf: list[str] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            buf.append(line[5:].lstrip())
        elif not line.strip() and buf:
            raw = "\n".join(buf).strip()
            buf.clear()
            if raw and raw != "[DONE]":
                try:
                    events.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
    if buf:
        raw = "\n".join(buf).strip()
        if raw and raw != "[DONE]":
            try:
                events.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
    for ev in events:
        if ev.get("method") == "elicitation/create":
            params = ev.get("params") or {}
            msg = str(params.get("message") or "Google Gmail MCP requested interactive user approval")
            raise ElicitationRequiredError(msg, params.get("requestedSchema"))
    for ev in events:
        if ev.get("id") == req_id:
            return ev
    if events:
        return events[-1]
    raise GmailMcpError("empty SSE response from Gmail MCP server")


def _extract_tool_payload(result: dict[str, Any]) -> Any:
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
        detail = " ".join(t for t in texts if t).strip() or json.dumps(result)
        if "elicitation" in detail.lower() or "approval required" in detail.lower():
            raise ElicitationRequiredError(detail)
        raise GmailMcpError(detail)
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    content = result.get("content") or []
    texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except json.JSONDecodeError:
            return {"text": texts[0]}
    if texts:
        parsed = []
        for t in texts:
            try:
                parsed.append(json.loads(t))
            except json.JSONDecodeError:
                parsed.append(t)
        return parsed[0] if len(parsed) == 1 else {"items": parsed}
    return result


class GmailMcpClient:
    def __init__(self, access_token: str, endpoint: str = "v1", *, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None, base_url: str = BASE_URL) -> None:
        self.access_token = access_token
        self.endpoint = endpoint
        self.url = f"{base_url.rstrip('/')}/{endpoint}"
        self.timeout = timeout
        self._transport = transport
        self._http: httpx.Client | None = None
        self._session_id: str | None = None
        self._next_id = 0
        self._tools: set[str] | None = None
        self._initialized = False

    def __enter__(self) -> "GmailMcpClient":
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def open(self) -> None:
        if self._http is None:
            self._http = httpx.Client(timeout=self.timeout, transport=self._transport)
        if not self._initialized:
            self.initialize()

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None
        self._initialized = False
        self._session_id = None

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _post(self, payload: dict[str, Any], *, expect_response: bool = True) -> dict[str, Any]:
        if self._http is None:
            raise GmailMcpError("Gmail MCP client is not open")
        try:
            resp = self._http.post(self.url, headers=self._headers(), json=payload)
        except httpx.HTTPError as exc:
            raise GmailMcpError(f"Gmail MCP network error: {exc}") from exc
        sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
        if sid:
            self._session_id = sid
        if resp.status_code == 401:
            raise GmailMcpError("Gmail MCP authentication failed (401) — run `monospace account login`")
        if resp.status_code == 403:
            raise GmailMcpError(
                f"Gmail MCP forbidden (403): ensure Gmail MCP API (gmailmcp.googleapis.com) is enabled "
                f"and re-authenticate (`monospace account login`). Detail: {resp.text[:240]}"
            )
        if resp.status_code >= 400:
            raise GmailMcpError(f"Gmail MCP HTTP {resp.status_code}: {resp.text[:300]}")
        if not expect_response or resp.status_code == 202 or not resp.content:
            return {}
        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            return _parse_sse(resp.text, int(payload.get("id", 0)))
        try:
            return resp.json()
        except ValueError as exc:
            raise GmailMcpError(f"invalid JSON from Gmail MCP server: {exc}") from exc

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            body["params"] = params
        data = self._post(body)
        if "error" in data and data["error"] is not None:
            err = data["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            if "elicitation" in msg.lower():
                raise ElicitationRequiredError(msg)
            raise GmailMcpError(f"Gmail MCP {method} error: {msg}")
        return data.get("result") or {}

    def initialize(self) -> dict[str, Any]:
        res = self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": CLIENT_INFO,
        })
        self._initialized = True
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
        except GmailMcpError:
            pass
        return res

    def list_tools(self) -> set[str]:
        if self._tools is not None:
            return set(self._tools)
        found: set[str] = set()
        cursor: str | None = None
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            res = self._rpc("tools/list", params)
            for item in res.get("tools") or []:
                if isinstance(item, dict) and item.get("name"):
                    found.add(str(item["name"]))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        self._tools = found
        return set(found)

    def has_tool(self, name: str) -> bool:
        return name in self.list_tools()

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        return _extract_tool_payload(res)
