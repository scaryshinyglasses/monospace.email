"""MonospaceApp — the Textual shell: screens, background watcher, links, attachments, sending."""
# ruff: noqa: E402  (image_view must be imported before Textual; see below)

from __future__ import annotations

from pathlib import Path

import logging

# Import order matters: textual_image probes the terminal for Sixel/Kitty support at import,
# which must happen before Textual takes over stdin. Terminals that never answer the probe
# (bare consoles, some multiplexers) just fall back to half-cell; keep its traceback off screen.
logging.getLogger("textual_image").setLevel(logging.CRITICAL)
from monospace.ui.widgets import image_view  # noqa: E402,F401  (side effect: graphics probe)

from textual import work
from textual.app import App
from textual.binding import Binding

from monospace.core import clipboard, config, platform, update
from monospace.core.compose import Draft
from monospace.core.service import Service
from monospace.core.watch import Watcher
from monospace.ui.screens.account_add import AccountAddScreen
from monospace.ui.screens.compose import ComposeResultData, ComposeScreen
from monospace.ui.screens.main import MainScreen
from monospace.ui.screens.outbox import OutboxScreen


class MonospaceApp(App):
    TITLE = "monospace.email"
    CSS_PATH = Path(__file__).with_name("theme.tcss")
    # ctrl+c is NOT priority: Screen/Input/TextArea bind it to copy and skip when nothing is
    # selected, so it copies a selection and otherwise falls through to quit.
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+c", "quit", "Quit", show=False)]

    def __init__(self, svc: Service, *, images: bool = True, watch: bool = True) -> None:
        super().__init__()
        self.svc = svc
        self.images = images and svc.cfg.settings.images
        self.remote_images_default = svc.cfg.settings.remote_images
        self._watch = watch
        self.watcher: Watcher | None = None

    def on_mount(self) -> None:
        saved = self.svc.cfg.settings.theme
        self.theme = saved if saved in self.available_themes else (
            "tokyo-night" if "tokyo-night" in self.available_themes else self.theme)
        self.theme_changed_signal.subscribe(self, self._remember_theme)
        self.push_screen(MainScreen())
        if not self.svc.cfg.accounts:
            self.open_account_wizard()
        else:
            self.start_watcher()
        if self._watch:
            self.set_interval(15, self.flush_scheduled)
            self.flush_scheduled()
        if self.svc.cfg.settings.check_updates:
            self.check_for_update()

    def _remember_theme(self, theme: object) -> None:
        """Persist a theme picked from the command palette (ctrl+p → Theme) across sessions."""
        name = getattr(theme, "name", str(theme))
        cfg = self.svc.cfg
        if cfg.settings.theme != name:
            cfg.settings.theme = name
            try:
                config.save(cfg)
            except OSError as exc:
                self.notify(f"Could not save theme: {exc}", severity="warning")

    @work(thread=True, group="update-check", exit_on_error=False)
    def check_for_update(self) -> None:
        newest = update.check()  # cached; GitHub at most once a day; never raises
        if newest:
            self.call_from_thread(self.notify, f"Update available ({update.short(newest)}) — run "
                                  "[b]monospace update[/b]", title="monospace", timeout=12)

    def start_watcher(self) -> None:
        if not self._watch:
            return
        if self.watcher:
            self.watcher.stop()
        self.watcher = Watcher(self.svc, self._changed, self._watch_error)
        self.watcher.start()

    def _changed(self, account: str, folder: str) -> None:
        self.call_from_thread(self._refresh_main)

    def _watch_error(self, account: str, err: str) -> None:
        self.call_from_thread(self.notify, f"{account}: {err}", severity="warning", timeout=6)

    def _refresh_main(self, *, delivery_folders_only: bool = False) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, MainScreen):
                screen.refresh_from_cache(delivery_folders_only=delivery_folders_only)

    def _refresh_delivery_views(self, *, delivery_folders_only: bool) -> None:
        self._refresh_main(delivery_folders_only=delivery_folders_only)
        if isinstance(self.screen, OutboxScreen):
            self.screen.reload(if_changed=True)

    def on_unmount(self) -> None:
        if self.watcher:
            self.watcher.stop()

    # ---- clipboard ------------------------------------------------------
    def copy_to_clipboard(self, text: str) -> None:
        """OSC 52 (tmux/screen-aware, works over SSH) plus the native tool when there's a display."""
        self._clipboard = text
        if self._driver is not None:
            self._driver.write(clipboard.osc52(text))
        clipboard.native_copy(text)

    @property
    def clipboard(self) -> str:
        """What ctrl+v pastes: the system clipboard when readable, else the last in-app copy."""
        system = clipboard.native_paste()
        return system if system else self._clipboard

    # ---- shared actions -------------------------------------------------
    def open_link(self, href: str) -> None:
        if href.startswith("mailto:"):
            self.open_compose(Draft(to=[href[7:].split("?")[0]]), None)
        elif not platform.safe_url(href):
            self.copy_to_clipboard(href)
            self.notify(f"Not opening a non-web link; copied instead:\n{href[:200]}", severity="warning")
        elif platform.has_display():
            self.open_url(href)
            self.notify(f"Opened {href[:80]}", timeout=3)
        else:
            self.copy_to_clipboard(href)
            self.notify(f"Link copied to clipboard:\n{href[:200]}", timeout=8)

    def open_compose(self, draft: Draft, account: str | None, draft_id: int | None = None) -> None:
        if not self.svc.cfg.accounts:
            self.notify("Add an account first (A)", severity="warning")
            return
        acct = self.svc.account(account)
        choices = [(a.name, a.email) for a in self.svc.cfg.accounts]
        self.push_screen(ComposeScreen(draft, acct.name, choices, draft_id), self._compose_done)

    @work(thread=True, group="open-draft")
    def edit_draft(self, msg_id: int) -> None:
        """Open a stored draft in the composer; attachments/inline images come along as files."""
        try:
            draft, _pm = self.svc.load_draft(msg_id)
            account = self.svc.envelope(msg_id).account
        except Exception as exc:
            self.call_from_thread(self.notify, f"Can't edit: {exc}", severity="warning")
            return
        self.call_from_thread(self.open_compose, draft, account, msg_id)

    def _compose_done(self, result: ComposeResultData | None) -> None:
        if result:
            self.deliver(result)

    @work(thread=True, group="send")
    def deliver(self, result: ComposeResultData) -> None:
        try:
            when = result.send_at or result.draft.send_at or None
            if result.action == "draft" and result.draft_id:
                res = self.svc.replace_draft(result.draft_id, result.draft, send_at=result.send_at)
            elif result.action == "draft":
                res = self.svc.save_draft(result.account, result.draft, send_at=when)
            elif result.action == "schedule" or when:
                if result.draft_id:
                    res = self.svc.replace_draft(result.draft_id, result.draft, send_at=when)
                else:
                    res = self.svc.submit(result.account, result.draft, "human", send_at=when)
            else:
                if result.draft_id:
                    result.draft.message_id = ""  # the sent copy gets its own Message-ID
                    result.draft.send_at = ""
                res = self.svc.send_now(result.account, result.draft)  # a human pressed Send
                if result.draft_id:
                    self.svc.delete_draft(result.draft_id)
            self.call_from_thread(self.notify, f"✓ {res.status}: {res.detail}")
            self.call_from_thread(self._refresh_main)
        except Exception as exc:
            self.call_from_thread(self.notify, f"Send failed: {exc}", severity="error", timeout=10)
            self.call_from_thread(self.push_screen,
                                  ComposeScreen(result.draft, result.account,
                                                [(a.name, a.email) for a in self.svc.cfg.accounts],
                                                result.draft_id),
                                  self._compose_done)

    @work(thread=True, group="schedule")
    def schedule_draft(self, msg_id: int, send_at: str) -> None:
        try:
            res = self.svc.schedule_draft(msg_id, send_at)
            self.call_from_thread(self.notify, f"✓ {res.status}: {res.detail}")
            self.call_from_thread(self._refresh_main)
        except Exception as exc:
            self.call_from_thread(self.notify, f"Could not schedule: {exc}", severity="error")

    @work(thread=True, group="schedule-flush", exit_on_error=False)
    def flush_scheduled(self) -> None:
        sent = self.svc.flush_scheduled()
        for res in sent:
            self.call_from_thread(self.notify, f"✓ Sent scheduled mail ({res.detail})")
        # The daemon or a retry may have updated Drafts or Sent without delivering anything here.
        self.call_from_thread(self._refresh_delivery_views, delivery_folders_only=not sent)

    @work(thread=True, group="attachment")
    def save_attachment(self, msg_id: int, index: int) -> None:
        try:
            path = self.svc.save_attachment(msg_id, index)
        except Exception as exc:
            self.call_from_thread(self.notify, f"Could not save: {exc}", severity="error")
            return
        opened = platform.safe_to_open(str(path)) and platform.open_path(str(path))
        note = " and opened it" if opened else ("" if platform.safe_to_open(str(path)) else
                                                 " (not opened automatically: not a passive file type)")
        self.call_from_thread(self.notify, f"Saved {path}{note}", timeout=8)

    def open_outbox(self) -> None:
        self.push_screen(OutboxScreen(), lambda _: self._refresh_main(delivery_folders_only=True))

    def open_account_wizard(self) -> None:
        def done(added: bool | None) -> None:
            if added:
                self._refresh_main()
                self.start_watcher()
                for screen in self.screen_stack:
                    if isinstance(screen, MainScreen):
                        if screen.account is None and self.svc.cfg.accounts:
                            screen.account = self.svc.cfg.accounts[0].name
                        screen.sync_current()

        self.push_screen(AccountAddScreen(self.svc.cfg), done)


def run_app(svc: Service, *, images: bool = True) -> int:
    MonospaceApp(svc, images=images).run()
    return 0
