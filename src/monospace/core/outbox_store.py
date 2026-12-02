"""SQLite persistence for outbox delivery and post-send folder sync."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager

OUTBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY, account TEXT NOT NULL, created TEXT DEFAULT (datetime('now')),
  draft TEXT NOT NULL, source TEXT DEFAULT 'ai', status TEXT DEFAULT 'pending', error TEXT DEFAULT '',
  send_at TEXT DEFAULT '', draft_message_id TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS outbox_sent_copy (
  item_id INTEGER PRIMARY KEY REFERENCES outbox(id) ON DELETE CASCADE,
  message_id TEXT NOT NULL, raw BLOB);
"""


def migrate_outbox(db: sqlite3.Connection) -> None:
    cols = {r[1] for r in db.execute("PRAGMA table_info(outbox)")}
    if "send_at" not in cols:
        db.execute("ALTER TABLE outbox ADD COLUMN send_at TEXT DEFAULT ''")
    if "draft_message_id" not in cols:
        db.execute("ALTER TABLE outbox ADD COLUMN draft_message_id TEXT DEFAULT ''")


class OutboxStoreMixin:
    db: sqlite3.Connection
    lock: threading.RLock
    _outbox_sync_lock: threading.Lock

    def outbox_add(self, account: str, draft: dict, source: str = "ai", *,
                   status: str = "pending", send_at: str = "", draft_message_id: str = "") -> int:
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO outbox(account, draft, source, status, send_at, draft_message_id) VALUES(?,?,?,?,?,?)",
                (account, json.dumps(draft), source, status, send_at, draft_message_id))
            return int(cur.lastrowid or 0)

    def outbox(self, status: str | tuple[str, ...] | None = "pending") -> list[dict]:
        sql, args = "SELECT * FROM outbox", []  # type: str, list[object]
        if isinstance(status, tuple):
            marks = ",".join("?" * len(status))
            sql, args = f"{sql} WHERE status IN ({marks})", list(status)
        elif status:
            sql, args = sql + " WHERE status=?", [status]
        with self.lock:
            rows = self.db.execute(sql + " ORDER BY CASE WHEN send_at!='' THEN send_at ELSE created END, id",
                                   args).fetchall()
        return [{**dict(r), "draft": json.loads(r["draft"])} for r in rows]

    def outbox_get(self, item_id: int) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM outbox WHERE id=?", (item_id,)).fetchone()
        return {**dict(row), "draft": json.loads(row["draft"])} if row else None

    def outbox_needing_sync(self) -> list[tuple[int, str, str, str]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, account, draft_message_id, coalesce(message_id, '') FROM outbox"
                " LEFT JOIN outbox_sent_copy ON item_id=id"
                " WHERE status='sent' AND (draft_message_id!='' OR item_id IS NOT NULL)"
            ).fetchall()
        return [tuple(row) for row in rows]

    def outbox_sent_copy(self, item_id: int) -> bytes | None:
        with self.lock:
            row = self.db.execute("SELECT raw FROM outbox_sent_copy WHERE item_id=?", (item_id,)).fetchone()
        return row["raw"] if row else None

    def outbox_record_sync(self, item_id: int, *, synced_draft: str, sent_synced: bool, error: str) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE outbox SET draft_message_id=CASE WHEN draft_message_id=? THEN '' ELSE draft_message_id END,"
                " error=? WHERE id=? AND status='sent'", (synced_draft, error, item_id))
            if sent_synced:
                self.db.execute("DELETE FROM outbox_sent_copy WHERE item_id=?", (item_id,))

    @contextmanager
    def outbox_sync_slot(self) -> Iterator[bool]:
        """One post-send IMAP worker per cache, including across processes."""
        import fcntl

        with self.lock:
            path = self.db.execute("PRAGMA database_list").fetchone()["file"]
        if not path:
            acquired = self._outbox_sync_lock.acquire(blocking=False)
            try:
                yield acquired
            finally:
                if acquired:
                    self._outbox_sync_lock.release()
            return
        with open(f"{path}.outbox-sync.lock", "ab") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def outbox_mark_sent(self, item_id: int, message_id: str, raw: bytes | None) -> None:
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("INSERT INTO outbox_sent_copy(item_id, message_id, raw) VALUES(?,?,?)",
                                (item_id, message_id, raw))
                self.db.execute("UPDATE outbox SET status='sent', error='' WHERE id=?", (item_id,))
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def outbox_by_draft(self, account: str, draft_message_id: str) -> dict | None:
        if not draft_message_id:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM outbox WHERE account=? AND draft_message_id=? AND status IN ('pending','scheduled')"
                " ORDER BY id DESC LIMIT 1", (account, draft_message_id)).fetchone()
        return {**dict(row), "draft": json.loads(row["draft"])} if row else None

    def outbox_cancel_by_draft(self, account: str, draft_message_id: str) -> None:
        if not draft_message_id:
            return
        with self.lock:
            self.db.execute(
                "UPDATE outbox SET status='cancelled' WHERE account=? AND draft_message_id=?"
                " AND status IN ('pending','scheduled')", (account, draft_message_id))

    def outbox_reschedule(self, item_id: int, previous: str, send_at: str, draft: dict) -> bool:
        with self.lock:
            cur = self.db.execute("UPDATE outbox SET send_at=?, draft=?, error='' WHERE id=? AND status=?",
                                  (send_at, json.dumps(draft), item_id, previous))
        return cur.rowcount == 1

    def outbox_relink_draft(self, item_id: int, send_at: str, draft_message_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE outbox SET draft_message_id=? WHERE id=? AND send_at=?"
                            " AND status IN ('pending','scheduled','sending','sent','uncertain')",
                            (draft_message_id, item_id, send_at))

    def outbox_set(self, item_id: int, status: str, error: str = "", *, previous: str | None = None,
                   send_at: str | None = None) -> bool:
        with self.lock:
            cur = self.db.execute("UPDATE outbox SET status=?, error=? WHERE id=? AND (? IS NULL OR status=?)"
                                  " AND (? IS NULL OR coalesce(send_at, '')=?)",
                                  (status, error, item_id, previous, previous, send_at, send_at))
        return cur.rowcount == 1
