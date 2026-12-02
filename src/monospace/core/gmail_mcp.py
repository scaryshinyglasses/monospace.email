"""High-level Gmail MCP mailbox session over Google's managed ``gmailmcp.googleapis.com`` server."""

from __future__ import annotations

import json
from typing import Any

from monospace.core import sync as syncmod
from monospace.core.auth.tokens import Credential
from monospace.core.config import Account, GMAIL_MCP_FOLDERS
from monospace.core.gmail_mcp_client import ElicitationRequiredError, GmailMcpClient, GmailMcpError
from monospace.core.gmail_mcp_mime import (
    SYSTEM_LABELS,
    message_labels,
    message_to_envelope,
    message_to_raw_rfc822,
)
from monospace.core.store import Folder, Store
from monospace.core.tags import tags_from_labels

CORE_FOLDERS: list[tuple[str, list[str]]] = [
    ("INBOX", []),
    ("DRAFT", ["\\Drafts"]),
    ("SENT", ["\\Sent"]),
    ("TRASH", ["\\Trash"]),
    ("SPAM", ["\\Junk"]),
    ("ALL", ["\\All"]),
]
FOLDER_QUERIES: dict[str, str] = {
    "INBOX": "in:inbox",
    "SENT": "in:sent",
    "DRAFT": "in:drafts",
    "TRASH": "in:trash",
    "SPAM": "in:spam",
    "ALL": "",
}


def _items(payload: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for k in keys:
            val = payload.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


class GmailMcpSession:
    def __init__(self, acct: Account, cred: Credential, *, endpoint: str = "v1", timeout: float = 30.0,
                 client: GmailMcpClient | None = None) -> None:
        self.acct = acct
        self.cred = cred
        self.endpoint = endpoint
        self.timeout = timeout
        self._client = client or GmailMcpClient(cred.secret, endpoint=endpoint, timeout=timeout)
        self._label_id_to_name: dict[str, str] = {}
        self._label_name_to_id: dict[str, str] = {}

    def __enter__(self) -> "GmailMcpSession":
        self._client.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    @property
    def client(self) -> GmailMcpClient:
        return self._client

    def verify(self) -> dict[str, Any]:
        tools = self._client.list_tools()
        labels = self.list_labels()
        return {
            "folders": len(labels),
            "tools": len(tools),
            "endpoint": self.endpoint,
            "roles": dict(GMAIL_MCP_FOLDERS),
        }

    # ---- labels / folders ----------------------------------------------
    def list_labels(self) -> list[dict[str, Any]]:
        res = self._client.call_tool("list_labels", {})
        labels = _items(res, "labels", "items")
        self._label_id_to_name.clear()
        self._label_name_to_id.clear()
        for lb in labels:
            lid = str(lb.get("id") or "")
            name = str(lb.get("name") or lid)
            if lid:
                self._label_id_to_name[lid] = name
                self._label_name_to_id[name.casefold()] = lid
                self._label_name_to_id[lid.casefold()] = lid
        return labels

    def _ensure_labels(self) -> None:
        if not self._label_id_to_name:
            self.list_labels()

    def resolve_label_id(self, name: str, *, create: bool = False) -> str:
        upper = name.upper()
        if upper in SYSTEM_LABELS:
            return upper
        self._ensure_labels()
        hit = self._label_name_to_id.get(name.casefold())
        if hit:
            return hit
        if not create:
            raise GmailMcpError(f"no Gmail label named {name!r}")
        created = self._client.call_tool("create_label", {"name": name})
        lid = str((created.get("label") if isinstance(created, dict) and isinstance(created.get("label"), dict)
                   else created).get("id") or name) if isinstance(created, dict) else name
        self._label_id_to_name[lid] = name
        self._label_name_to_id[name.casefold()] = lid
        return lid

    def create_folder(self, name: str) -> str:
        return self.resolve_label_id(name, create=True)

    def sync_folder_list(self, store: Store, account: str) -> list[str]:
        labels = self.list_labels()
        seen: dict[str, list[str]] = {name: list(flags) for name, flags in CORE_FOLDERS}
        for lb in labels:
            lid = str(lb.get("id") or "")
            name = str(lb.get("name") or lid)
            if not name or lid in SYSTEM_LABELS or name.upper() in SYSTEM_LABELS:
                continue
            seen.setdefault(name, [])
        for name, flags in seen.items():
            existing = store.folder(account, name)
            store.upsert_folder(Folder(
                account=account, name=name, delimiter="/", flags=flags,
                total=existing.total if existing else 0, unread=existing.unread if existing else 0,
            ))
        store.prune_folders(account, set(seen))
        store.set_meta(account, "gmail_mcp:labels", json.dumps(self._label_id_to_name))
        return list(seen)

    # ---- sync & read ---------------------------------------------------
    def _folder_query(self, folder: str) -> str:
        if folder in FOLDER_QUERIES:
            return FOLDER_QUERIES[folder]
        escaped = folder.replace('"', '\\"')
        return f'label:"{escaped}"'

    def _user_tag_names(self, msg: dict[str, Any]) -> list[str]:
        self._ensure_labels()
        names = []
        for lid in message_labels(msg):
            if lid.upper() in SYSTEM_LABELS:
                continue
            names.append(self._label_id_to_name.get(lid, lid))
        return tags_from_labels(names)

    def _sync_drafts(self, store: Store, account: str, folder: str, limit: int) -> tuple[int, int]:
        res = self._client.call_tool("list_drafts", {"maxResults": limit})
        drafts = _items(res, "drafts", "items")
        known = store.remote_ids(account, folder)
        remote_seen: set[str] = set()
        new_count = 0
        for d in drafts[:limit]:
            did = str(d.get("id") or d.get("draftId") or "")
            msg = d.get("message") if isinstance(d.get("message"), dict) else None
            if (not msg or not (msg.get("subject") or msg.get("headers") or msg.get("body"))) and did:
                full = self._client.call_tool("get_draft", {"draftId": did})
                if isinstance(full, dict):
                    msg = full.get("message") if isinstance(full.get("message"), dict) else full
            if not isinstance(msg, dict):
                continue
            env = message_to_envelope(account, folder, msg, draft_id=did)
            if not env.remote_id:
                env.remote_id = did
            remote_seen.add(env.remote_id)
            if env.remote_id not in known:
                new_count += 1
            msg_id = store.upsert_envelope(env)
            syncmod.cache_body(store, msg_id, message_to_raw_rfc822(msg))
        removed = [uid for rid, uid in ((r, store.by_remote_id(account, folder, r)) for r in known)
                   if rid not in remote_seen and uid is not None]
        if removed:
            store.delete_uids(account, folder, [e.uid for e in removed])
        store.recount(account, folder)
        return new_count, len(removed)

    def sync_folder(self, store: Store, account: str, folder: str, *, initial_limit: int = 50,
                    prefetch: int = 25, tag_mode: str = "auto", retention_days: int = 30) -> tuple[int, int]:
        self._ensure_labels()
        if folder == "DRAFT":
            new_c, rem_c = self._sync_drafts(store, account, folder, initial_limit)
            if retention_days > 0:
                store.prune_older_than(account, retention_days)
            return new_c, rem_c
        query = self._folder_query(folder)
        args: dict[str, Any] = {"maxResults": initial_limit}
        if query:
            args["query"] = query
        res = self._client.call_tool("search_threads", args)
        threads = _items(res, "threads", "items")
        known = store.remote_ids(account, folder)
        remote_seen: set[str] = set()
        tag_rows: list[tuple[str, list[str]]] = []
        new_count = 0
        prefetched = 0
        for th in threads[:initial_limit]:
            tid = str(th.get("id") or th.get("threadId") or "")
            msgs = _items(th, "messages")
            if not msgs and tid:
                full_th = self._client.call_tool("get_thread", {"threadId": tid})
                msgs = _items(full_th, "messages")
            for msg in msgs:
                if not msg.get("threadId") and tid:
                    msg = {**msg, "threadId": tid}
                env = message_to_envelope(account, folder, msg)
                if not env.remote_id:
                    continue
                remote_seen.add(env.remote_id)
                is_new = env.remote_id not in known
                if is_new:
                    new_count += 1
                msg_id = store.upsert_envelope(env)
                if env.message_id and tag_mode != "local":
                    from monospace.core.tag_store import tag_key

                    tag_rows.append((tag_key(env.message_id, env.sender), self._user_tag_names(msg)))
                if prefetched < prefetch and store.body(msg_id) is None:
                    syncmod.cache_body(store, msg_id, message_to_raw_rfc822(msg))
                    prefetched += 1
        stale = [r for r in known if r not in remote_seen]
        if stale:
            stale_uids = [e.uid for r in stale if (e := store.by_remote_id(account, folder, r)) is not None]
            if stale_uids:
                store.delete_uids(account, folder, stale_uids)
        if tag_rows and tag_mode != "local":
            store.set_server_tags_bulk(account, tag_rows, "gmail")
        if retention_days > 0:
            store.prune_older_than(account, retention_days)
        store.recount(account, folder)
        return new_count, len(stale)

    def body(self, remote_id: str) -> bytes:
        res = self._client.call_tool("get_message", {"messageId": remote_id})
        msg = res.get("message") if isinstance(res, dict) and isinstance(res.get("message"), dict) else res
        if not isinstance(msg, dict):
            raise GmailMcpError(f"message {remote_id} not found")
        return message_to_raw_rfc822(msg)

    # ---- mutations -----------------------------------------------------
    def mark(self, remote_id: str, *, read: bool | None = None, flagged: bool | None = None) -> None:
        add, remove = [], []
        if read is True:
            remove.append("UNREAD")
        elif read is False:
            add.append("UNREAD")
        if flagged is True:
            add.append("STARRED")
        elif flagged is False:
            remove.append("STARRED")
        if add:
            self._client.call_tool("label_message", {"messageId": remote_id, "labelIds": add})
        if remove:
            self._client.call_tool("unlabel_message", {"messageId": remote_id, "labelIds": remove})

    def move(self, remote_id: str, src_folder: str, dest_folder: str) -> None:
        dest_u = dest_folder.upper()
        if dest_u == "TRASH":
            self._client.call_tool("trash_message", {"messageId": remote_id})
            return
        if dest_u == "SPAM":
            self._client.call_tool("mark_message_spam", {"messageId": remote_id})
            return
        if dest_u == "ALL":
            self._client.call_tool("unlabel_message", {"messageId": remote_id, "labelIds": ["INBOX"]})
            return
        dest_id = self.resolve_label_id(dest_folder, create=True)
        self._client.call_tool("label_message", {"messageId": remote_id, "labelIds": [dest_id]})
        if src_folder and src_folder.upper() not in ("ALL", "SENT", "DRAFT", dest_u):
            try:
                src_id = self.resolve_label_id(src_folder)
                if src_id != dest_id:
                    self._client.call_tool("unlabel_message", {"messageId": remote_id, "labelIds": [src_id]})
            except GmailMcpError:
                pass

    def change_tags(self, remote_id: str, tags: list[str], *, add: bool) -> None:
        ids = [self.resolve_label_id(t, create=add) for t in tags]
        tool = "label_message" if add else "unlabel_message"
        self._client.call_tool(tool, {"messageId": remote_id, "labelIds": ids})

    # ---- drafts & sending ----------------------------------------------
    def create_draft(self, args: dict[str, Any]) -> dict[str, Any]:
        res = self._client.call_tool("create_draft", args)
        return res if isinstance(res, dict) else {}

    def update_draft(self, draft_id: str, args: dict[str, Any]) -> dict[str, Any]:
        res = self._client.call_tool("update_draft", {"draftId": draft_id, **args})
        return res if isinstance(res, dict) else {}

    def delete_draft(self, draft_id: str) -> None:
        if not self._client.has_tool("delete_draft"):
            raise GmailMcpError(
                f"Gmail MCP endpoint ({self.endpoint}) does not expose `delete_draft` on this account"
            )
        self._client.call_tool("delete_draft", {"draftId": draft_id})

    def send_message(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self._client.has_tool("send_message"):
            raise GmailMcpError(
                f"Gmail MCP endpoint ({self.endpoint}) does not expose `send_message` "
                "(direct sends require `/mcp/v1` with human or `ai_send=allow`)"
            )
        res = self._client.call_tool("send_message", args)
        return res if isinstance(res, dict) else {}


__all__ = ["ElicitationRequiredError", "GmailMcpClient", "GmailMcpError", "GmailMcpSession"]
