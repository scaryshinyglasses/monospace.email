"""Tests for Google Gmail MCP transport, endpoint policy, MIME bridge, 30-day retention & Service."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from monospace.core import accounts, config, mime
from monospace.core.auth import gmail, tokens
from monospace.core.compose import Draft
from monospace.core.gmail_mcp import (
    ElicitationRequiredError,
    GmailMcpClient,
    GmailMcpSession,
)
from monospace.core.gmail_mcp_mime import (
    draft_to_mcp_args,
    message_to_envelope,
    message_to_raw_rfc822,
    resolve_endpoint,
)
from monospace.core.service import Service, ServiceError
from monospace.core.store import Envelope, Store, remote_uid


class FakeGmailMcpBackend:
    """In-memory fake behind httpx.MockTransport simulating gmailmcp.googleapis.com."""

    def __init__(self, *, sse: bool = False, elicitation_on_send: bool = False, has_delete_draft: bool = True) -> None:
        self.sse = sse
        self.elicitation_on_send = elicitation_on_send
        self.has_delete_draft = has_delete_draft
        self.calls: list[tuple[str, str, dict]] = []  # (endpoint, tool_name, args)
        self.labels = [
            {"id": "INBOX", "name": "INBOX"},
            {"id": "SENT", "name": "SENT"},
            {"id": "DRAFT", "name": "DRAFT"},
            {"id": "TRASH", "name": "TRASH"},
            {"id": "SPAM", "name": "SPAM"},
            {"id": "Label_1", "name": "Work"},
        ]
        now_iso = datetime.now(timezone.utc).isoformat()
        self.messages: dict[str, dict] = {
            "m1": {
                "id": "m1",
                "threadId": "t1",
                "from": "Alice <alice@example.com>",
                "to": "me@gmail.com",
                "subject": "Quarterly report",
                "date": now_iso,
                "rfc822MessageId": "<m1@example.com>",
                "snippet": "Please check the numbers",
                "textBody": "Please check the numbers.",
                "htmlBody": "<p>Please check the <b>numbers</b>.</p>",
                "labelIds": ["INBOX", "UNREAD", "Label_1"],
            }
        }
        self.drafts: dict[str, dict] = {}
        self.sent: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-token"
        endpoint = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode())
        method = body.get("method")
        req_id = body.get("id")
        if method == "notifications/initialized":
            return httpx.Response(202, headers={"Mcp-Session-Id": "sess-1"})
        if method == "initialize":
            return self._reply(req_id, {"protocolVersion": "2025-06-18", "capabilities": {}}, sid="sess-1")
        if method == "tools/list":
            tools = ["list_labels", "create_label", "search_threads", "get_thread", "get_message",
                     "label_message", "unlabel_message", "trash_message", "mark_message_spam",
                     "list_drafts", "get_draft", "create_draft", "update_draft"]
            if endpoint == "v1":
                tools += ["send_message", "reply", "forward"]
            if self.has_delete_draft:
                tools.append("delete_draft")
            return self._reply(req_id, {"tools": [{"name": t} for t in tools]})
        if method == "tools/call":
            name = body["params"]["name"]
            args = body["params"].get("arguments") or {}
            self.calls.append((endpoint, name, args))
            return self._tool(req_id, endpoint, name, args)
        return self._reply(req_id, {}, error={"code": -32601, "message": f"unknown {method}"})

    def _reply(self, req_id: int, result: dict, *, error: dict | None = None, sid: str = "") -> httpx.Response:
        headers = {"Mcp-Session-Id": sid} if sid else {}
        payload = {"jsonrpc": "2.0", "id": req_id, "error": error} if error else {"jsonrpc": "2.0", "id": req_id, "result": result}
        if self.sse:
            return httpx.Response(200, headers={**headers, "Content-Type": "text/event-stream"},
                                  text=f"data: {json.dumps(payload)}\n\n")
        return httpx.Response(200, headers={**headers, "Content-Type": "application/json"}, json=payload)

    def _tool(self, req_id: int, endpoint: str, name: str, args: dict) -> httpx.Response:
        if name == "list_labels":
            return self._ok(req_id, {"labels": list(self.labels)})
        if name == "create_label":
            lid = f"Label_{len(self.labels) + 1}"
            self.labels.append({"id": lid, "name": args["name"]})
            return self._ok(req_id, {"id": lid, "name": args["name"]})
        if name == "search_threads":
            q = args.get("query", "")
            matched = []
            for m in self.messages.values():
                lbs = set(m["labelIds"])
                if q == "in:inbox" and "INBOX" not in lbs:
                    continue
                if q == "in:sent" and "SENT" not in lbs:
                    continue
                if q == "in:trash" and "TRASH" not in lbs:
                    continue
                matched.append({"id": m["threadId"], "messages": [m]})
            return self._ok(req_id, {"threads": matched})
        if name == "get_message":
            return self._ok(req_id, self.messages[args["messageId"]])
        if name == "label_message":
            m = self.messages[args["messageId"]]
            for lid in args["labelIds"]:
                if lid not in m["labelIds"]:
                    m["labelIds"].append(lid)
            return self._ok(req_id, {"ok": True})
        if name == "unlabel_message":
            m = self.messages[args["messageId"]]
            m["labelIds"] = [x for x in m["labelIds"] if x not in set(args["labelIds"])]
            return self._ok(req_id, {"ok": True})
        if name == "trash_message":
            m = self.messages[args["messageId"]]
            m["labelIds"] = [x for x in m["labelIds"] if x != "INBOX"] + ["TRASH"]
            return self._ok(req_id, {"ok": True})
        if name == "list_drafts":
            return self._ok(req_id, {"drafts": list(self.drafts.values())})
        if name == "get_draft":
            return self._ok(req_id, self.drafts[args["draftId"]])
        if name == "create_draft":
            did = f"d{len(self.drafts) + 1}"
            mid = f"dm{len(self.drafts) + 1}"
            msg = {"id": mid, "threadId": args.get("replyThreadId", "td1"), "from": "me@gmail.com",
                   "to": ", ".join(args.get("to", [])), "subject": args.get("subject", ""),
                   "textBody": args.get("body", ""), "htmlBody": args.get("htmlBody", ""),
                   "date": datetime.now(timezone.utc).isoformat(), "labelIds": ["DRAFT"]}
            self.drafts[did] = {"id": did, "message": msg}
            return self._ok(req_id, self.drafts[did])
        if name == "update_draft":
            did = args["draftId"]
            d = self.drafts[did]
            d["message"]["subject"] = args.get("subject", d["message"]["subject"])
            d["message"]["textBody"] = args.get("body", d["message"]["textBody"])
            d["message"]["htmlBody"] = args.get("htmlBody", d["message"]["htmlBody"])
            return self._ok(req_id, d)
        if name == "delete_draft":
            self.drafts.pop(args["draftId"], None)
            return self._ok(req_id, {"deleted": True})
        if name == "send_message":
            if self.elicitation_on_send:
                ev = {"jsonrpc": "2.0", "method": "elicitation/create",
                      "params": {"message": "Approve external email send?"}}
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                      text=f"data: {json.dumps(ev)}\n\n")
            self.sent.append(args)
            return self._ok(req_id, {"id": f"s{len(self.sent)}", "threadId": "ts1"})
        return self._reply(req_id, {}, error={"code": -32601, "message": f"unknown tool {name}"})

    def _ok(self, req_id: int, obj: dict) -> httpx.Response:
        return self._reply(req_id, {"content": [{"type": "text", "text": json.dumps(obj)}]})


def _make_service(tmp_path, backend: FakeGmailMcpBackend, *, ai_send: str = "draft", mcp_endpoint: str = "auto") -> Service:
    acct = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True,
                                      ai_send=ai_send, mcp_endpoint=mcp_endpoint)
    cfg = config.Config(accounts=[acct], path=tmp_path / "config.toml")
    store = Store(tmp_path / "cache.db")
    transport = httpx.MockTransport(backend.handler)

    def factory(a, cred, endpoint):
        return GmailMcpSession(a, cred, endpoint=endpoint,
                               client=GmailMcpClient(cred.secret, endpoint=endpoint, transport=transport))

    return Service(cfg, store, gmail_mcp_factory=factory,
                   credentials=lambda a: tokens.Credential("xoauth2", a.email, "test-token"))


def test_endpoint_resolution_policy():
    draft_acct = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True, ai_send="draft")
    confirm_acct = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True, ai_send="confirm")
    allow_acct = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True, ai_send="allow")
    assert resolve_endpoint(draft_acct, "human") == "v1"
    assert resolve_endpoint(draft_acct, "ai") == "v1self"
    assert resolve_endpoint(confirm_acct, "human") == "v1"
    assert resolve_endpoint(confirm_acct, "ai") == "v1self"
    assert resolve_endpoint(allow_acct, "ai") == "v1"
    pinned = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True, mcp_endpoint="v1self")
    assert resolve_endpoint(pinned, "human") == "v1self"


def test_oauth_scopes_least_privilege():
    mcp = gmail.scopes_for("gmail_mcp")
    assert "https://mail.google.com/" not in mcp
    assert "https://www.googleapis.com/auth/gmail.modify" in mcp
    assert "https://www.googleapis.com/auth/gmail.send" in mcp
    assert "https://www.googleapis.com/auth/gmail.compose" in mcp
    assert gmail.scopes_for("imap") == ["https://mail.google.com/"]


def test_mime_bridge_roundtrip_and_inline_guard(tmp_path):
    raw_msg = {
        "id": "m99", "threadId": "t99", "from": "Bob <bob@example.com>", "to": "me@gmail.com",
        "subject": "Hello", "date": "Wed, 02 Dec 2026 10:00:00 +0000",
        "textBody": "Hi there", "htmlBody": "<p>Hi <b>there</b></p>",
        "attachments": [{"filename": "note.txt", "mimeType": "text/plain",
                         "data": base64.b64encode(b"hello").decode()}],
        "labelIds": ["INBOX", "STARRED"],
    }
    env = message_to_envelope("g", "INBOX", raw_msg)
    assert env.remote_id == "m99" and env.thread_id == "t99"
    assert not env.unread and env.flagged and env.has_attachments
    pm = mime.parse(message_to_raw_rfc822(raw_msg))
    assert "Hi there" in pm.text and "<b>there</b>" in pm.html
    assert len(pm.attachments) == 1 and pm.attachments[0].data == b"hello"

    acct = config.account_from_preset("g", "me@gmail.com", "gmail", use_oauth=True)
    with pytest.raises(ValueError, match="inline cid:"):
        draft_to_mcp_args(acct, Draft(to=["a@b.com"], subject="x", body="hi", inline_images={"logo": "a.png"}))


def test_gmail_mcp_end_to_end_sync_triage_tags_drafts_and_send(tmp_path):
    backend = FakeGmailMcpBackend(sse=True)
    svc = _make_service(tmp_path, backend, ai_send="draft")

    stats = svc.sync("g", ["INBOX"])
    assert stats.errors == [] and stats.new == 1
    envs = svc.list("g", "INBOX")
    assert len(envs) == 1 and envs[0].subject == "Quarterly report" and envs[0].tags == ["Work"]

    # Read, mark read + star, add/remove tag
    _, pm = svc.read(envs[0].id)
    assert "Please check the numbers" in pm.text
    updated = svc.mark(envs[0].id, read=True, flagged=True)
    assert not updated.unread and updated.flagged
    tagged = svc.add_tags(envs[0].id, ["Urgent"])
    assert "Urgent" in tagged.tags
    untagged = svc.remove_tags(envs[0].id, ["Urgent"])
    assert "Urgent" not in untagged.tags

    # AI send under ai_send=draft uses /mcp/v1self and saves a draft
    res = svc.submit("g", Draft(to=["bob@example.com"], subject="Hi", body="Hello"), source="ai")
    assert res.status == "drafted" and res.draft_id is not None
    assert any(ep == "v1self" and tool == "create_draft" for ep, tool, _ in backend.calls)

    # Update & delete draft
    up = svc.update_draft(res.draft_id, subject="Hi updated", source="human")
    assert up.status == "drafted" and up.draft_id is not None
    svc.delete_draft(up.draft_id)
    assert svc.list("g", "drafts") == []

    # Human send always uses /mcp/v1
    sent = svc.send_now("g", Draft(to=["bob@example.com"], subject="Direct", body="Body"), source="human")
    assert sent.status == "sent" and len(backend.sent) == 1
    assert any(ep == "v1" and tool == "send_message" for ep, tool, _ in backend.calls)

    # Archive & trash
    svc.archive(envs[0].id)
    assert "INBOX" not in backend.messages["m1"]["labelIds"]


def test_gmail_mcp_confirm_outbox_and_elicitation(tmp_path):
    backend = FakeGmailMcpBackend(elicitation_on_send=True)
    svc = _make_service(tmp_path, backend, ai_send="confirm")
    queued = svc.submit("g", Draft(to=["bob@example.com"], subject="Need approval", body="Hi"), source="ai")
    assert queued.status == "queued" and queued.outbox_id is not None
    # Approving triggers /mcp/v1 send; server elicitation surfaces cleanly as ServiceError
    with pytest.raises(ServiceError, match="interactive approval"):
        svc.outbox_approve(queued.outbox_id)


def test_30_day_cache_retention_prunes_old_messages(tmp_path):
    store = Store(tmp_path / "cache.db")
    old_date = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    new_date = datetime.now(timezone.utc).isoformat()
    old_id = store.upsert_envelope(Envelope(account="g", folder="INBOX", uid=remote_uid("old"),
                                            remote_id="old", subject="Old", date=old_date))
    new_id = store.upsert_envelope(Envelope(account="g", folder="INBOX", uid=remote_uid("new"),
                                            remote_id="new", subject="New", date=new_date))
    store.put_body(old_id, b"old raw", "old text")
    store.put_body(new_id, b"new raw", "new text")
    pruned = store.prune_older_than("g", 30)
    assert pruned == 1
    assert store.get(old_id) is None and store.body(old_id) is None
    assert store.get(new_id) is not None and store.body(new_id) == b"new raw"


def test_prepare_migrate_legacy_imap_account():
    legacy = config.account_from_preset("work", "me@company.com", "gmail", use_oauth=True, transport="imap")
    legacy.folders = {"drafts": "[Gmail]/Drafts", "sent": "[Gmail]/Sent Mail"}
    accounts.prepare_migrate_gmail_mcp(legacy)
    assert legacy.transport == "gmail_mcp"
    assert legacy.auth == "gmail_oauth"
    assert legacy.folder("drafts") == "DRAFT" and legacy.folder("sent") == "SENT"


def test_cold_cli_import_has_no_circular_imports():
    import subprocess
    import sys

    res = subprocess.run([sys.executable, "-c", "import monospace.cli.main"], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
