"""The one façade the TUI, CLI and MCP server share. Blocking — call from worker threads."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

from monospace.core import compose, config, gmail_mcp_ops, mime, paths, platform, policy, smtp
from monospace.core import sync as syncmod
from monospace.core.auth import tokens
from monospace.core.compose import Draft
from monospace.core.config import Account, Config
from monospace.core.drafts import DraftsMixin
from monospace.core.folders import FoldersMixin
from monospace.core.gmail_mcp import GmailMcpSession
from monospace.core.gmail_mcp_mime import resolve_endpoint
from monospace.core.imap import ImapSession
from monospace.core.query import QueryMixin
from monospace.core.schedule import ScheduleMixin, parse_send_at
from monospace.core.store import Envelope, Store
from monospace.core.tags import TagsMixin, split_tag_query

SessionFactory = Callable[[Account, tokens.Credential], ImapSession]
GmailMcpFactory = Callable[[Account, tokens.Credential, str], GmailMcpSession]
Sender = Callable[[Account, "tokens.Credential | None", EmailMessage, list[str]], None]


class ServiceError(Exception):
    pass


@dataclass
class SendResult:
    status: str  # sent | drafted | queued | scheduled
    account: str
    detail: str = ""
    outbox_id: int | None = None
    draft_id: int | None = None  # local id of the saved draft (status "drafted")
    send_at: str | None = None  # ISO-8601 UTC timestamp when scheduled

    def to_dict(self) -> dict:
        d = {"status": self.status, "account": self.account, "detail": self.detail,
             "outbox_id": self.outbox_id, "draft_id": self.draft_id}
        if self.send_at:
            d["send_at"] = self.send_at
        return d


def _default_sender(acct: Account, cred: tokens.Credential | None, msg: EmailMessage, rcpts: list[str]) -> None:
    asyncio.run(smtp.send(acct, cred, msg, rcpts))


def _default_gmail_mcp(acct: Account, cred: tokens.Credential, endpoint: str) -> GmailMcpSession:
    return GmailMcpSession(acct, cred, endpoint=endpoint)


class Service(DraftsMixin, FoldersMixin, TagsMixin, QueryMixin, ScheduleMixin):
    def __init__(self, cfg: Config | None = None, store: Store | None = None, *,
                 session_factory: SessionFactory = ImapSession, sender: Sender = _default_sender,
                 credentials: Callable[[Account], tokens.Credential] | None = None,
                 gmail_mcp_factory: GmailMcpFactory = _default_gmail_mcp) -> None:
        self.cfg = cfg or config.load()
        self.store = store or Store(paths.cache_db())
        self._session_factory = session_factory
        self._gmail_mcp_factory = gmail_mcp_factory
        self._sender = sender
        self._credentials = credentials or (lambda a: tokens.resolve(a, self.cfg.oauth))

    # ---- helpers -------------------------------------------------------
    def account(self, name: str | None = None) -> Account:
        try:
            return self.cfg.get(name)
        except LookupError as exc:
            raise ServiceError(str(exc)) from exc

    def session(self, acct: Account, *, timeout: float | None = None) -> ImapSession:
        sess = self._session_factory(acct, self._credentials(acct))
        if timeout is not None:
            sess.timeout = timeout
        return sess

    def gmail_mcp_session(self, acct: Account, *, source: policy.Source = "human") -> GmailMcpSession:
        return self._gmail_mcp_factory(acct, self._credentials(acct), resolve_endpoint(acct, source))

    def envelope(self, msg_id: int) -> Envelope:
        env = self.store.get(msg_id)
        if env is None:
            raise ServiceError(f"no message with id {msg_id} (run `monospace sync`?)")
        return env

    def resolve_folder(self, acct: Account, folder: str | None) -> str:
        if not folder:
            return "INBOX"
        if folder.lower() in ("drafts", "sent", "trash", "archive", "junk"):
            return acct.folder(folder.lower())
        return folder

    # ---- reading -------------------------------------------------------
    def accounts(self) -> list[dict]:
        return [{"name": a.name, "email": a.email, "provider": a.provider, "auth": a.auth,
                 "transport": a.transport, "ai_send": a.ai_send} for a in self.cfg.accounts]

    def sync(self, account: str | None = None, folders: list[str] | None = None,
             all_folders: bool = False, *, flush: bool = True, source: policy.Source = "human") -> syncmod.SyncStats:
        if flush:
            self.flush_scheduled()
        stats = syncmod.SyncStats()
        targets = [self.account(account)] if account else list(self.cfg.accounts)
        for acct in targets:
            if acct.transport == "gmail_mcp":
                gmail_mcp_ops.sync_account(self, acct, folders, all_folders, stats, source=source)
            else:
                syncmod.sync_imap_account(self, acct, folders, all_folders, stats)
        return stats

    def folders(self, account: str | None = None) -> list[dict]:
        acct = self.account(account)
        return [f.to_dict() for f in self.store.folders(acct.name)]

    def list(self, account: str | None = None, folder: str | None = None, *, limit: int = 50,
             offset: int = 0, unread_only: bool = False, tag: str | None = None) -> list[Envelope]:
        acct = self.account(account)
        return self.store.list(acct.name, self.resolve_folder(acct, folder), limit=limit, offset=offset,
                               unread_only=unread_only, tag=tag)

    def search(self, query: str, account: str | None = None, limit: int = 50) -> list[Envelope]:
        """Full-text search; ``tag:name`` / ``tag:"two words"`` tokens filter by tag (AND)."""
        text, tags = split_tag_query(query)
        names = [self.account(account).name] if account else [a.name for a in self.cfg.accounts]
        if not tags:
            return self.store.search(text, account=names[0] if account else None, limit=limit)
        if text:
            envs = self.store.search(text, account=names[0] if account else None, limit=limit * 4, tag=tags[0])
        else:
            envs = sorted((e for n in names for e in self.store.list(n, None, limit=limit * 4, tag=tags[0])),
                          key=lambda e: e.date, reverse=True)
        want = {t.casefold() for t in tags}
        return [e for e in envs if want <= {t.casefold() for t in e.tags}][:limit]

    def raw(self, msg_id: int) -> bytes:
        cached = self.store.body(msg_id)
        if cached is not None:
            return cached
        env = self.envelope(msg_id)
        acct = self.account(env.account)
        if acct.transport == "gmail_mcp":
            raw = gmail_mcp_ops.fetch_raw(self, acct, env)
        else:
            with self.session(acct) as sess:
                sess.select(env.folder, readonly=True)
                raw = sess.body(env.uid)
        syncmod.cache_body(self.store, msg_id, raw)
        return raw

    def read(self, msg_id: int, *, mark_read: bool = False) -> tuple[Envelope, mime.ParsedMessage]:
        env = self.envelope(msg_id)
        pm = mime.parse(self.raw(msg_id))
        if mark_read and env.unread:
            self.mark(msg_id, read=True)
            env = self.envelope(msg_id)
        return env, pm

    def attachment(self, msg_id: int, index: int) -> mime.Part:
        _env, pm = self.read(msg_id)
        if not 0 <= index < len(pm.attachments):
            raise ServiceError(f"message {msg_id} has {len(pm.attachments)} attachment(s); no index {index}")
        return pm.attachments[index]

    def save_attachment(self, msg_id: int, index: int, directory: str | None = None) -> Path:
        part = self.attachment(msg_id, index)
        target = platform.unique_path(platform.download_dir(directory or self.cfg.settings.download_dir),
                                      part.filename)
        target.write_bytes(part.data)
        return target

    # ---- mutations -----------------------------------------------------
    def mark(self, msg_id: int, *, read: bool | None = None, flagged: bool | None = None) -> Envelope:
        env = self.envelope(msg_id)
        acct = self.account(env.account)
        if acct.transport == "gmail_mcp":
            return gmail_mcp_ops.mark(self, acct, env, read=read, flagged=flagged)
        add, remove = [], []
        for flag, want in (("\\Seen", read), ("\\Flagged", flagged)):
            if want is True:
                add.append(flag)
            elif want is False:
                remove.append(flag)
        with self.session(acct) as sess:
            sess.select(env.folder)
            if add:
                sess.add_flags([env.uid], add)
            if remove:
                sess.remove_flags([env.uid], remove)
        flags = (set(env.flags) | set(add)) - set(remove)
        self.store.set_flags(msg_id, sorted(flags))
        self.store.recount(env.account, env.folder)
        return self.envelope(msg_id)

    def move(self, msg_id: int, dest: str) -> str:
        env = self.envelope(msg_id)
        acct = self.account(env.account)
        target = self.resolve_folder(acct, dest)
        if acct.transport == "gmail_mcp":
            return gmail_mcp_ops.move(self, acct, env, target)
        with self.session(acct) as sess:
            sess.select(env.folder)
            sess.move([env.uid], target)
        self.store.delete_uids(env.account, env.folder, [env.uid])
        self.store.recount(env.account, env.folder)
        return target

    def archive(self, msg_id: int) -> str:
        return self.move(msg_id, "archive")

    def trash(self, msg_id: int) -> str:
        return self.move(msg_id, "trash")

    # ---- sending -------------------------------------------------------
    def _build(self, acct: Account, draft: Draft, *, for_draft: bool = False,
               untrusted: bool = False) -> EmailMessage:
        try:
            msg = compose.build(draft, acct.from_header, signature=acct.signature, untrusted=untrusted)
        except (OSError, ValueError) as exc:
            raise ServiceError(f"attachment error: {exc}") from exc
        if for_draft and draft.bcc:
            msg["Bcc"] = ", ".join(draft.bcc)
        if for_draft and draft.send_at:
            msg["X-Monospace-Send-At"] = draft.send_at
        return msg

    def _guard_ai(self, draft: Draft) -> None:
        if draft.attachments or draft.inline_images:
            allowed = policy.agent_roots(self.cfg.settings)
            draft.attachments = policy.check_agent_attachments(draft.attachments, allowed)
            draft.inline_images = dict(zip(draft.inline_images, policy.check_agent_attachments(
                list(draft.inline_images.values()), allowed)))

    def _snapshot(self, draft: Draft) -> None:
        policy.snapshot_draft(draft)

    def save_draft(self, account: str | None, draft: Draft, source: policy.Source = "human", *,
                   trusted: bool = False, send_at: str | None = None) -> SendResult:
        acct = self.account(account)
        raw_when = send_at if send_at is not None else draft.send_at
        when = parse_send_at(raw_when) if raw_when else ""
        draft.send_at = when
        if source == "ai" and not trusted:
            self._guard_ai(draft)
        if acct.transport == "gmail_mcp":
            res, mid = gmail_mcp_ops.save_draft(self, acct, draft, source=source)
            return self._sync_draft_schedule(acct, mid, draft, source, when, res)
        msg = self._build(acct, draft, for_draft=True, untrusted=source == "ai")
        folder = acct.folder("drafts")
        with self.session(acct) as sess:
            sess.append(folder, msg.as_bytes(), ["\\Draft", "\\Seen"])
        res = self._drafted(acct, msg["Message-ID"], f"saved to {folder}")
        return self._sync_draft_schedule(acct, str(msg["Message-ID"]), draft, source, when, res)

    def _send_smtp(self, acct: Account, draft: Draft, *, untrusted: bool,
                   source: policy.Source = "human") -> tuple[SendResult, str, bytes | None]:
        if acct.transport == "gmail_mcp":
            res, mid = gmail_mcp_ops.send_message(self, acct, draft, source=source, untrusted=untrusted)
            return res, mid, None
        rcpts = draft.recipients()
        if not rcpts:
            raise ServiceError("no recipients")
        msg = self._build(acct, draft, untrusted=untrusted)
        raw = msg.as_bytes() if acct.provider == "custom" else None
        self._sender(acct, self._credentials(acct), msg, rcpts)
        return SendResult("sent", acct.name, f"sent to {', '.join(rcpts)}"), str(msg["Message-ID"]), raw

    def send_now(self, account: str | None, draft: Draft, *, untrusted: bool = False,
                 source: policy.Source = "human") -> SendResult:
        acct = self.account(account)
        res, _, raw = self._send_smtp(acct, draft, untrusted=untrusted, source=source)
        if raw is not None:  # Gmail / Microsoft file sent mail themselves
            try:
                with self.session(acct) as sess:
                    sess.append(acct.folder("sent"), raw, ["\\Seen"])
            except Exception:
                pass
        return res

    def submit(self, account: str | None, draft: Draft, source: policy.Source, *,
               trusted: bool = False, send_at: str | None = None) -> SendResult:
        """``trusted`` = attachments were materialized by us (e.g. from a stored draft), not named by an agent."""
        acct = self.account(account)
        if not draft.recipients():
            raise ServiceError("no recipients")
        raw_when = send_at if send_at is not None else draft.send_at
        when = parse_send_at(raw_when) if raw_when else ""
        draft.send_at = when
        if source == "ai" and not trusted:
            self._guard_ai(draft)
        if source == "ai" and draft.html_body:
            # What a human reviews (outbox, drafts) must be what recipients see: derive the text part
            # from the agent's (sanitized) HTML instead of trusting a separately supplied body.
            draft.body = compose.review(Draft(html_body=draft.html_body, signature=False))
        action = policy.decide(acct.ai_send, source)
        if action == "send":
            if not when:
                return self.send_now(acct.name, draft, untrusted=source == "ai", source=source)
            self._snapshot(draft)
            item = self.store.outbox_add(acct.name, draft.to_dict(), source, status="scheduled", send_at=when)
            return SendResult("scheduled", acct.name, f"scheduled for {when} (#{item})", outbox_id=item, send_at=when)
        if action == "draft":
            res = self.save_draft(acct.name, draft, "ai" if source == "ai" else "human", trusted=True,
                                  send_at=when or None)
            res.detail += " (account policy ai_send=draft; a human must send it)"
            return res
        self._snapshot(draft)
        item = self.store.outbox_add(acct.name, draft.to_dict(), source, status="pending", send_at=when)
        note = f" (scheduled for {when})" if when else ""
        return SendResult("queued", acct.name,
                          f"awaiting approval: `monospace outbox approve {item}` or the TUI outbox (O){note}",
                          item, send_at=when or None)

    def reply(self, msg_id: int, body: str, *, reply_all: bool = False, source: policy.Source = "human",
              send: bool = True, extras: Callable[[Draft], Draft] | None = None,
              send_at: str | None = None) -> SendResult:
        env, pm = self.read(msg_id)
        acct = self.account(env.account)
        draft = compose.reply(pm, body, acct.email, reply_all=reply_all)
        draft.reply_thread_id, draft.reply_remote_id = env.thread_id, env.remote_id
        if extras:
            draft = extras(draft)
        if send:
            return self.submit(acct.name, draft, source, send_at=send_at)
        return self.save_draft(acct.name, draft, source, send_at=send_at)

    def forward(self, msg_id: int, body: str, to: list[str], *, source: policy.Source = "human",
                send: bool = True, extras: Callable[[Draft], Draft] | None = None,
                include_attachments: bool = False, send_at: str | None = None) -> SendResult:
        env, pm = self.read(msg_id)
        draft = compose.forward(pm, body, to)
        if extras:
            draft = extras(draft)
        if source == "ai":  # guard the agent's own files before adding the original's parts
            self._guard_ai(draft)
        if include_attachments and pm.attachments:
            draft.attachments += self.materialize(pm.attachments)
        if send:
            return self.submit(env.account, draft, source, trusted=True, send_at=send_at)
        return self.save_draft(env.account, draft, source, trusted=True, send_at=send_at)
