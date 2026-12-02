"""Regression tests for scheduled SMTP delivery and IMAP folder sync."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event

import pytest

from monospace.core import smtp
from monospace.core.compose import Draft
from monospace.core.service import Service, ServiceError
from monospace.core.store import Store
from monospace.ui.app import MonospaceApp
from monospace.ui.widgets.message_list import MessageList
from monospace.ui.widgets.reader import Reader
from tests.fakes import FakeSession, make_raw, parse
from tests.test_drafts import _drafts


def test_scheduled_send_syncs_drafts_after_cache_loss(svc, server, sent):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    server.deliver("Drafts", make_raw("Other draft"), ["\\Draft"])
    svc.store.reset_folder("work", "Drafts")

    due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)
    assert len(svc.flush_scheduled(now=due)) == len(sent) == 1
    assert [parse(raw)["Subject"] for raw in _drafts(server)] == ["Other draft"]
    assert [draft.subject for draft in svc.list(folder="drafts")] == ["Other draft"]
    assert svc.store.folder("work", "Drafts").total == 1


def test_scheduled_send_retries_draft_sync_without_resending(svc, server, sent, monkeypatch):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)

    def imap_unavailable(self, uids):
        raise OSError("IMAP unavailable")

    with monkeypatch.context() as m:
        m.setattr(FakeSession, "delete", imap_unavailable)
        assert len(svc.flush_scheduled(now=due)) == len(sent) == 1
    item = svc.store.outbox_get(saved.outbox_id)
    assert item["status"] == "sent" and item["draft_message_id"]
    assert "IMAP unavailable" in item["error"]
    assert len(_drafts(server)) == len(svc.list(folder="drafts")) == 1

    assert svc.flush_scheduled(now=due) == []
    assert len(sent) == 1 and _drafts(server) == [] and svc.list(folder="drafts") == []
    assert svc.store.outbox_needing_sync() == []


def test_overlapping_schedulers_and_approval_share_one_delivery(svc, server, sent, tmp_path, monkeypatch):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)
    sending, release = Event(), Event()
    sender = svc._sender

    def delayed_sender(*args):
        sending.set()
        if release.wait(5):
            sender(*args)
        else:
            raise TimeoutError("test sender was not released")

    monkeypatch.setattr(svc, "_sender", delayed_sender)
    other = Service(svc.cfg, Store(tmp_path / "cache.db"), session_factory=svc._session_factory,
                    credentials=svc._credentials, sender=sender)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(svc.flush_scheduled, now=due)
        try:
            assert sending.wait(5)
            assert other.flush_scheduled(now=due) == []
            with pytest.raises(ServiceError):
                other.outbox_approve(saved.outbox_id, send_now=True)
        finally:
            release.set()
        assert len(first.result(timeout=5)) == len(sent) == 1
    assert len(server.folders["Sent"]["msgs"]) == 1 and _drafts(server) == []


@pytest.mark.parametrize("append_succeeded", [False, True])
def test_sent_append_timeout_retries_only_the_sent_copy(svc, server, sent, monkeypatch, append_succeeded):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)
    append = FakeSession.append

    def timed_out_append(self, folder, raw, flags):
        assert folder == "Sent"
        assert svc.store.outbox_get(saved.outbox_id)["status"] == "sent"
        if append_succeeded:
            append(self, folder, raw, flags)
        raise TimeoutError("IMAP timeout")

    with monkeypatch.context() as m:
        m.setattr(FakeSession, "append", timed_out_append)
        assert len(svc.flush_scheduled(now=due)) == len(sent) == 1
    assert _drafts(server) == []
    assert "Sent sync failed" in svc.store.outbox_get(saved.outbox_id)["error"]

    assert svc.flush_scheduled(now=due) == []
    assert len(sent) == len(server.folders["Sent"]["msgs"]) == 1
    assert [env.message_id for env in svc.list(folder="sent")] == [sent[0][0]["Message-ID"]]
    assert svc.store.outbox_needing_sync() == []


def test_uncertain_smtp_delivery_is_held_for_review(svc, server, sent, monkeypatch):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)

    def uncertain_sender(*args):
        raise smtp.SmtpDeliveryUncertain("connection closed before confirmation")

    with monkeypatch.context() as m:
        m.setattr(svc, "_sender", uncertain_sender)
        assert svc.flush_scheduled(now=due) == []
    assert svc.scheduled()[0]["status"] == "uncertain"
    assert svc.flush_scheduled(now=due) == []
    assert sent == [] and len(_drafts(server)) == 1


async def test_tui_refreshes_open_draft_after_background_send(svc, sent):
    saved = svc.save_draft(None, Draft(to=["x@y.com"], subject="Scheduled"), send_at="2h")
    app = MonospaceApp(svc, watch=False)
    async with app.run_test() as pilot:
        main = app.screen
        main.folder = "Drafts"
        main.refresh_from_cache()
        await pilot.pause(0.4)
        await app.workers.wait_for_complete()
        reader = main.query_one(Reader)
        assert reader.envelope and reader.envelope.id == saved.draft_id

        # Simulate the daemon or watcher delivering before the TUI's next scheduler tick.
        due = datetime.fromisoformat(saved.send_at) + timedelta(seconds=1)
        assert len(svc.flush_scheduled(now=due)) == 1
        await app.flush_scheduled().wait()
        await pilot.pause()

        assert len(sent) == 1
        assert main.query_one(MessageList).row_count == 0
        assert reader.envelope is None
