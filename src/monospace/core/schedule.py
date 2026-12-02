"""Schedule emails and drafts for future delivery (mixed into ``Service``).

Human callers and AI callers on ``ai_send=allow`` accounts create ``status='scheduled'`` items in
``outbox``, which ``flush_scheduled`` sends once ``send_at`` (ISO-8601 UTC) arrives. AI callers on
``ai_send=confirm`` accounts create ``status='pending'`` items with ``send_at`` set; ``flush_scheduled``
never touches ``pending`` rows — a human must approve them first (approving transitions a future
``pending`` item to ``scheduled``, or sends it immediately if ``send_at`` has passed or ``send_now``).
AI callers on ``ai_send=draft`` accounts save ``X-Monospace-Send-At`` on the IMAP draft without queuing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from monospace.core import compose, gmail_mcp_ops, paths, policy, smtp
from monospace.core import sync as syncmod
from monospace.core.compose import Draft
from monospace.core.schedule_time import parse_send_at as parse_send_at

if TYPE_CHECKING:
    from monospace.core.config import Account
    from monospace.core.service import SendResult

POST_SEND_IMAP_TIMEOUT = 5


def _err(msg: str) -> Exception:
    from monospace.core.service import ServiceError

    return ServiceError(msg)


class ScheduleMixin:
    """Outbox & scheduled-delivery operations mixed into ``Service``."""

    def _verify_ai_snapshot(self, item: dict) -> None:
        if item.get("source") != "ai":
            return
        snap = (paths.data_dir() / "outbox-files").resolve()
        d = item["draft"]
        files = list(d.get("attachments", [])) + list((d.get("inline_images") or {}).values())
        for f in files:
            if not Path(f).resolve().is_relative_to(snap):
                raise _err(f"refusing outbox item {item['id']}: file outside snapshot dir: {f}")

    def _sync_delivered_mail(self) -> None:
        with self.store.outbox_sync_slot() as acquired:  # type: ignore[attr-defined]
            if not acquired:
                return
            for item_id, account, draft_mid, sent_mid in self.store.outbox_needing_sync():  # type: ignore[attr-defined]
                self._sync_delivery_folders(item_id, account, draft_mid, sent_mid)

    def _sync_delivery_folders(self, item_id: int, account: str, draft_mid: str, sent_mid: str) -> None:
        synced_draft = ""
        sent_synced = False
        errors = []
        acct = self.account(account)  # type: ignore[attr-defined]
        if acct.transport == "gmail_mcp":
            synced_draft, sent_synced, errors = gmail_mcp_ops.sync_delivery_folders(
                self, acct, draft_mid, sent_mid  # type: ignore[arg-type]
            )
            self.store.outbox_record_sync(item_id, synced_draft=synced_draft, sent_synced=sent_synced,  # type: ignore[attr-defined]
                                         error=". ".join(errors))
            return
        if draft_mid:
            try:
                folder = acct.folder("drafts")
                with self.session(acct, timeout=POST_SEND_IMAP_TIMEOUT) as sess:  # type: ignore[attr-defined]
                    sess.select(folder)
                    uids = sess.uids_by_message_id(draft_mid)
                    if uids:
                        sess.delete(uids)
                    syncmod.sync_folder(sess, self.store, acct.name, folder, prefetch=0, tag_mode=acct.tags)  # type: ignore[attr-defined]
                synced_draft = draft_mid
            except Exception as exc:
                errors.append(f"Draft sync failed: {exc}")
        if sent_mid:
            try:
                sent_synced = self._sync_sent_copy(item_id, account, sent_mid)
            except Exception as exc:
                errors.append(f"Sent sync failed: {exc}")
        self.store.outbox_record_sync(item_id, synced_draft=synced_draft, sent_synced=sent_synced,  # type: ignore[attr-defined]
                                     error=". ".join(errors))

    def _sync_sent_copy(self, item_id: int, account: str, message_id: str) -> bool:
        acct = self.account(account)  # type: ignore[attr-defined]
        folder = acct.folder("sent")
        raw = self.store.outbox_sent_copy(item_id)  # type: ignore[attr-defined]
        with self.session(acct, timeout=POST_SEND_IMAP_TIMEOUT) as sess:  # type: ignore[attr-defined]
            sess.select(folder, readonly=True)
            # An APPEND can succeed before a timeout. Check the same Message-ID before retrying.
            if not sess.uids_by_message_id(message_id):
                if raw is None:
                    return False  # provider-managed Sent copy has not arrived yet
                sess.append(folder, raw, ["\\Seen"])
            syncmod.sync_folder(sess, self.store, acct.name, folder, prefetch=0,  # type: ignore[attr-defined]
                                tag_mode=acct.tags, refresh_existing=False)
        return True

    def _deliver_outbox_item(self, item: dict) -> "SendResult | None":
        item_id, previous = item["id"], item["status"]
        if not self.store.outbox_set(  # type: ignore[attr-defined]
            item_id, "sending", previous=previous, send_at=item.get("send_at") or ""
        ):
            return None
        # Re-read after claiming so a same-time edit cannot leave us sending an old snapshot.
        item = self.store.outbox_get(item_id)  # type: ignore[attr-defined]
        try:
            self._verify_ai_snapshot(item)
            acct = self.account(item["account"])  # type: ignore[attr-defined]
            res, message_id, raw = self._send_smtp(  # type: ignore[attr-defined]
                acct, Draft.from_dict(item["draft"]), untrusted=item["source"] == "ai"
            )
        except smtp.SmtpDeliveryUncertain as exc:
            self.store.outbox_set(item_id, "uncertain", str(exc), previous="sending")  # type: ignore[attr-defined]
            raise
        except Exception as exc:
            self.store.outbox_set(item_id, previous, str(exc), previous="sending")  # type: ignore[attr-defined]
            raise
        # Persist SMTP success before any IMAP work, including Sent filing and draft cleanup.
        self.store.outbox_mark_sent(item_id, message_id, raw)  # type: ignore[attr-defined]
        return res

    def _set_linked_draft_header(self, account: str, draft_message_id: str, send_at: str) -> str:
        """Best-effort update of ``X-Monospace-Send-At`` on the linked IMAP draft; returns new Message-ID."""
        if not draft_message_id:
            return ""
        try:
            acct = self.account(account)  # type: ignore[attr-defined]
            folder = acct.folder("drafts")
            env = self.store.by_message_id(acct.name, folder, draft_message_id)  # type: ignore[attr-defined]
            if env is None:
                return draft_message_id
            draft, pm = self.load_draft(env.id)  # type: ignore[attr-defined]
            draft.send_at = send_at
            if pm.html:
                draft.body, draft.signature = pm.text, False
            msg = self._build_replacement(acct, draft, "human")  # type: ignore[attr-defined]
            with self.session(acct) as sess:  # type: ignore[attr-defined]
                sess.append(folder, msg.as_bytes(), ["\\Draft", "\\Seen"])
                sess.select(folder)
                sess.delete([env.uid])
            self.store.delete_uids(env.account, folder, [env.uid])  # type: ignore[attr-defined]
            res = self._drafted(acct, msg["Message-ID"], "updated")  # type: ignore[attr-defined]
            self.carry_tags(env, res.draft_id)  # type: ignore[attr-defined]
            return str(msg["Message-ID"])
        except Exception:
            return draft_message_id

    def _sync_draft_schedule(self, acct: "Account", message_id: str, draft: Draft,
                             source: policy.Source, send_at: str, res: "SendResult",
                             old_message_id: str = "") -> "SendResult":
        for mid in {m for m in (old_message_id, message_id) if m}:
            self.store.outbox_cancel_by_draft(acct.name, mid)  # type: ignore[attr-defined]
        if not send_at:
            return res
        res.send_at = send_at
        if not draft.recipients():
            res.detail += f" (send_at {send_at} saved on draft; add recipients to schedule sending)"
            return res
        action = policy.decide(acct.ai_send, source)
        if action == "draft":
            res.detail += f" (send_at {send_at} saved on draft; account policy ai_send=draft)"
            return res
        snap_draft = replace(Draft.from_dict(draft.to_dict()), message_id="", send_at=send_at)
        if source == "ai" and snap_draft.html_body:
            snap_draft.body = compose.review(Draft(html_body=snap_draft.html_body, signature=False))
        self._snapshot(snap_draft)  # type: ignore[attr-defined]
        status = "scheduled" if action == "send" else "pending"
        item_id = self.store.outbox_add(  # type: ignore[attr-defined]
            acct.name, snap_draft.to_dict(), source, status=status, send_at=send_at, draft_message_id=message_id
        )
        res.outbox_id = item_id
        if status == "scheduled":
            res.detail += f" (scheduled for {send_at}, #{item_id})"
        else:
            res.detail += f" (awaiting approval to send at {send_at}, #{item_id})"
        return res

    def schedule_draft(self, msg_id: int, send_at: str, source: policy.Source = "human") -> "SendResult":
        """Schedule a stored draft in Drafts to be sent at ``send_at`` (obeys ``ai_send``)."""
        from monospace.core.service import SendResult

        when = parse_send_at(send_at)
        res = self.update_draft(msg_id, source=source, send_at=when)  # type: ignore[attr-defined]
        acct = self.account(res.account)  # type: ignore[attr-defined]
        action = policy.decide(acct.ai_send, source)
        if action == "draft":
            return SendResult("drafted", acct.name,
                              f"saved send_at {when} on draft {res.draft_id} (account policy ai_send=draft; "
                              "a human must schedule or send it)", draft_id=res.draft_id, send_at=when)
        if not res.outbox_id:
            raise _err(f"draft {msg_id} has no recipients; add recipients before scheduling")
        if action == "queue":
            return SendResult("queued", acct.name,
                              f"awaiting approval: `monospace outbox approve {res.outbox_id}` or the TUI outbox (O) "
                              f"(scheduled for {when}); draft {res.draft_id} kept until then",
                              outbox_id=res.outbox_id, draft_id=res.draft_id, send_at=when)
        return SendResult("scheduled", acct.name,
                          f"scheduled for {when} (#{res.outbox_id}); draft {res.draft_id} kept until sent",
                          outbox_id=res.outbox_id, draft_id=res.draft_id, send_at=when)

    # ---- outbox & schedule queries / mutations -------------------------
    def outbox(self, *, include_scheduled: bool = False) -> list[dict]:
        if include_scheduled:
            return self.store.outbox(("pending", "scheduled", "sending", "uncertain"))  # type: ignore[attr-defined]
        return self.store.outbox("pending")  # type: ignore[attr-defined]

    def scheduled(self, account: str | None = None) -> list[dict]:
        acct_name = self.account(account).name if account else None  # type: ignore[attr-defined]
        items = [i for i in self.outbox(include_scheduled=True)
                 if i.get("send_at") or i["status"] == "scheduled"]
        if acct_name:
            items = [i for i in items if i["account"] == acct_name]
        return sorted(items, key=lambda i: (i.get("send_at") or "", i["id"]))

    def reschedule(self, item_id: int, send_at: str) -> dict:
        item = self.store.outbox_get(item_id)  # type: ignore[attr-defined]
        if not item or item["status"] not in ("pending", "scheduled"):
            raise _err(f"no pending or scheduled item {item_id}")
        when = parse_send_at(send_at)
        draft_dict = {**item["draft"], "send_at": when}
        if not self.store.outbox_reschedule(item_id, item["status"], when, draft_dict):  # type: ignore[attr-defined]
            raise _err(f"outbox item {item_id} changed while rescheduling")
        new_mid = self._set_linked_draft_header(item["account"], item.get("draft_message_id", ""), when)
        self.store.outbox_relink_draft(item_id, when, new_mid)  # type: ignore[attr-defined]
        return self.store.outbox_get(item_id)  # type: ignore[attr-defined]

    def outbox_approve(self, item_id: int, *, send_now: bool = False,
                       now: datetime | None = None) -> "SendResult":
        from monospace.core.service import SendResult

        item = self.store.outbox_get(item_id)  # type: ignore[attr-defined]
        if not item or item["status"] not in ("pending", "scheduled"):
            raise _err(f"no pending outbox item {item_id}")
        send_at = item.get("send_at") or ""
        ref_now = now or datetime.now(timezone.utc)
        if item["status"] == "pending" and send_at and not send_now:
            try:
                due = datetime.fromisoformat(send_at) <= ref_now
            except ValueError:
                due = True
            if not due:
                self._verify_ai_snapshot(item)
                if not self.store.outbox_set(item_id, "scheduled", previous="pending", send_at=send_at):  # type: ignore[attr-defined]
                    raise _err(f"outbox item {item_id} changed while approving")
                return SendResult("scheduled", item["account"],
                                  f"approved; scheduled for {send_at} (#{item_id})",
                                  outbox_id=item_id, send_at=send_at)
        res = self._deliver_outbox_item(item)
        if res is None:
            raise _err(f"outbox item {item_id} changed while approving")
        self._sync_delivered_mail()
        return res

    def outbox_review(self, item: dict) -> str:
        """What the queued message will show recipients, as plain text (sanitized for terminals)."""
        acct = self.account(item["account"])  # type: ignore[attr-defined]
        return compose.review(Draft.from_dict(item["draft"]), signature=acct.signature)

    def outbox_cancel(self, item_id: int) -> None:
        """Withdraw a pending or scheduled item (AI callers may do this — it never sends anything)."""
        item = self.store.outbox_get(item_id)  # type: ignore[attr-defined]
        if not item or item["status"] not in ("pending", "scheduled") or not self.store.outbox_set(  # type: ignore[attr-defined]
            item_id, "cancelled", previous=item["status"], send_at=item.get("send_at") or ""
        ):
            raise _err(f"no pending or scheduled outbox item {item_id}")
        if item.get("draft_message_id"):
            self._set_linked_draft_header(item["account"], item["draft_message_id"], "")

    def outbox_reject(self, item_id: int) -> None:
        item = self.store.outbox_get(item_id)  # type: ignore[attr-defined]
        if not item or item["status"] not in ("pending", "scheduled", "uncertain") or not self.store.outbox_set(  # type: ignore[attr-defined]
            item_id, "rejected", previous=item["status"], send_at=item.get("send_at") or ""
        ):
            raise _err(f"no reviewable outbox item {item_id}")
        if item.get("draft_message_id"):
            self._set_linked_draft_header(item["account"], item["draft_message_id"], "")

    def flush_scheduled(self, *, now: datetime | None = None) -> list["SendResult"]:
        """Send all ``status='scheduled'`` items whose ``send_at`` has arrived. Never touches ``pending``."""
        ref_now = now or datetime.now(timezone.utc)
        sent_results: list["SendResult"] = []
        for item in self.store.outbox("scheduled"):  # type: ignore[attr-defined]
            send_at = item.get("send_at") or ""
            if send_at:
                try:
                    if datetime.fromisoformat(send_at) > ref_now:
                        continue
                except ValueError:
                    pass
            try:
                res = self._deliver_outbox_item(item)
            except Exception:
                continue  # failure is recorded by the delivery attempt
            if res is None:
                continue
            res.outbox_id = item["id"]
            res.send_at = send_at or None
            sent_results.append(res)
        self._sync_delivered_mail()
        return sent_results
