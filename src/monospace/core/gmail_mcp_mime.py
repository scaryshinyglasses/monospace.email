"""Endpoint resolution and Gmail MCP JSON <-> Envelope / RFC822 / Draft conversions."""

from __future__ import annotations

import base64
import mimetypes
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

from monospace.core import compose, mime, policy
from monospace.core.compose import Draft
from monospace.core.config import Account
from monospace.core.store import Envelope, remote_uid

MAX_ATTACH_BYTES = 25 * 1024 * 1024
SYSTEM_LABELS = frozenset({
    "INBOX", "SENT", "DRAFT", "TRASH", "SPAM", "ALL", "UNREAD", "STARRED", "IMPORTANT", "CHAT",
    "CATEGORY_PERSONAL", "CATEGORY_SOCIAL", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS",
})


def resolve_endpoint(acct: Account, source: policy.Source = "human") -> Literal["v1", "v1self"]:
    """Pick Google's Gmail MCP endpoint from the account's policy and caller source.

    * Human actions (TUI, interactive CLI, outbox approval) always get ``v1`` (full toolset).
    * AI actions get ``v1`` when ``ai_send == 'allow'``, and ``v1self`` (no direct send tools)
      when ``ai_send`` is ``'draft'`` or ``'confirm'``.
    * An explicit ``acct.mcp_endpoint`` ('v1' or 'v1self') overrides auto selection.
    """
    if acct.mcp_endpoint in ("v1", "v1self"):
        return acct.mcp_endpoint
    if source == "human" or acct.ai_send == "allow":
        return "v1"
    return "v1self"


def _headers_map(msg: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    raw_headers = msg.get("headers") or (msg.get("payload") or {}).get("headers") or []
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            out[str(k).lower()] = str(v)
    elif isinstance(raw_headers, list):
        for item in raw_headers:
            if isinstance(item, dict) and item.get("name"):
                out[str(item["name"]).lower()] = str(item.get("value", ""))
    return out


def _addr_str(val: Any) -> str:
    if not val:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                name, email = item.get("name", ""), item.get("email") or item.get("address", "")
                parts.append(f"{name} <{email}>" if name and email else email or name)
            else:
                parts.append(str(item))
        return ", ".join(p for p in parts if p)
    if isinstance(val, dict):
        name, email = val.get("name", ""), val.get("email") or val.get("address", "")
        return f"{name} <{email}>" if name and email else email or name
    return str(val)


def _iso_date(msg: dict[str, Any], hdrs: dict[str, str]) -> str:
    raw_date = msg.get("date") or hdrs.get("date") or ""
    if raw_date:
        try:
            return parsedate_to_datetime(str(raw_date)).isoformat()
        except (TypeError, ValueError):
            try:
                return datetime.fromisoformat(str(raw_date).replace("Z", "+00:00")).isoformat()
            except ValueError:
                pass
    ms = msg.get("internalDate")
    if ms is not None:
        try:
            return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()
        except (TypeError, ValueError):
            pass
    return ""


def _decode_b64(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return base64.b64decode(padded.encode("ascii"))


def _extract_parts(msg: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    text = str(msg.get("textBody") or msg.get("plainTextBody") or msg.get("body") or "")
    html = str(msg.get("htmlBody") or msg.get("html") or "")
    attachments: list[dict[str, Any]] = []
    for att in msg.get("attachments") or []:
        if isinstance(att, dict):
            attachments.append(att)

    def walk(part: dict[str, Any]) -> None:
        nonlocal text, html
        mtype = str(part.get("mimeType") or "").lower()
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        data = body.get("data")
        filename = part.get("filename") or ""
        if filename:
            attachments.append({
                "filename": filename,
                "mimeType": mtype or "application/octet-stream",
                "data": data or "",
                "size": body.get("size", 0),
                "attachmentId": body.get("attachmentId", ""),
            })
        elif data and mtype == "text/plain" and not text:
            text = _decode_b64(str(data)).decode("utf-8", errors="replace")
        elif data and mtype == "text/html" and not html:
            html = _decode_b64(str(data)).decode("utf-8", errors="replace")
        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                walk(sub)

    payload = msg.get("payload")
    if isinstance(payload, dict):
        walk(payload)
    return text, html, attachments


def message_labels(msg: dict[str, Any]) -> list[str]:
    raw = msg.get("labelIds") or msg.get("labels") or []
    out = []
    for item in raw:
        if isinstance(item, dict):
            val = item.get("id") or item.get("name") or ""
        else:
            val = str(item)
        if val:
            out.append(str(val))
    return out


def message_to_envelope(account: str, folder: str, msg: dict[str, Any], *, draft_id: str = "") -> Envelope:
    hdrs = _headers_map(msg)
    rid = str(msg.get("id") or msg.get("messageId") or "")
    tid = str(msg.get("threadId") or "")
    labels = set(message_labels(msg))
    flags: list[str] = []
    if "UNREAD" not in labels:
        flags.append("\\Seen")
    if "STARRED" in labels:
        flags.append("\\Flagged")
    if "DRAFT" in labels or draft_id:
        flags.append("\\Draft")
    sender = _addr_str(msg.get("from") or hdrs.get("from") or "")
    to = _addr_str(msg.get("to") or hdrs.get("to") or "")
    cc = _addr_str(msg.get("cc") or hdrs.get("cc") or "")
    recipients = ", ".join(p for p in (to, cc) if p)
    _text, _html, atts = _extract_parts(msg)
    return Envelope(
        account=account, folder=folder, uid=remote_uid(rid or draft_id or "0"),
        subject=str(msg.get("subject") or hdrs.get("subject") or ""),
        sender=sender, recipients=recipients, date=_iso_date(msg, hdrs),
        flags=sorted(flags), size=int(msg.get("sizeEstimate") or msg.get("size") or 0),
        has_attachments=bool(atts or msg.get("hasAttachments")),
        snippet=str(msg.get("snippet") or "")[:200],
        message_id=str(msg.get("rfc822MessageId") or hdrs.get("message-id") or (f"<{rid}@gmail.mcp>" if rid else "")).strip(),
        remote_id=rid, thread_id=tid, draft_id=draft_id or str(msg.get("draftId") or ""),
    )


def message_to_raw_rfc822(msg: dict[str, Any]) -> bytes:
    """Synthesize a standard RFC822 MIME message so ``mime.parse()`` and TUI/FTS work identically."""
    hdrs = _headers_map(msg)
    text, html, atts = _extract_parts(msg)
    em = EmailMessage()
    for header, key in (
        ("From", "from"), ("To", "to"), ("Cc", "cc"), ("Bcc", "bcc"),
        ("Subject", "subject"), ("Date", "date"),
        ("In-Reply-To", "in-reply-to"), ("References", "references"),
        ("X-Monospace-Send-At", "x-monospace-send-at"),
    ):
        val = _addr_str(msg.get(key)) if key in ("from", "to", "cc", "bcc") else (msg.get(key) or hdrs.get(key))
        if val:
            em[header] = str(val)
    rid = str(msg.get("id") or msg.get("messageId") or "")
    mid = str(msg.get("rfc822MessageId") or hdrs.get("message-id") or (f"<{rid}@gmail.mcp>" if rid else "")).strip()
    if mid:
        em["Message-ID"] = mid
    em.set_content(text or ("(no plain text)" if not html else ""))
    if html:
        em.add_alternative(html, subtype="html")
    for att in atts:
        raw_data = att.get("data") or att.get("content") or ""
        if not raw_data:
            continue
        blob = _decode_b64(str(raw_data))
        ctype = str(att.get("mimeType") or "application/octet-stream")
        maintype, _, subtype = ctype.partition("/")
        em.add_attachment(blob, maintype=maintype or "application", subtype=subtype or "octet-stream",
                          filename=str(att.get("filename") or "attachment"))
    return em.as_bytes()


def draft_to_mcp_args(acct: Account, draft: Draft, *, untrusted: bool = False,
                      reply_thread_id: str = "", reply_message_id: str = "") -> dict[str, Any]:
    """Convert a ``Draft`` to Gmail MCP ``send_message`` / ``create_draft`` arguments."""
    if draft.inline_images:
        raise ValueError(
            "Gmail MCP does not support inline cid: images yet — attach them as regular files "
            "or switch this account to legacy IMAP (`transport=imap`)."
        )
    built = compose.build(draft, acct.from_header, signature=acct.signature, untrusted=untrusted)
    parsed = mime.parse(built.as_bytes())
    args: dict[str, Any] = {
        "to": list(draft.to),
        "subject": draft.subject,
        "body": parsed.text,
    }
    if draft.cc:
        args["cc"] = list(draft.cc)
    if draft.bcc:
        args["bcc"] = list(draft.bcc)
    if parsed.html:
        args["htmlBody"] = parsed.html
    tid = reply_thread_id or draft.reply_thread_id
    rmid = reply_message_id or draft.reply_remote_id
    if tid:
        args["replyThreadId"] = tid
    if rmid:
        args["replyToMessageId"] = rmid
    if draft.attachments:
        total = 0
        encoded = []
        for path_str in draft.attachments:
            p = Path(path_str)
            data = p.read_bytes()
            total += len(data)
            if total > MAX_ATTACH_BYTES:
                raise ValueError("total attachment size exceeds Gmail MCP 25 MB limit")
            ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
            encoded.append({
                "filename": p.name,
                "mimeType": ctype,
                "content": base64.b64encode(data).decode("ascii"),
            })
        args["attachments"] = encoded
    return args
