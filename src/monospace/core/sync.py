"""Incremental IMAP → SQLite sync (UIDVALIDITY / last-seen-UID based)."""

from __future__ import annotations

from dataclasses import dataclass, field

from monospace.core import mime
from monospace.core.imap import HeaderInfo, ImapSession
from monospace.core.store import Envelope, Folder, Store
from monospace.core.tags import tags_from_flags, tags_from_labels

INITIAL_LIMIT = 500   # headers fetched on first sync of a folder
PREFETCH = 25         # newest bodies cached per sync (fills snippets + full-text search)
FLAG_REFRESH_MAX = 5000


@dataclass
class SyncStats:
    folders: int = 0
    new: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"folders": self.folders, "new": self.new, "removed": self.removed, "errors": self.errors}


def _envelope(account: str, folder: str, uidvalidity: int, h: HeaderInfo) -> Envelope:
    return Envelope(account=account, folder=folder, uid=h.uid, uidvalidity=uidvalidity, subject=h.subject,
                    sender=h.sender, recipients=h.recipients, date=h.date, flags=h.flags, size=h.size,
                    has_attachments=h.has_attachments, message_id=h.message_id)


def sync_folder_list(sess: ImapSession, store: Store, account: str) -> list[str]:
    remote = [f for f in sess.folders() if f.selectable]
    for f in remote:
        existing = store.folder(account, f.name)
        store.upsert_folder(existing or Folder(account=account, name=f.name, delimiter=f.delimiter,
                                               flags=f.flags))
        if existing and existing.flags != f.flags:
            existing.flags = f.flags
            store.upsert_folder(existing)
    store.prune_folders(account, {f.name for f in remote})
    return [f.name for f in remote]


def cache_body(store: Store, msg_id: int, raw: bytes) -> mime.ParsedMessage:
    pm = mime.parse(raw)
    store.put_body(msg_id, raw, pm.best_text())
    env = store.get(msg_id)
    if env and not env.snippet:
        env.snippet = mime.snippet(pm)
        env.has_attachments = bool(pm.attachments)
        with store.lock:
            store.db.execute("UPDATE messages SET snippet=?, has_attachments=? WHERE id=?",
                             (env.snippet, int(env.has_attachments), msg_id))
            store.db.execute("UPDATE search SET body=? WHERE rowid=?", (pm.best_text()[:20000], msg_id))
    return pm


def sync_folder(sess: ImapSession, store: Store, account: str, folder: str, *,
                initial_limit: int = INITIAL_LIMIT, prefetch: int = PREFETCH,
                tag_mode: str = "auto", refresh_existing: bool = True) -> tuple[int, int]:
    uidvalidity, uidnext, _exists = sess.select(folder, readonly=True)
    cached = store.folder(account, folder) or Folder(account=account, name=folder)
    if cached.uidvalidity and cached.uidvalidity != uidvalidity:
        store.reset_folder(account, folder)
    known = store.uids(account, folder)
    server_uids = sess.all_uids()
    server_set = set(server_uids)

    removed = [u for u in known if u not in server_set]
    if removed:
        store.delete_uids(account, folder, removed)

    last = max(known) if known else 0
    new_uids = [u for u in server_uids if u > last]
    if not known:
        new_uids = new_uids[-initial_limit:]
    for h in sess.headers(new_uids):
        store.upsert_envelope(_envelope(account, folder, uidvalidity, h))

    still_known = [u for u in known if u in server_set] if refresh_existing else []
    refreshed = still_known if len(still_known) <= FLAG_REFRESH_MAX else []
    if refreshed:
        mapping = store.uids(account, folder)
        for uid, fl in sess.flags(refreshed).items():
            if uid in mapping:
                store.set_flags(mapping[uid], fl)

    if tag_mode != "local":
        sync_server_tags(sess, store, account, folder, new_uids + refreshed)

    if prefetch:
        for env in store.list(account, folder, limit=prefetch):
            if store.body(env.id) is None:
                try:
                    cache_body(store, env.id, sess.body(env.uid))
                except Exception:
                    break

    cached = store.folder(account, folder) or Folder(account=account, name=folder)
    cached.uidvalidity, cached.uidnext = uidvalidity, uidnext
    store.upsert_folder(cached)
    store.recount(account, folder)
    return len(new_uids), len(removed)


def sync_server_tags(sess: ImapSession, store: Store, account: str, folder: str, uids: list[int]) -> None:
    """Mirror Gmail labels / IMAP keywords of ``uids`` into the tags table (local tags untouched)."""
    if not uids:
        return
    gmail = sess.has_capability("X-GM-EXT-1")
    labels = sess.gmail_labels(uids) if gmail else {}
    wanted = set(uids)
    rows = []
    for uid, key, flags in store.uid_rows(account, folder):
        if uid in wanted and key:
            rows.append((key, tags_from_labels(labels.get(uid, [])) if gmail else tags_from_flags(flags)))
    store.set_server_tags_bulk(account, rows, "gmail" if gmail else "keyword")


def detect_roles(sess: ImapSession) -> dict[str, str]:
    roles: dict[str, str] = {}
    for f in sess.folders():
        role = f.role
        if role and role != "inbox" and role not in roles:
            roles[role] = f.name
    return roles


def sync_imap_account(svc, acct, folders: list[str] | None, all_folders: bool, stats: SyncStats) -> None:  # type: ignore[no-untyped-def]
    try:
        with svc.session(acct) as sess:
            names = sync_folder_list(sess, svc.store, acct.name)
            wanted = names if all_folders else [svc.resolve_folder(acct, f) for f in (folders or ["INBOX"])]
            for name in wanted:
                if name not in names:
                    stats.errors.append(f"{acct.name}: no folder {name!r}")
                    continue
                new, removed = sync_folder(sess, svc.store, acct.name, name, tag_mode=acct.tags)
                stats.folders += 1
                stats.new += new
                stats.removed += removed
    except Exception as exc:  # report per account, keep going
        stats.errors.append(f"{acct.name}: {exc}")
