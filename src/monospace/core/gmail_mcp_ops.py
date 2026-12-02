"""Service-level operations for ``transport == 'gmail_mcp'`` accounts.

Kept separate from ``service.py`` so every core module stays well under the 350-line limit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from monospace.core import policy
from monospace.core.compose import Draft
from monospace.core.config import Account
from monospace.core.gmail_mcp_client import ElicitationRequiredError, GmailMcpError
from monospace.core.gmail_mcp_mime import draft_to_mcp_args

if TYPE_CHECKING:
    from monospace.core.service import SendResult, Service
    from monospace.core.store import Envelope
    from monospace.core.sync import SyncStats


def _err(msg: str) -> Exception:
    from monospace.core.service import ServiceError

    return ServiceError(msg)


def _wrap_mcp(exc: Exception) -> Exception:
    if isinstance(exc, ElicitationRequiredError):
        return _err(
            f"Google Gmail MCP requested interactive approval: {exc}. "
            "Approve in Google Workspace or save a draft (`ai_send=draft`)."
        )
    if isinstance(exc, (GmailMcpError, ValueError, OSError)):
        return _err(str(exc))
    return exc


def sync_account(svc: "Service", acct: Account, folders: list[str] | None, all_folders: bool,
                 stats: "SyncStats", *, source: policy.Source = "human") -> None:
    try:
        with svc.gmail_mcp_session(acct, source=source) as sess:
            names = sess.sync_folder_list(svc.store, acct.name)
            wanted = names if all_folders else [svc.resolve_folder(acct, f) for f in (folders or ["INBOX"])]
            for name in wanted:
                if name not in names:
                    stats.errors.append(f"{acct.name}: no folder {name!r}")
                    continue
                new, removed = sess.sync_folder(
                    svc.store, acct.name, name, tag_mode=acct.tags, retention_days=acct.cache_retention_days
                )
                stats.folders += 1
                stats.new += new
                stats.removed += removed
    except Exception as exc:
        stats.errors.append(f"{acct.name}: {exc}")


def fetch_raw(svc: "Service", acct: Account, env: "Envelope") -> bytes:
    if not env.remote_id:
        raise _err(f"message {env.id} has no Gmail remote_id (run `monospace sync`?)")
    try:
        with svc.gmail_mcp_session(acct) as sess:
            return sess.body(env.remote_id)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc


def mark(svc: "Service", acct: Account, env: "Envelope", *,
         read: bool | None = None, flagged: bool | None = None) -> "Envelope":
    add, remove = [], []
    for flag, want in (("\\Seen", read), ("\\Flagged", flagged)):
        if want is True:
            add.append(flag)
        elif want is False:
            remove.append(flag)
    try:
        with svc.gmail_mcp_session(acct) as sess:
            sess.mark(env.remote_id, read=read, flagged=flagged)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    flags = (set(env.flags) | set(add)) - set(remove)
    svc.store.set_flags(env.id, sorted(flags))
    svc.store.recount(env.account, env.folder)
    return svc.envelope(env.id)


def move(svc: "Service", acct: Account, env: "Envelope", target: str) -> str:
    try:
        with svc.gmail_mcp_session(acct) as sess:
            sess.move(env.remote_id, env.folder, target)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    svc.store.delete_uids(env.account, env.folder, [env.uid])
    svc.store.recount(env.account, env.folder)
    return target


def _sync_draft_result(svc: "Service", acct: Account, res_payload: dict, detail: str,
                       *, source: policy.Source) -> tuple["SendResult", str]:
    from monospace.core.service import SendResult

    folder = acct.folder("drafts")
    draft_did = str(res_payload.get("id") or res_payload.get("draftId") or "")
    msg_obj = res_payload.get("message") if isinstance(res_payload.get("message"), dict) else {}
    remote_mid = str(msg_obj.get("id") or res_payload.get("messageId") or "")
    local_id: int | None = None
    found_mid = ""
    try:
        with svc.gmail_mcp_session(acct, source=source) as sess:
            sess.sync_folder(svc.store, acct.name, folder, prefetch=0, tag_mode=acct.tags,
                             retention_days=acct.cache_retention_days)
        env = svc.store.by_remote_id(acct.name, folder, remote_mid) if remote_mid else None
        if env is None and draft_did:
            for item in svc.store.list(acct.name, folder, limit=25):
                if item.draft_id == draft_did:
                    env = item
                    break
        if env is not None:
            local_id, found_mid = env.id, env.message_id
    except Exception:
        pass
    return SendResult("drafted", acct.name, detail, draft_id=local_id), found_mid or (
        f"<{remote_mid or draft_did}@gmail.mcp>" if (remote_mid or draft_did) else ""
    )


def save_draft(svc: "Service", acct: Account, draft: Draft, *, source: policy.Source,
               reply_thread_id: str = "", reply_message_id: str = "") -> tuple["SendResult", str]:
    try:
        args = draft_to_mcp_args(acct, draft, untrusted=source == "ai",
                                 reply_thread_id=reply_thread_id, reply_message_id=reply_message_id)
        with svc.gmail_mcp_session(acct, source=source) as sess:
            created = sess.create_draft(args)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    return _sync_draft_result(svc, acct, created, f"saved to {acct.folder('drafts')}", source=source)


def update_draft(svc: "Service", acct: Account, env: "Envelope", draft: Draft, *,
                 source: policy.Source) -> tuple["SendResult", str]:
    try:
        args = draft_to_mcp_args(acct, draft, untrusted=source == "ai")
        with svc.gmail_mcp_session(acct, source=source) as sess:
            if env.draft_id:
                updated = sess.update_draft(env.draft_id, args)
            else:
                updated = sess.create_draft(args)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    return _sync_draft_result(svc, acct, updated, f"updated draft in {env.folder}", source=source)


def delete_draft(svc: "Service", acct: Account, env: "Envelope") -> None:
    if not env.draft_id:
        raise _err(f"draft {env.id} has no Gmail draft_id (run `monospace sync`?)")
    try:
        with svc.gmail_mcp_session(acct) as sess:
            sess.delete_draft(env.draft_id)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    svc.store.delete_uids(env.account, env.folder, [env.uid])
    svc.store.recount(env.account, env.folder)


def send_message(svc: "Service", acct: Account, draft: Draft, *, source: policy.Source = "human",
                 untrusted: bool = False, reply_thread_id: str = "",
                 reply_message_id: str = "") -> tuple["SendResult", str]:
    from monospace.core.service import SendResult

    rcpts = draft.recipients()
    if not rcpts:
        raise _err("no recipients")
    try:
        args = draft_to_mcp_args(acct, draft, untrusted=untrusted,
                                 reply_thread_id=reply_thread_id, reply_message_id=reply_message_id)
        with svc.gmail_mcp_session(acct, source=source) as sess:
            sent = sess.send_message(args)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    rid = str(sent.get("id") or sent.get("messageId") or "")
    mid = f"<{rid}@gmail.mcp>" if rid else ""
    return SendResult("sent", acct.name, f"sent to {', '.join(rcpts)}"), mid


def change_tags(svc: "Service", acct: Account, env: "Envelope", tags: list[str], *, add: bool) -> None:
    try:
        with svc.gmail_mcp_session(acct) as sess:
            sess.change_tags(env.remote_id, tags, add=add)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc


def create_folder(svc: "Service", acct: Account, name: str) -> list[dict]:
    try:
        with svc.gmail_mcp_session(acct) as sess:
            existing = sess.sync_folder_list(svc.store, acct.name)
            if name in existing:
                raise _err(f"folder {name!r} already exists")
            sess.create_folder(name)
            sess.sync_folder_list(svc.store, acct.name)
    except Exception as exc:
        raise _wrap_mcp(exc) from exc
    return svc.folders(acct.name)


def sync_delivery_folders(svc: "Service", acct: Account, draft_mid: str, sent_mid: str) -> tuple[str, bool, list[str]]:
    synced_draft, sent_synced, errors = "", False, []
    try:
        with svc.gmail_mcp_session(acct, source="human") as sess:
            if draft_mid:
                folder = acct.folder("drafts")
                env = svc.store.by_message_id(acct.name, folder, draft_mid)
                if env and env.draft_id and sess.client.has_tool("delete_draft"):
                    sess.delete_draft(env.draft_id)
                sess.sync_folder(svc.store, acct.name, folder, prefetch=0, tag_mode=acct.tags,
                                 retention_days=acct.cache_retention_days)
                synced_draft = draft_mid
            if sent_mid:
                sess.sync_folder(svc.store, acct.name, acct.folder("sent"), prefetch=0, tag_mode=acct.tags,
                                 retention_days=acct.cache_retention_days)
                sent_synced = True
    except Exception as exc:
        errors.append(f"Gmail MCP sync failed: {exc}")
    return synced_draft, sent_synced, errors
