"""Main k9s-inspired m9s application with SQLite cache, Visual mode, pivots, undo, and strict safety."""
from __future__ import annotations

import argparse
import atexit
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.command import Hit, Hits, Provider
from textual.containers import Container, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.timer import Timer
from textual.widgets import DataTable

from .backend import FolderCacheEntry, HimalayaBackend, ReadOnlyError
from .models import (
    DEFAULT_MAILBOXES,
    AccountInfo,
    Envelope,
    MailboxInfo,
    MessageDetail,
    ThreadGroup,
    account_color,
    account_label,
    build_threads,
    format_age,
    format_size,
)
from .query import build_command_lookup, match_envelope, match_thread
from .rendering import RenderedDocument, extract_message_links, render_message_document, safe_markup
from .screens import (
    AccountsScreen,
    AttachmentsModal,
    ConfirmModal,
    CopyModal,
    DescribeScreen,
    HelpScreen,
    LinksModal,
    MailboxesScreen,
    PulseScreen,
    RawSourceScreen,
    ReaderScreen,
    ThreadScreen,
)
from .themes import SKINS, SavedView, Skin, UserConfig, get_skin, load_saved_views
from .widgets import CommandBar, CrumbBar, K9sHeader, PreviewPane, VimTable


SORT_MODES = ["date", "from", "subject", "size", "account", "unread"]

# Actions valid ONLY on the root inbox list screen (blocked when any Screen/Modal is stacked!)
_LIST_ONLY_ACTIONS = {
    "digit_key",
    "toggle_visual",
    "mark_all_visible",
    "open_command",
    "open_filter",
    "open_search",
    "mailbox",
    "toggle_unread",
    "toggle_threads",
    "toggle_preview",
    "cycle_preview_layout",
    "preview_scroll",
    "swap_focus",
    "pulse",
    "cycle_sort",
    "sort_by",
    "describe_current",
    "raw_current",
    "attachments_current",
    "links_or_swap_visual",
    "copy_current",
    "load_more",
    "refresh",
    "triage_toggle_seen",
    "triage_toggle_flag",
    "triage_archive",
    "triage_move",
    "triage_delete",
    "undo_last",
    "start_pivot",
    "toggle_last_view",
    "clear_or_escape",
    "root_q_hint",
}


class M9sCommandProvider(Provider):
    """Expose m9s actions and saved views inside Textual's Ctrl+P command palette."""

    async def search(self, query: str) -> Hits:
        app = self.app
        assert isinstance(app, M9sApp)
        matcher = self.matcher(query)
        entries: list[tuple[str, str, Any]] = [
            ("Toggle Visual Line Mode", "Select contiguous rows with vim motions (V)", app.action_toggle_visual),
            ("Mark All Visible Rows", "Toggle marks on all visible rows (Ctrl+A)", app.action_mark_all_visible),
            ("Undo Last Move/Delete", "Reverse last RW move or trash (U)", app.action_undo_last),
            ("Toggle Last View (-)", "Jump back to previous context and mailbox", app.action_toggle_last_view),
            ("Pulse: Mail Telemetry Dashboard", "Account health, 14-day sparkline, top senders (:pulse)", app.action_pulse),
            ("Accounts: Resource View", "Switch context & inspect RTT (:accounts)", app.action_accounts),
            ("Mailboxes: Resource View", "Browse IMAP mailboxes (:mb)", app.action_mailbox),
            ("Toggle Conversation Threading", "Switch flat <-> threaded view (:threads / :flat)", app.action_toggle_threads),
            ("Toggle Split Preview Pane", "Show or hide live split preview (:preview)", app.action_toggle_preview),
            ("Cycle Preview Orientation", "Switch bottom <-> right split (P)", app.action_cycle_preview_layout),
            ("Toggle Unread Only", "Filter to unread messages (u)", app.action_toggle_unread),
            ("Toggle Flagged Only", "Filter to starred/flagged messages (:flagged)", app.action_toggle_flagged),
            ("Toggle Attachments Only", "Filter to messages with attachments (:att)", app.action_toggle_attachments),
            ("Server-Side IMAP Search", "Search entire mailbox on server (S)", app.action_open_search),
            ("Load Next Page", "Fetch next page of envelopes from IMAP (n)", app.action_load_more),
            ("Refresh Mailboxes", "Re-fetch active mailbox from IMAP (r)", app.action_refresh),
            ("Unlock Write Mode (:rw)", "Enable flag, archive, move, delete, undo", lambda: app.set_read_only(False)),
            ("Lock Read-Only Mode (:ro)", "Disable all IMAP mutations", lambda: app.set_read_only(True)),
            ("Help: Keybindings & Commands", "Open full cheat sheet (?)", app.action_help),
            ("Quit m9s (:q)", "Exit m9s cleanly", app.exit),
        ]
        for vname, view in app.saved_views.items():
            entries.append((f"View: :{vname}", view.description, lambda v=view: app.apply_saved_view(v)))
        for skin_name in SKINS:
            entries.append((f"Skin: {skin_name}", f"Switch k9s color skin to {skin_name}", lambda s=skin_name: app.apply_skin(s)))
        for mb in app.known_mailbox_names():
            entries.append((f"Mailbox: {mb}", f"Open {mb} mailbox", lambda m=mb: app.switch_mailbox(m)))

        for title, help_text, cb in entries:
            score = matcher.match(title)
            if score > 0:
                yield Hit(score, matcher.highlight(title), cb, help=help_text)


class M9sApp(App):
    """k9s-style mail TUI powered by himalaya v3, SQLite disk cache, and Textual."""

    COMMANDS = App.COMMANDS | {M9sCommandProvider}

    CSS = """
    Screen {
        background: $background;
        color: $foreground;
    }

    /* Top 3-column k9s HUD */
    K9sHeader {
        height: auto;
        padding: 0 1;
        background: $background;
    }
    #hdr-info {
        width: 42;
        height: auto;
    }
    #hdr-keys {
        width: 1fr;
        height: auto;
        padding: 0 1;
    }
    #hdr-logo {
        width: 23;
        height: auto;
        content-align: right top;
    }

    /* Top-docked k9s :command / /filter / S search bar */
    CommandBar {
        display: none;
        height: auto;
        margin: 0 1;
        padding: 0 1;
        background: $surface;
        border: round $primary;
    }
    CommandBar.open {
        display: block;
    }
    CommandBar.mode-cmd {
        border: round $primary;
    }
    CommandBar.mode-filter {
        border: round $secondary;
    }
    CommandBar.mode-search {
        border: round $accent;
    }
    #cmd-row {
        height: 1;
        width: 1fr;
    }
    #cmd-prefix {
        width: 4;
        height: 1;
        text-style: bold;
        color: $primary;
    }
    CommandBar.mode-filter #cmd-prefix {
        color: $secondary;
    }
    CommandBar.mode-search #cmd-prefix {
        color: $accent;
    }
    #cmd-input {
        width: 1fr;
        height: 1;
        border: none;
        padding: 0;
        background: $surface;
    }
    #cmd-input:focus {
        border: none;
    }
    #cmd-hints {
        height: 1;
        color: $text-muted;
        padding-left: 4;
    }

    /* Main workspace (table + optional split preview) */
    #workspace {
        height: 1fr;
        width: 1fr;
        padding: 0 1;
    }
    #workspace.layout-off {
        layout: vertical;
    }
    #workspace.layout-bottom {
        layout: vertical;
    }
    #workspace.layout-right {
        layout: horizontal;
    }

    /* k9s framed panel */
    #table-frame, #sub-frame, #thread-top {
        border: round $border-color;
        border-title-align: center;
        border-title-color: $secondary;
        border-title-style: bold;
        background: $background;
        height: 1fr;
        width: 1fr;
    }
    #table-frame:focus-within {
        border: round $primary;
        border-title-color: $primary;
    }
    #table-frame.rw-armed, #table-frame.rw-armed:focus-within {
        border: round $warning;
        border-title-color: $warning;
    }
    #thread-top {
        height: 12;
        margin: 0 1;
    }

    #preview-pane, #thread-pv {
        border: round $border-color;
        border-title-align: left;
        border-title-color: $primary;
        background: $surface;
        height: 1fr;
        width: 1fr;
    }
    #preview-pane:focus-within {
        border: round $secondary;
        border-title-color: $secondary;
    }
    #workspace.layout-off #preview-pane {
        display: none;
    }
    #workspace.layout-bottom #preview-pane {
        display: block;
        margin-top: 0;
    }
    #workspace.layout-right #preview-pane {
        display: block;
        margin-left: 1;
    }
    #thread-pv {
        margin: 0 1;
        height: 1fr;
    }
    #pv-meta {
        height: auto;
        padding: 0 1;
        border-bottom: solid $border-color;
        background: $panel;
    }
    #pv-scroll {
        height: 1fr;
        padding: 1 2;
    }

    /* DataTables */
    DataTable {
        height: 1fr;
        width: 1fr;
        background: $background;
    }
    DataTable > .datatable--header {
        color: $secondary;
        text-style: bold;
        background: $background;
    }
    DataTable > .datatable--cursor {
        background: $cursor-bg;
        text-style: bold;
    }
    DataTable > .datatable--hover {
        background: $panel;
    }

    /* Bottom k9s Breadcrumb bar */
    CrumbBar {
        height: 1;
        dock: bottom;
        padding: 0 1;
        background: $background;
    }
    #crumbs-left {
        width: 1fr;
        height: 1;
    }
    #crumbs-right {
        width: auto;
        height: 1;
        content-align: right middle;
        color: $text-muted;
    }

    /* Sub-screens (Reader, Describe, Raw, Pulse, Accounts, Mailboxes) */
    #rhead, #sub-head {
        height: auto;
        padding: 0 1;
        background: $background;
    }
    #sub-frame {
        margin: 0 1;
    }
    #sub-scroll, #rbody {
        height: 1fr;
        padding: 1 2;
    }
    #rtext.reading-measure {
        max-width: 96;
    }
    #sub-search {
        margin: 0 1;
        border: round $secondary;
        background: $surface;
    }
    #pulse-cards, #pulse-spark {
        height: auto;
        margin: 0 1;
        padding: 0 1;
        border: round $border-color;
        background: $surface;
    }

    /* Modals */
    ConfirmModal, CopyModal, LinksModal, AttachmentsModal, HelpScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.55);
    }
    .modal-box {
        width: 72;
        max-width: 94%;
        height: auto;
        max-height: 85%;
        border: round $primary;
        background: $surface;
        padding: 1 2;
    }
    .modal-danger {
        border: round $error;
    }
    .modal-wide {
        width: 96;
        height: 75%;
    }
    .modal-help {
        width: 94;
        height: 86%;
    }
    #modal-title {
        margin-bottom: 1;
    }
    #modal-foot {
        margin-top: 1;
        content-align: right middle;
    }
    #att-dest {
        margin-bottom: 1;
    }
    #att-status {
        margin-top: 1;
        height: auto;
    }
    #links-filter {
        margin-bottom: 1;
        border: round $secondary;
    }
    #help-scroll {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("0", "digit_key(0)", "all", show=False),
        Binding("1", "digit_key(1)", "acct 1", show=False),
        Binding("2", "digit_key(2)", "acct 2", show=False),
        Binding("3", "digit_key(3)", "acct 3", show=False),
        Binding("4", "digit_key(4)", "acct 4", show=False),
        Binding("5", "digit_key(5)", "acct 5", show=False),
        Binding("6", "digit_key(6)", show=False),
        Binding("7", "digit_key(7)", show=False),
        Binding("8", "digit_key(8)", show=False),
        Binding("9", "digit_key(9)", show=False),
        Binding("V", "toggle_visual", "visual mode", show=False),
        Binding("ctrl+a", "mark_all_visible", "mark all", show=False),
        Binding("equals_sign", "start_pivot", "pivot filter", show=False),
        Binding("minus", "toggle_last_view", "last view", show=False),
        Binding("colon", "open_command", "command", show=False),
        Binding("slash", "open_filter", "filter", show=False),
        Binding("S", "open_search", "imap search", show=False),
        Binding("m", "mailbox", "mailboxes", show=False),
        Binding("u", "toggle_unread", "unread", show=False),
        Binding("t", "toggle_threads", "threads", show=False),
        Binding("p", "toggle_preview", "preview", show=False),
        Binding("P", "cycle_preview_layout", "preview layout", show=False),
        Binding("ctrl+j", "preview_scroll(4)", "preview down", show=False),
        Binding("ctrl+k", "preview_scroll(-4)", "preview up", show=False),
        Binding("tab", "swap_focus", "swap pane focus", show=False),
        Binding("tilde", "pulse", "pulse", show=False),
        Binding("s", "cycle_sort", "sort", show=False),
        Binding("D", "sort_by('date')", show=False),
        Binding("F", "sort_by('from')", show=False),
        Binding("Z", "sort_by('size')", show=False),
        Binding("A", "sort_by('account')", show=False),
        Binding("d", "describe_current", "describe", show=False),
        Binding("y", "raw_current", "raw", show=False),
        Binding("a", "attachments_current", "attachments", show=False),
        Binding("o", "links_or_swap_visual", "links", show=False),
        Binding("c", "copy_current", "copy", show=False),
        Binding("n", "load_more", "load more", show=False),
        Binding("r", "refresh", "refresh", show=False),
        Binding("M", "triage_toggle_seen", "toggle seen", show=False),
        Binding("asterisk", "triage_toggle_flag", "toggle star", show=False),
        Binding("e", "triage_archive", "archive", show=False),
        Binding("v", "triage_move", "move", show=False),
        Binding("X,delete", "triage_delete", "delete", show=False),
        Binding("U", "undo_last", "undo", show=False),
        Binding("escape", "clear_or_escape", "clear", show=False),
        Binding("question_mark", "help", "help", show=False),
        Binding("q", "root_q_hint", "quit hint", show=False),
    ]

    def __init__(
        self,
        *,
        backend: HimalayaBackend | None = None,
        config: UserConfig | None = None,
        initial_ctx: str = "all",
        initial_mailbox: str = "Inbox",
        read_only: bool = True,
        skin_override: str | None = None,
        threaded_override: bool | None = None,
        preview_override: str | None = None,
        page_size_override: int | None = None,
        auto_refresh: bool = True,
        saved_views: dict[str, SavedView] | None = None,
    ):
        super().__init__()
        self.cfg = config or UserConfig.load()
        if skin_override and skin_override in SKINS:
            self.cfg.skin = skin_override
        if threaded_override is not None:
            self.cfg.threaded = threaded_override
        if preview_override in ("off", "bottom", "right"):
            self.cfg.preview_mode = preview_override
        if page_size_override and page_size_override > 0:
            self.cfg.page_size = page_size_override

        self.skin: Skin = get_skin(self.cfg.skin)
        self.backend = backend or HimalayaBackend(read_only=read_only, page_size=self.cfg.page_size, account_order=self.cfg.account_order, account_colors=self.cfg.account_colors)
        self.backend.read_only = read_only
        self.enable_bg_refresh = auto_refresh
        self.saved_views: dict[str, SavedView] = saved_views if saved_views is not None else load_saved_views()

        self.accounts: list[AccountInfo] = []
        self.mailboxes: list[MailboxInfo] = [MailboxInfo(id=m, name=m) for m in DEFAULT_MAILBOXES]
        self.ctx: str = initial_ctx
        self.mailbox: str = initial_mailbox
        self._prev_view: tuple[str, str] | None = None
        self.filt: str = ""
        self.server_search: str = ""
        self.unread_only: bool = False
        self.flagged_only: bool = False
        self.attachments_only: bool = False
        self.threaded: bool = self.cfg.threaded
        self.preview_mode: str = self.cfg.preview_mode
        self._last_split_mode: str = self.preview_mode if self.preview_mode != "off" else "right"
        self.sort_key: str = "date"
        self.sort_desc: bool = True

        self.raw_envelopes: list[Envelope] = []
        self.shown_items: list[Envelope | ThreadGroup] = []
        self.marked_keys: set[tuple[str, str, str]] = set()
        self.visual_anchor: int | None = None
        self._visual_anchor_key: tuple[str, str, str] | None = None
        self._cursor_key: tuple[str, str, str] | None = None
        self._last_visual_range: tuple[int, int] | None = None
        self._known_keys: dict[tuple[str, str], set[tuple[str, str, str]]] = {}
        self._new_keys: set[tuple[str, str, str]] = set()
        self._undo_stack: list[tuple[str, str, str, list[Envelope]]] = []
        self._pivot_pending: bool = False
        self._rw_last_activity: float = time.monotonic()

        self.status: str = "starting…"
        self._fetch_gen: int = 0
        self._table_col_signature: tuple[str, str, bool, bool] | None = None
        self._pv_timer: Timer | None = None
        self._pv_gen: int = 0
        self._pv_last_key: tuple[str, str, str] | None = None

        for sk in SKINS.values():
            self.register_theme(sk.to_textual_theme())
        self.theme = f"m9s-{self.skin.name}"

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """T1 fix: prevent root list bindings from firing while any sub-screen or modal is stacked."""
        if action in _LIST_ONLY_ACTIONS and len(self.screen_stack) > 1:
            return False
        return True

    def compose(self) -> ComposeResult:
        yield K9sHeader(id="hdr")
        yield CommandBar(persist_history=self.cfg.persist, id="cmdbar")
        with Container(id="workspace", classes=f"layout-{self.preview_mode}"):
            with Vertical(id="table-frame"):
                yield VimTable(cursor_type="row", zebra_stripes=False, id="tbl")
            yield PreviewPane(id="preview-pane")
        yield CrumbBar(id="crumbs")

    def on_mount(self) -> None:
        self._setup_table_columns(force=True)
        self._update_rw_border()
        self.query_one("#tbl", VimTable).focus()
        self._bootstrap()
        if self.enable_bg_refresh and self.cfg.refresh_seconds > 0:
            self.set_interval(self.cfg.refresh_seconds, self._periodic_refresh)
        if self.cfg.rw_idle_relock_minutes > 0:
            self.set_interval(30, self._check_rw_idle_relock)
        atexit.register(self.backend.close)

    def on_unmount(self) -> None:
        self.backend.close()

    def on_resize(self) -> None:
        self._redraw_chrome()

    def on_key(self, event: events.Key) -> None:
        """Handle second key of `=` pivot chord and track RW activity timestamp."""
        if not self.backend.read_only:
            self._rw_last_activity = time.monotonic()
        if not self._pivot_pending:
            return
        if len(self.screen_stack) > 1 or self.query_one("#cmdbar", CommandBar).has_class("open"):
            self._pivot_pending = False
            return
        self._pivot_pending = False
        event.stop()
        event.prevent_default()
        ch = event.character or event.key
        if ch in ("f", "d", "s", "t", "S"):
            self._apply_pivot(ch)
        else:
            self._redraw_chrome()

    # ------------------------------------------------------------------
    # Bootstrap, SQLite Hydration & Streaming Data Loading
    # ------------------------------------------------------------------

    @work(thread=True, exit_on_error=False)
    def _bootstrap(self) -> None:
        accounts = self.backend.list_accounts()
        # Hydrate last known envelopes from SQLite immediately (0 network RTT)
        accts_to_hydrate = [a.name for a in accounts] if self.ctx == "all" else [self.ctx]
        disk_envs = self.backend.hydrate_from_disk(accts_to_hydrate, self.mailbox)
        self.app.call_from_thread(self._on_accounts_discovered, accounts, disk_envs)
        # Discover mailboxes per account in parallel
        for a in accounts:
            try:
                self.backend.list_mailboxes(a.name)
            except Exception:
                pass
        if accounts:
            self.app.call_from_thread(self._refresh_mailbox_list)

    def _on_accounts_discovered(self, accounts: list[AccountInfo], disk_envs: list[Envelope]) -> None:
        self.accounts = accounts
        if self.ctx != "all" and not any(a.name == self.ctx for a in accounts):
            self.ctx = "all"
        self._refresh_mailbox_list()
        if disk_envs:
            # Show instant cached view with staleness age while live IMAP sync runs
            oldest_ts = min(
                (
                    entry.fetched_at
                    for a in self._active_account_names()
                    if (entry := self.backend.get_cached_folder(a, self.mailbox)) and entry.fetched_at > 0
                ),
                default=0.0,
            )
            stale_age = format_age(datetime.fromtimestamp(oldest_ts).astimezone().isoformat()) if oldest_ts else "?"
            self.raw_envelopes = disk_envs
            self._known_keys[(self.ctx, self.mailbox)] = {e.key for e in disk_envs}
            self.status = f"cached {stale_age} ago · syncing…"
            self.redraw()
        self.action_refresh()

    def _refresh_mailbox_list(self) -> None:
        accts = self._active_account_names() or [a.name for a in self.accounts]
        seen: dict[str, MailboxInfo] = {}
        for a in accts:
            for m in self.backend.get_cached_mailboxes(a):
                seen.setdefault(m.name.lower(), m)
        if seen:
            role_order = {"inbox": 0, "sent": 1, "drafts": 2, "archive": 3, "junk": 4, "trash": 5}
            self.mailboxes = sorted(
                seen.values(), key=lambda m: (role_order.get((m.role or "").lower(), 50), m.name.lower())
            )
        self.query_one("#cmdbar", CommandBar).set_completion_context(
            [a.name for a in self.accounts],
            self.known_mailbox_names(),
            {k: v.description for k, v in self.saved_views.items()},
        )

    def known_mailbox_names(self) -> list[str]:
        return [m.name for m in self.mailboxes] or list(DEFAULT_MAILBOXES)

    def _active_account_names(self) -> list[str]:
        if self.ctx == "all":
            return [a.name for a in self.accounts]
        return [self.ctx]

    def _account_color(self, name: str) -> str:
        for a in self.accounts:
            if a.name == name:
                return a.color
        return account_color(name)

    def _is_sent_mailbox(self) -> bool:
        accts = self._active_account_names()
        if accts:
            return any(
                self.backend.mailbox_has_role(a, self.mailbox, "sent")
                or self.backend.mailbox_has_role(a, self.mailbox, "drafts")
                for a in accts
            )
        return self.mailbox.lower() in {"sent", "drafts"}

    def _periodic_refresh(self) -> None:
        # Hold refresh while server search is active or any ModalScreen (e.g. ConfirmModal) is open!
        if self.server_search or isinstance(self.screen, ModalScreen):
            return
        self.action_refresh()

    def _check_rw_idle_relock(self) -> None:
        if self.backend.read_only or self.cfg.rw_idle_relock_minutes <= 0:
            return
        idle_s = time.monotonic() - self._rw_last_activity
        if idle_s >= self.cfg.rw_idle_relock_minutes * 60:
            self.set_read_only(True, reason="idle timeout")

    def action_refresh(self) -> None:
        accts = self._active_account_names()
        if not accts:
            return
        self._fetch_gen += 1
        gen = self._fetch_gen
        mb = self.mailbox
        search = self.server_search
        ctx = self.ctx
        self._fetch_worker(gen, ctx, accts, mb, search)

    @work(thread=True, exit_on_error=False)
    def _fetch_worker(self, gen: int, ctx: str, accts: list[str], mb: str, search: str) -> None:
        if search:
            self.app.call_from_thread(self._set_status_if_gen, gen, f"IMAP searching {mb} for '{search}'…")
            envs, errs = self.backend.search_envelopes(accts, mb, search, page=1, page_size=self.cfg.page_size)
            stamp = datetime.now().strftime("%H:%M:%S")
            err_s = f"  err: {'; '.join(errs.values())[:60]}" if errs else ""
            self.app.call_from_thread(self._apply_loaded, gen, ctx, mb, search, envs, f"search {stamp}{err_s}", True)
            return

        self.app.call_from_thread(self._set_status_if_gen, gen, f"syncing {mb} ({', '.join(accts)})…")
        done_count = 0

        def on_one(acct: str, entry: FolderCacheEntry | None, err: str | None) -> None:
            nonlocal done_count
            done_count += 1
            if gen != self._fetch_gen:
                return
            partial = self._collect_cached_envelopes(accts, mb)
            status_txt = f"syncing {mb} ({done_count}/{len(accts)})…"
            self.app.call_from_thread(self._apply_loaded, gen, ctx, mb, "", partial, status_txt, False, True)

        _, errs = self.backend.fetch_accounts_parallel(accts, mb, page_size=self.cfg.page_size, on_account_done=on_one)
        if gen != self._fetch_gen:
            return
        envs = self._collect_cached_envelopes(accts, mb)
        stamp = datetime.now().strftime("%H:%M:%S")
        err_s = f"  err: {'; '.join(errs.values())[:60]}" if errs else ""
        self.app.call_from_thread(self._apply_loaded, gen, ctx, mb, "", envs, f"synced {stamp}{err_s}", False, False)

    def action_load_more(self) -> None:
        accts = self._active_account_names()
        if not accts:
            return
        if self.server_search:
            self.notify("Clear server search (Esc) to paginate mailbox", timeout=3, markup=False)
            return
        self._fetch_gen += 1
        self._load_more_worker(self._fetch_gen, self.ctx, accts, self.mailbox)

    @work(thread=True, exit_on_error=False)
    def _load_more_worker(self, gen: int, ctx: str, accts: list[str], mb: str) -> None:
        fetched_any = False
        errs: list[str] = []
        for a in accts:
            if gen != self._fetch_gen:
                return
            entry = self.backend.get_cached_folder(a, mb)
            if entry and entry.next_page:
                next_p = entry.loaded_pages + 1
                self.app.call_from_thread(self._set_status_if_gen, gen, f"loading page {next_p} for {a}/{mb}…")
                try:
                    self.backend.list_envelopes(a, mb, page=next_p, page_size=self.cfg.page_size, append=True)
                    fetched_any = True
                except Exception as exc:
                    errs.append(f"{a}: {exc}")
        if gen != self._fetch_gen:
            return
        if not fetched_any and not errs:
            self.app.call_from_thread(self.notify, "All pages already loaded for active context", timeout=3, markup=False)
            return
        envs = self._collect_cached_envelopes(accts, mb)
        stamp = datetime.now().strftime("%H:%M:%S")
        err_s = f"  err: {'; '.join(errs)[:60]}" if errs else ""
        self.app.call_from_thread(self._apply_loaded, gen, ctx, mb, "", envs, f"loaded more {stamp}{err_s}", False, False)

    def _collect_cached_envelopes(self, accts: list[str], mailbox: str) -> list[Envelope]:
        out: list[Envelope] = []
        for a in accts:
            entry = self.backend.get_cached_folder(a, mailbox)
            if entry:
                out.extend(entry.envelopes)
        return out

    def _total_server_count(self) -> int | None:
        if self.server_search:
            return None
        totals: list[int] = []
        for a in self._active_account_names():
            entry = self.backend.get_cached_folder(a, self.mailbox)
            if entry and entry.total is not None:
                totals.append(entry.total)
        return sum(totals) if totals else None

    def _has_more_pages(self) -> bool:
        if self.server_search:
            return False
        for a in self._active_account_names():
            entry = self.backend.get_cached_folder(a, self.mailbox)
            if entry and entry.next_page:
                return True
        return False

    def _apply_loaded(
        self,
        gen: int,
        ctx: str,
        mb: str,
        search: str,
        envs: list[Envelope],
        status: str,
        is_search: bool,
        partial: bool = False,
    ) -> None:
        # T3 fix: drop stale worker responses from an earlier generation or view
        if gen != self._fetch_gen or ctx != self.ctx or mb != self.mailbox or search != self.server_search:
            return
        if not is_search and not partial:
            scope = (ctx, mb)
            prev_known = self._known_keys.get(scope)
            cur_keys = {e.key for e in envs}
            if prev_known:
                self._new_keys = cur_keys - prev_known
            else:
                self._new_keys = set()
            self._known_keys[scope] = cur_keys
        self.raw_envelopes = envs
        self.status = status
        self.redraw()
        if not partial and not is_search and envs:
            self._kick_prefetch(gen)

    @work(thread=True, exit_on_error=False, group="prefetch", exclusive=True)
    def _kick_prefetch(self, gen: int) -> None:
        """Warm bodies in background for top unread messages + cursor neighborhood."""
        if gen != self._fetch_gen:
            return
        targets: list[Envelope] = []
        seen: set[tuple[str, str, str]] = set()
        # First 3 unread messages
        for e in self.raw_envelopes:
            if e.is_unread and e.key not in seen:
                seen.add(e.key)
                targets.append(e)
                if len(targets) >= 3:
                    break
        # Plus first 2 newest messages
        for e in self.raw_envelopes[:2]:
            if e.key not in seen:
                seen.add(e.key)
                targets.append(e)
        for e in targets[:4]:
            if gen != self._fetch_gen:
                return
            if self.backend.get_cached_message(e.account, e.mailbox, e.id) is None:
                try:
                    self.backend.read_message(e.account, e.mailbox, e.id)
                except Exception:
                    pass

    def _set_status_if_gen(self, gen: int, status: str) -> None:
        if gen != self._fetch_gen:
            return
        self.status = status
        self._redraw_chrome()

    # ------------------------------------------------------------------
    # Table Rendering, Stable Key Cursor, Sorting, Filtering & Chrome
    # ------------------------------------------------------------------

    @staticmethod
    def _item_keys(item: Envelope | ThreadGroup) -> list[tuple[str, str, str]]:
        if isinstance(item, ThreadGroup):
            return [e.key for e in item.messages]
        return [item.key]

    @staticmethod
    def _item_primary_key(item: Envelope | ThreadGroup) -> tuple[str, str, str]:
        return item.latest.key if isinstance(item, ThreadGroup) else item.key

    def _sort_arrow(self, col_key: str) -> str:
        if self.sort_key == col_key:
            return " ▼" if self.sort_desc else " ▲"
        return ""

    def _is_compact_table(self) -> bool:
        return self.preview_mode == "right" and self.size.width < 155

    def _setup_table_columns(self, force: bool = False) -> None:
        role_col = "TO" if self._is_sent_mailbox() else "FROM"
        compact = self._is_compact_table()
        sig = (role_col, self.sort_key, self.sort_desc, compact)
        if not force and sig == self._table_col_signature:
            return
        self._table_col_signature = sig
        t = self.query_one("#tbl", VimTable)
        t.clear(columns=True)
        if compact:
            t.add_column("ST", key="st", width=3)
            t.add_column(f"ACCT{self._sort_arrow('account')}", key="acct", width=10)
            t.add_column(f"{role_col}{self._sort_arrow('from')}", key="who", width=16)
            t.add_column(f"AGE{self._sort_arrow('date')}", key="age", width=5)
            t.add_column(f"SUBJECT{self._sort_arrow('subject')}", key="subj")
        else:
            t.add_column("ST", key="st", width=4)
            t.add_column(f"ACCT{self._sort_arrow('account')}", key="acct", width=11)
            t.add_column(f"{role_col}{self._sort_arrow('from')}", key="who", width=26)
            t.add_column(f"SIZE{self._sort_arrow('size')}", key="sz", width=6)
            t.add_column(f"AGE{self._sort_arrow('date')}", key="age", width=6)
            t.add_column(f"SUBJECT{self._sort_arrow('subject')}", key="subj")

    def _envelope_sort_tuple(self, e: Envelope) -> Any:
        who_str = (e.primary_to.display if self._is_sent_mailbox() else e.primary_from.display).lower()
        if self.sort_key == "from":
            return (who_str, e.timestamp)
        if self.sort_key == "subject":
            return (e.normalized_subject, e.timestamp)
        if self.sort_key == "size":
            return (e.size or 0, e.timestamp)
        if self.sort_key == "account":
            return (e.account, e.timestamp)
        if self.sort_key == "unread":
            return (1 if e.is_unread else 0, e.timestamp)
        return (e.timestamp, e.id)

    def _thread_sort_tuple(self, g: ThreadGroup) -> Any:
        e = g.latest
        who_str = (e.primary_to.display if self._is_sent_mailbox() else e.primary_from.display).lower()
        if self.sort_key == "from":
            return (who_str, e.timestamp)
        if self.sort_key == "subject":
            return (e.normalized_subject, e.timestamp)
        if self.sort_key == "size":
            return (g.total_size, e.timestamp)
        if self.sort_key == "account":
            return (e.account, e.timestamp)
        if self.sort_key == "unread":
            return (1 if g.is_unread else 0, e.timestamp)
        return (e.timestamp, e.id)

    def _update_rw_border(self) -> None:
        self.query_one("#table-frame", Vertical).set_class(not self.backend.read_only, "rw-armed")

    def _redraw_chrome(self) -> None:
        ctx_label = "all inboxes" if self.ctx == "all" else account_label(self.ctx)
        badges: list[str] = []
        if self.unread_only:
            badges.append("unread")
        if self.flagged_only:
            badges.append("flagged")
        if self.attachments_only:
            badges.append("att")
        if badges:
            ctx_label += f" ({','.join(badges)})"

        if self.threaded:
            unread_cnt = sum(
                item.unread_count for item in self.shown_items if isinstance(item, ThreadGroup)
            )
        else:
            unread_cnt = sum(
                1 for item in self.shown_items if isinstance(item, Envelope) and item.is_unread
            )

        sort_lbl = f"{self.sort_key.upper()} {'▼' if self.sort_desc else '▲'}"
        srv_total = self._total_server_count()
        vis_range = self._visual_range()
        vis_cnt = (vis_range[1] - vis_range[0] + 1) if vis_range else 0
        new_cnt = len(self._new_keys)

        self.query_one("#hdr", K9sHeader).update_hud(
            skin=self.skin,
            ctx_label=ctx_label,
            mailbox=self.mailbox,
            read_only=self.backend.read_only,
            threaded=self.threaded,
            preview_mode=self.preview_mode,
            shown=len(self.shown_items),
            loaded=len(self.raw_envelopes),
            total=srv_total,
            unread=unread_cnt,
            marked=len(self.marked_keys),
            visual_count=vis_cnt,
            new_count=new_cnt,
            sort_label=sort_lbl,
            status=self.status,
            server_search=self.server_search,
            accounts=self.accounts,
            width=self.size.width,
        )

        title_kind = "Search" if self.server_search else self.mailbox
        count_part = f"{len(self.shown_items)}"
        if srv_total is not None and srv_total > len(self.raw_envelopes):
            count_part = f"{len(self.shown_items)}/{srv_total}"
        elif len(self.shown_items) != len(self.raw_envelopes):
            count_part = f"{len(self.shown_items)}/{len(self.raw_envelopes)}"
        filt_part = f" </{safe_markup(self.filt)}>" if self.filt else ""
        search_part = f" <S:{safe_markup(self.server_search)}>" if self.server_search else ""
        th_part = " (threads)" if self.threaded else ""
        vis_part = f" · -- VISUAL ({vis_cnt}) --" if vis_cnt else ""
        rw_part = " · RW ARMED" if not self.backend.read_only else ""
        frame = self.query_one("#table-frame", Vertical)
        frame.border_title = f" {safe_markup(title_kind)}({safe_markup(self.ctx)})[{count_part}]{th_part}{filt_part}{search_part}{vis_part}{rw_part} "

        crumbs = [self.ctx, self.mailbox]
        if self.threaded:
            crumbs.append("threads")
        if self.server_search:
            crumbs.append(f"S:{self.server_search[:18]}")
        if self.filt:
            crumbs.append(f"/{self.filt[:18]}")
        if self._pivot_pending:
            crumbs.append("PIVOT")
        elif vis_cnt:
            crumbs.append(f"VISUAL:{vis_cnt}")

        right_parts: list[str] = []
        tbl = self.query_one("#tbl", VimTable)
        if self._pivot_pending:
            right_parts.append(
                f"[b {self.skin.accent}]PIVOT:[/] [{self.skin.accent}]<f>[/] sender  "
                f"[{self.skin.accent}]<d>[/] domain  [{self.skin.accent}]<s>[/] subject  "
                f"[{self.skin.accent}]<t>[/] thread  [{self.skin.search}]<S>[/] IMAP from  [dim]<esc> cancel[/]"
            )
        elif vis_cnt:
            if tbl.pending_count:
                right_parts.append(f"[b {self.skin.accent}]count:{tbl.pending_count}[/]")
            right_parts.append(
                f"[{self.skin.accent}]<M>[/] read  [{self.skin.accent}]<*>[/] star  "
                f"[{self.skin.accent}]<e/v>[/] arch/mv  [{self.skin.error}]<X>[/] del  "
                f"[{self.skin.accent2}]<space>[/] pin  [{self.skin.accent2}]<o>[/] flip  [dim]<esc> exit[/]"
            )
        else:
            if self.marked_keys:
                right_parts.append(f"[b {self.skin.flagged}]{len(self.marked_keys)} marked (<C-\\> clear)[/]")
            if self._undo_stack:
                right_parts.append(f"[{self.skin.accent2}]<U> undo({len(self._undo_stack)})[/]")
            if self._has_more_pages():
                right_parts.append(f"[{self.skin.accent}]<n> load more[/]")
            rtts = [self.backend.get_rtt_ms(a) for a in self._active_account_names()]
            valid_rtts = [r for r in rtts if r is not None]
            if valid_rtts:
                right_parts.append(f"[dim]{max(valid_rtts):.0f}ms[/]")
            right_parts.append(f"[dim]skin:{self.skin.name}[/]")
        self.query_one("#crumbs", CrumbBar).update_crumbs(crumbs, "  ·  ".join(right_parts), self.skin)

    def _visual_range(self) -> tuple[int, int] | None:
        if self.visual_anchor is None or not self.shown_items:
            return None
        t = self.query_one("#tbl", VimTable)
        n = len(self.shown_items)
        a = max(0, min(self.visual_anchor, n - 1))
        c = max(0, min(t.cursor_row, n - 1))
        return (a, c) if a <= c else (c, a)

    def _make_row_cells(self, item: Envelope | ThreadGroup, in_visual: bool) -> tuple[Text, Text]:
        keys = self._item_keys(item)
        marked = any(k in self.marked_keys for k in keys)
        is_new = any(k in self._new_keys for k in keys)

        if isinstance(item, ThreadGroup):
            env = item.latest
            st = Text()
            if in_visual:
                st.append("▌", style=f"bold {self.skin.search}")
            elif marked:
                st.append("✓", style=f"bold {self.skin.success}")
            elif is_new:
                st.append("+", style=f"bold {self.skin.success}")
            else:
                st.append("●" if item.is_unread else " ", style=self.skin.unread)
            st.append("★" if item.is_flagged else " ", style=self.skin.flagged)
            st.append("⊕" if item.has_attachment else ("↩" if item.is_answered else " "), style=self.skin.accent if item.has_attachment else self.skin.accent2)

            bold = "bold" if (item.is_unread or in_visual) else ""
            subj_style = f"bold {self.skin.search}" if in_visual else (f"bold {self.skin.success}" if is_new else (bold or self.skin.fg))
            subj_txt = Text()
            if item.count > 1:
                subj_txt.append(f"[{item.count}] ", style=f"bold {self.skin.accent}")
            subj_txt.append(env.subject or "(no subject)", style=subj_style)
            return st, subj_txt

        env = item
        st = Text()
        if in_visual:
            st.append("▌", style=f"bold {self.skin.search}")
        elif marked:
            st.append("✓", style=f"bold {self.skin.success}")
        elif is_new:
            st.append("+", style=f"bold {self.skin.success}")
        else:
            st.append("●" if env.is_unread else " ", style=self.skin.unread)
        st.append("★" if env.is_flagged else " ", style=self.skin.flagged)
        st.append("⊕" if env.has_attachment else ("↩" if env.is_answered else " "), style=self.skin.accent if env.has_attachment else self.skin.accent2)

        bold = "bold" if (env.is_unread or in_visual) else ""
        subj_style = f"bold {self.skin.search}" if in_visual else (f"bold {self.skin.success}" if is_new else (bold or self.skin.fg))
        return st, Text(env.subject or "(no subject)", style=subj_style)

    def _refresh_visual_cells(self) -> None:
        new_range = self._visual_range()
        old_range = self._last_visual_range
        if new_range == old_range:
            self._redraw_chrome()
            return
        old_set = set(range(old_range[0], old_range[1] + 1)) if old_range else set()
        new_set = set(range(new_range[0], new_range[1] + 1)) if new_range else set()
        changed = old_set ^ new_set
        t = self.query_one("#tbl", VimTable)
        for idx in changed:
            if 0 <= idx < len(self.shown_items):
                st, subj = self._make_row_cells(self.shown_items[idx], idx in new_set)
                try:
                    t.update_cell(str(idx), "st", st)
                    t.update_cell(str(idx), "subj", subj)
                except Exception:
                    pass
        self._last_visual_range = new_range
        self._redraw_chrome()

    def _find_row_by_key(self, target_key: tuple[str, str, str] | None) -> int | None:
        if target_key is None:
            return None
        for idx, item in enumerate(self.shown_items):
            if target_key in self._item_keys(item):
                return idx
        return None

    def redraw(self) -> None:
        self._setup_table_columns()

        # Snapshot current cursor & visual anchor keys BEFORE replacing shown_items!
        t = self.query_one("#tbl", VimTable)
        keep_row = t.cursor_row
        if self._cursor_key is None and 0 <= keep_row < len(self.shown_items):
            self._cursor_key = self._item_primary_key(self.shown_items[keep_row])
        if self.visual_anchor is not None and self._visual_anchor_key is None and 0 <= self.visual_anchor < len(self.shown_items):
            self._visual_anchor_key = self._item_primary_key(self.shown_items[self.visual_anchor])

        filtered_envs = [
            e for e in self.raw_envelopes
            if (not self.unread_only or e.is_unread)
            and (not self.flagged_only or e.is_flagged)
            and (not self.attachments_only or e.has_attachment)
        ]

        if self.threaded:
            groups = build_threads(filtered_envs)
            vis_groups = [g for g in groups if match_thread(g, self.filt)]
            vis_groups.sort(key=self._thread_sort_tuple, reverse=self.sort_desc)
            self.shown_items = list(vis_groups)
        else:
            vis_envs = [e for e in filtered_envs if match_envelope(e, self.filt)]
            vis_envs.sort(key=self._envelope_sort_tuple, reverse=self.sort_desc)
            self.shown_items = list(vis_envs)

        # Resolve stable cursor and Visual anchor by key (fallback to clamped row index)
        if self.shown_items:
            resolved_cursor = self._find_row_by_key(self._cursor_key)
            clamped_cursor = resolved_cursor if resolved_cursor is not None else max(0, min(keep_row, len(self.shown_items) - 1))
            if self.visual_anchor is not None:
                resolved_anchor = self._find_row_by_key(self._visual_anchor_key)
                if resolved_anchor is not None:
                    self.visual_anchor = resolved_anchor
                else:
                    self.visual_anchor = max(0, min(self.visual_anchor, len(self.shown_items) - 1))
        else:
            clamped_cursor = 0
            self.visual_anchor = None
            self._visual_anchor_key = None

        vis_range = None
        if self.visual_anchor is not None and self.shown_items:
            lo, hi = (self.visual_anchor, clamped_cursor) if self.visual_anchor <= clamped_cursor else (clamped_cursor, self.visual_anchor)
            vis_range = (lo, hi)

        t.clear()

        is_sent = self._is_sent_mailbox()
        compact = self._is_compact_table()
        who_w = 16 if compact else 26
        for idx, item in enumerate(self.shown_items):
            in_vis = vis_range is not None and vis_range[0] <= idx <= vis_range[1]
            st, subj_txt = self._make_row_cells(item, in_vis)
            if isinstance(item, ThreadGroup):
                env = item.latest
                who_label = ", ".join(item.participants[:2])
                if len(item.participants) > 2:
                    who_label += f" +{len(item.participants) - 2}"
                if is_sent:
                    who_label = env.primary_to.display or who_label
                bold = "bold" if item.is_unread else ""
                sz = format_size(item.total_size)
            else:
                env = item
                who_label = env.primary_to.display if is_sent else env.primary_from.display
                bold = "bold" if env.is_unread else ""
                sz = format_size(env.size)

            if compact:
                t.add_row(
                    st,
                    Text(account_label(env.account), style=self._account_color(env.account)),
                    Text((who_label or "-")[:who_w], style=bold),
                    Text(format_age(env.date), style="dim"),
                    subj_txt,
                    key=str(idx),
                )
            else:
                t.add_row(
                    st,
                    Text(account_label(env.account), style=self._account_color(env.account)),
                    Text((who_label or "-")[:who_w], style=bold),
                    Text(sz, style="dim"),
                    Text(format_age(env.date), style="dim"),
                    subj_txt,
                    key=str(idx),
                )

        if self.shown_items:
            t.move_cursor(row=clamped_cursor)
            self._cursor_key = self._item_primary_key(self.shown_items[clamped_cursor])
            self._last_visual_range = self._visual_range()
            self._redraw_chrome()
            if self.preview_mode != "off":
                self._schedule_preview(self._current_envelope(), preserve_if_same=True)
        else:
            self._cursor_key = None
            self._last_visual_range = None
            self._redraw_chrome()

    # ------------------------------------------------------------------
    # Selection, Focus & Preview Pane
    # ------------------------------------------------------------------

    def _current_item(self) -> Envelope | ThreadGroup | None:
        t = self.query_one("#tbl", VimTable)
        if 0 <= t.cursor_row < len(self.shown_items):
            return self.shown_items[t.cursor_row]
        return None

    def _current_envelope(self) -> Envelope | None:
        item = self._current_item()
        if isinstance(item, ThreadGroup):
            return item.latest
        return item

    def _target_envelopes(self) -> list[Envelope]:
        selected: list[Envelope] = []
        seen: set[tuple[str, str, str]] = set()

        vis = self._visual_range()
        if vis is not None:
            for idx in range(vis[0], vis[1] + 1):
                item = self.shown_items[idx]
                envs = item.messages if isinstance(item, ThreadGroup) else [item]
                for e in envs:
                    if e.key not in seen:
                        seen.add(e.key)
                        selected.append(e)

        if self.marked_keys:
            by_key = {e.key: e for e in self.raw_envelopes}
            for k in self.marked_keys:
                e = by_key.get(k)
                if e is not None and e.key not in seen:
                    seen.add(e.key)
                    selected.append(e)

        if selected:
            return selected

        item = self._current_item()
        if isinstance(item, ThreadGroup):
            return list(item.messages)
        if isinstance(item, Envelope):
            return [item]
        return []

    @on(DataTable.RowHighlighted, "#tbl")
    def _on_row_highlighted(self, ev: DataTable.RowHighlighted) -> None:
        if ev.row_key is not None and ev.row_key.value is not None:
            idx = int(ev.row_key.value)
            if 0 <= idx < len(self.shown_items):
                self._cursor_key = self._item_primary_key(self.shown_items[idx])
        if self.visual_anchor is not None:
            self._refresh_visual_cells()
        if self.preview_mode == "off":
            return
        if ev.row_key is None or ev.row_key.value is None:
            return
        idx = int(ev.row_key.value)
        if 0 <= idx < len(self.shown_items):
            item = self.shown_items[idx]
            env = item.latest if isinstance(item, ThreadGroup) else item
            self._schedule_preview(env)

    @on(VimTable.MotionRequested, "#tbl")
    def _on_motion_requested(self, ev: VimTable.MotionRequested) -> None:
        if self.visual_anchor is not None:
            self._refresh_visual_cells()

    def _schedule_preview(self, env: Envelope | None, *, preserve_if_same: bool = False) -> None:
        if self._pv_timer is not None:
            self._pv_timer.stop()
            self._pv_timer = None
        if env is None or self.preview_mode == "off":
            return
        if preserve_if_same and self._pv_last_key == env.key:
            return

        # Increment generation even on cache hits so any older in-flight fetch is ignored!
        self._pv_gen += 1
        gen = self._pv_gen
        acct_col = self._account_color(env.account)
        cached = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        if cached is not None:
            self._pv_last_key = env.key
            self.query_one("#preview-pane", PreviewPane).show_message(
                cached, self.skin, acct_col, collapse_quotes=self.cfg.collapse_quotes
            )
            return

        self._pv_timer = self.set_timer(0.14, lambda: self._trigger_preview_fetch(gen, env))

    def _trigger_preview_fetch(self, gen: int, env: Envelope) -> None:
        if gen != self._pv_gen or self.preview_mode == "off":
            return
        acct_col = self._account_color(env.account)
        self.query_one("#preview-pane", PreviewPane).show_loading(env, self.skin, acct_col)
        self._fetch_preview(gen, env, acct_col)

    def _apply_preview(
        self,
        gen: int,
        env: Envelope,
        acct_col: str,
        detail: MessageDetail | None,
        doc: RenderedDocument | None,
        err: str | None,
    ) -> None:
        if gen != self._pv_gen or self.preview_mode == "off":
            return
        pv = self.query_one("#preview-pane", PreviewPane)
        if err:
            pv.show_error(env, err, self.skin, acct_col)
        elif detail is not None:
            self._pv_last_key = env.key
            pv.show_message(detail, self.skin, acct_col, collapse_quotes=self.cfg.collapse_quotes, doc=doc)

    @work(thread=True, exit_on_error=False)
    def _fetch_preview(self, gen: int, env: Envelope, acct_col: str) -> None:
        try:
            detail = self.backend.read_message(env.account, env.mailbox, env.id)
            doc = render_message_document(
                detail,
                prefer="auto",
                collapse_quotes=self.cfg.collapse_quotes,
                accent=self.skin.accent,
                accent2=self.skin.accent2,
                quote_color=self.skin.quote,
                link_color=self.skin.link,
                fg=self.skin.fg,
                crumb_fg=self.skin.crumb_fg,
                surface=self.skin.panel,
                warning_color=self.skin.error,
            )
            if gen == self._pv_gen:
                self.app.call_from_thread(self._apply_preview, gen, env, acct_col, detail, doc, None)
        except Exception as exc:
            if gen == self._pv_gen:
                self.app.call_from_thread(self._apply_preview, gen, env, acct_col, None, None, str(exc))

    def action_preview_scroll(self, delta: int) -> None:
        if self.preview_mode == "off":
            return
        self.query_one("#preview-pane", PreviewPane).scroll_lines(delta)

    def action_swap_focus(self) -> None:
        if self.preview_mode == "off":
            return
        tbl = self.query_one("#tbl", VimTable)
        pv_scroll = self.query_one("#pv-scroll", VerticalScroll)
        if tbl.has_focus:
            pv_scroll.focus()
        else:
            tbl.focus()

    @on(VimTable.MarkToggled, "#tbl")
    def _on_mark_toggled(self, ev: VimTable.MarkToggled) -> None:
        if self.visual_anchor is not None and self.shown_items:
            n = len(self.shown_items)
            a = max(0, min(self.visual_anchor, n - 1))
            b = max(0, min(ev.row_index, n - 1))
            lo, hi = (a, b) if a <= b else (b, a)
            for idx in range(lo, hi + 1):
                for k in self._item_keys(self.shown_items[idx]):
                    self.marked_keys.add(k)
            self.visual_anchor = None
            self._visual_anchor_key = None
            self.query_one("#tbl", VimTable).pending_count = 0
            self.redraw()
            return
        if 0 <= ev.row_index < len(self.shown_items):
            keys = self._item_keys(self.shown_items[ev.row_index])
            if all(k in self.marked_keys for k in keys):
                self.marked_keys.difference_update(keys)
            else:
                self.marked_keys.update(keys)
            self.redraw()

    @on(VimTable.MarksCleared, "#tbl")
    def _on_marks_cleared(self, ev: VimTable.MarksCleared) -> None:
        changed = bool(self.marked_keys) or self.visual_anchor is not None
        self.marked_keys.clear()
        self.visual_anchor = None
        self._visual_anchor_key = None
        self.query_one("#tbl", VimTable).pending_count = 0
        if changed:
            self.redraw()

    # ------------------------------------------------------------------
    # Opening Messages & Threads
    # ------------------------------------------------------------------

    @on(DataTable.RowSelected, "#tbl")
    def _on_row_selected(self, ev: DataTable.RowSelected) -> None:
        idx = int(ev.row_key.value)
        if not (0 <= idx < len(self.shown_items)):
            return
        item = self.shown_items[idx]
        dl_dir = Path(self.cfg.download_dir)
        if isinstance(item, ThreadGroup) and item.count > 1:
            self.push_screen(
                ThreadScreen(
                    self.backend,
                    item,
                    self.skin,
                    dl_dir,
                    collapse_quotes=self.cfg.collapse_quotes,
                    trusted_authserv_ids=self.cfg.trusted_authserv_ids,
                    on_mutated=self._on_child_mutated,
                    on_record_undo=self._record_undo,
                )
            )
            return

        if self.threaded:
            flat = [g.latest for g in self.shown_items if isinstance(g, ThreadGroup)]
        else:
            flat = [e for e in self.shown_items if isinstance(e, Envelope)]
        self.push_screen(
            ReaderScreen(
                self.backend,
                flat,
                idx,
                self.skin,
                dl_dir,
                collapse_quotes=self.cfg.collapse_quotes,
                trusted_authserv_ids=self.cfg.trusted_authserv_ids,
                on_mutated=self._on_child_mutated,
                on_closed=self._on_reader_closed,
                on_record_undo=self._record_undo,
            )
        )

    def _on_child_mutated(self) -> None:
        accts = self._active_account_names()
        if not self.server_search:
            self.raw_envelopes = self._collect_cached_envelopes(accts, self.mailbox)
        self.redraw()

    def _on_reader_closed(self, last_key: tuple[str, str, str]) -> None:
        """Sync main table cursor to the last message read inside ReaderScreen."""
        self._cursor_key = last_key
        row = self._find_row_by_key(last_key)
        if row is not None:
            self.query_one("#tbl", VimTable).move_cursor(row=row)

    # ------------------------------------------------------------------
    # Pivots (=f / =d / =s / =t / =S) & Last View (-) & Saved Views
    # ------------------------------------------------------------------

    def action_start_pivot(self) -> None:
        if not self._current_envelope():
            return
        self._pivot_pending = True
        self._redraw_chrome()

    def _apply_pivot(self, kind: str) -> None:
        env = self._current_envelope()
        if not env:
            self._redraw_chrome()
            return
        if kind == "f":
            addr = env.primary_from.email or env.primary_from.display
            if addr:
                self.filt = f"from:{addr}"
        elif kind == "d":
            dom = env.primary_from.domain
            if dom:
                self.filt = f"from:@{dom}"
        elif kind == "s":
            ns = env.normalized_subject
            if ns:
                self.filt = f'subj:"{ns}"'
        elif kind == "t":
            ns = env.normalized_subject
            if ns:
                self.filt = f'acct:{env.account} subj:"{ns}"'
        elif kind == "S":
            addr = env.primary_from.email or env.primary_from.display
            self.query_one("#cmdbar", CommandBar).open_mode("S", f"from:{addr}" if addr else "")
            self._redraw_chrome()
            return
        self.redraw()

    def action_toggle_last_view(self) -> None:
        if self._prev_view is None:
            self.notify("No previous view yet", timeout=2, markup=False)
            return
        prev_ctx, prev_mb = self._prev_view
        self._prev_view = (self.ctx, self.mailbox)
        self.ctx = prev_ctx
        self.mailbox = prev_mb
        self.server_search = ""
        self.marked_keys.clear()
        self.visual_anchor = None
        self._visual_anchor_key = None
        self._new_keys.clear()
        self._pv_last_key = None
        self._refresh_mailbox_list()
        accts = self._active_account_names()
        cached = self._collect_cached_envelopes(accts, self.mailbox)
        self.raw_envelopes = cached
        self.redraw()
        if not cached or any(self.backend.get_cached_folder(a, self.mailbox) is None for a in accts):
            self.action_refresh()

    def apply_saved_view(self, view: SavedView) -> None:
        self._prev_view = (self.ctx, self.mailbox)
        self.ctx = view.context if (view.context == "all" or any(a.name == view.context for a in self.accounts)) else "all"
        self.mailbox = self._resolve_role_or_name(view.mailbox)
        self.filt = view.filter
        self.server_search = view.search
        self.unread_only = view.unread_only
        if view.sort in SORT_MODES:
            self.sort_key = view.sort
        if view.threaded is not None:
            self.threaded = view.threaded
        self.marked_keys.clear()
        self.visual_anchor = None
        self._visual_anchor_key = None
        self._pv_last_key = None
        self._refresh_mailbox_list()
        accts = self._active_account_names()
        self.raw_envelopes = self._collect_cached_envelopes(accts, self.mailbox) if not self.server_search else []
        self.redraw()
        if self.server_search or not self.raw_envelopes:
            self.action_refresh()

    # ------------------------------------------------------------------
    # Context, Mailbox, View & Skin Actions
    # ------------------------------------------------------------------

    def _resolve_role_or_name(self, role_or_name: str) -> str:
        accts = self._active_account_names() or [a.name for a in self.accounts]
        if accts:
            return self.backend.resolve_mailbox_for_role(accts[0], role_or_name)
        return role_or_name

    def switch_context(self, ctx: str) -> None:
        if ctx != self.ctx:
            self._prev_view = (self.ctx, self.mailbox)
        self.ctx = ctx
        self.marked_keys.clear()
        self.visual_anchor = None
        self._visual_anchor_key = None
        self._new_keys.clear()
        self._pv_last_key = None
        self.query_one("#tbl", VimTable).pending_count = 0
        self._refresh_mailbox_list()
        accts = self._active_account_names()
        if self.server_search:
            self.raw_envelopes = []
            self.redraw()
            self.action_refresh()
            return
        cached = self._collect_cached_envelopes(accts, self.mailbox)
        missing = [a for a in accts if self.backend.get_cached_folder(a, self.mailbox) is None]
        self.raw_envelopes = cached
        self.redraw()
        if missing:
            self.action_refresh()

    def switch_mailbox(self, mailbox: str) -> None:
        if mailbox != self.mailbox:
            self._prev_view = (self.ctx, self.mailbox)
        self.mailbox = mailbox
        self.server_search = ""
        self.marked_keys.clear()
        self.visual_anchor = None
        self._visual_anchor_key = None
        self._new_keys.clear()
        self._pv_last_key = None
        self.query_one("#tbl", VimTable).pending_count = 0
        accts = self._active_account_names()
        # Hydrate target mailbox from SQLite if not yet in RAM
        if any(self.backend.get_cached_folder(a, mailbox) is None for a in accts):
            self.backend.hydrate_from_disk(accts, mailbox)
        cached = self._collect_cached_envelopes(accts, mailbox)
        missing = [a for a in accts if (e := self.backend.get_cached_folder(a, mailbox)) is None or e.from_disk]
        self.raw_envelopes = cached
        self.redraw()
        if missing or not cached:
            self.action_refresh()

    def apply_skin(self, name: str) -> None:
        if name not in SKINS:
            self.notify(f"Unknown skin '{name}'. Choices: {', '.join(SKINS)}", severity="warning", timeout=4, markup=False)
            return
        self.skin = SKINS[name]
        self.cfg.skin = name
        self.cfg.save()
        self.theme = f"m9s-{name}"
        self._pv_last_key = None
        self.redraw()
        self.notify(f"Skin switched to {name}", title="m9s", timeout=2, markup=False)

    def set_read_only(self, read_only: bool, reason: str = "") -> None:
        self.backend.read_only = read_only
        if not read_only:
            self._rw_last_activity = time.monotonic()
        self._update_rw_border()
        self._redraw_chrome()
        if read_only:
            why = f" ({reason})" if reason else ""
            self.notify(f"Read-only mode locked [RO]{why} — no IMAP changes possible", title="m9s", timeout=3, markup=False)
        else:
            self.notify(
                "Write triage unlocked [RW] — M read, * star, e archive, v move, X delete, U undo",
                severity="warning",
                title="m9s",
                timeout=4,
                markup=False,
            )

    def set_preview_mode(self, mode: str) -> None:
        if mode not in ("off", "bottom", "right"):
            return
        self.preview_mode = mode
        if mode != "off":
            self._last_split_mode = mode
        self.cfg.preview_mode = mode
        self.cfg.save()
        ws = self.query_one("#workspace", Container)
        ws.remove_class("layout-off", "layout-bottom", "layout-right")
        ws.add_class(f"layout-{mode}")
        self.redraw()
        if mode != "off":
            self._pv_last_key = None
            self._schedule_preview(self._current_envelope())

    def action_digit_key(self, digit: int) -> None:
        if self.visual_anchor is not None:
            tbl = self.query_one("#tbl", VimTable)
            if tbl.pending_count == 0 and digit == 0:
                return
            tbl.pending_count = min(999, tbl.pending_count * 10 + digit)
            self._redraw_chrome()
            return
        if digit == 0:
            self.switch_context("all")
        elif 1 <= digit <= len(self.accounts):
            self.switch_context(self.accounts[digit - 1].name)

    def action_toggle_visual(self) -> None:
        if not self.shown_items:
            return
        tbl = self.query_one("#tbl", VimTable)
        tbl.pending_count = 0
        if self.visual_anchor is None:
            idx = max(0, min(tbl.cursor_row, len(self.shown_items) - 1))
            self.visual_anchor = idx
            self._visual_anchor_key = self._item_primary_key(self.shown_items[idx])
        else:
            self.visual_anchor = None
            self._visual_anchor_key = None
        self._refresh_visual_cells()

    def action_mark_all_visible(self) -> None:
        if not self.shown_items:
            return
        visible_keys: set[tuple[str, str, str]] = set()
        for item in self.shown_items:
            visible_keys.update(self._item_keys(item))
        if visible_keys.issubset(self.marked_keys):
            self.marked_keys -= visible_keys
        else:
            self.marked_keys |= visible_keys
        self.visual_anchor = None
        self._visual_anchor_key = None
        self.query_one("#tbl", VimTable).pending_count = 0
        self.redraw()

    def action_links_or_swap_visual(self) -> None:
        if self.visual_anchor is not None and self.shown_items:
            tbl = self.query_one("#tbl", VimTable)
            old_cursor = max(0, min(tbl.cursor_row, len(self.shown_items) - 1))
            old_anchor = max(0, min(self.visual_anchor, len(self.shown_items) - 1))
            self.visual_anchor = old_cursor
            self._visual_anchor_key = self._item_primary_key(self.shown_items[old_cursor])
            tbl.move_cursor(row=old_anchor)
            self._refresh_visual_cells()
            return
        self.action_links_current()

    def action_toggle_unread(self) -> None:
        self.unread_only = not self.unread_only
        self.redraw()

    def action_toggle_flagged(self) -> None:
        self.flagged_only = not self.flagged_only
        self.redraw()

    def action_toggle_attachments(self) -> None:
        self.attachments_only = not self.attachments_only
        self.redraw()

    def action_toggle_threads(self) -> None:
        self.threaded = not self.threaded
        self.cfg.threaded = self.threaded
        self.cfg.save()
        self.redraw()

    def action_toggle_preview(self) -> None:
        if self.preview_mode == "off":
            target = self._last_split_mode if self.size.width >= 115 else "bottom"
            self.set_preview_mode(target)
        else:
            self.set_preview_mode("off")

    def action_cycle_preview_layout(self) -> None:
        order = {"off": "bottom", "bottom": "right", "right": "off"}
        self.set_preview_mode(order[self.preview_mode])

    def action_cycle_sort(self) -> None:
        idx = (SORT_MODES.index(self.sort_key) + 1) % len(SORT_MODES)
        self.sort_key = SORT_MODES[idx]
        self.sort_desc = self.sort_key in ("date", "size", "unread")
        self.redraw()

    def action_sort_by(self, key: str) -> None:
        if key not in SORT_MODES:
            return
        if self.sort_key == key:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_key = key
            self.sort_desc = key in ("date", "size", "unread")
        self.redraw()

    def action_root_q_hint(self) -> None:
        # k9s parity: avoid accidental exit when double-pressing q from Reader
        self.notify("Press :q or Ctrl-c to quit m9s", title="m9s", timeout=2, markup=False)

    # ------------------------------------------------------------------
    # Command Bar (:command, /filter, S IMAP search)
    # ------------------------------------------------------------------

    def action_open_command(self) -> None:
        self.query_one("#cmdbar", CommandBar).open_mode(":", "")

    def action_open_filter(self) -> None:
        self.query_one("#cmdbar", CommandBar).open_mode("/", self.filt)

    def action_open_search(self) -> None:
        self.query_one("#cmdbar", CommandBar).open_mode("S", self.server_search)

    def action_clear_or_escape(self) -> None:
        bar = self.query_one("#cmdbar", CommandBar)
        if bar.has_class("open"):
            bar.action_cancel()
            return
        if self._pivot_pending:
            self._pivot_pending = False
            self._redraw_chrome()
            return
        if self.visual_anchor is not None:
            self.visual_anchor = None
            self._visual_anchor_key = None
            self.query_one("#tbl", VimTable).pending_count = 0
            self._refresh_visual_cells()
            return
        # Esc clears filter -> server search -> quick toggles (never silently discards pinned marks; use Ctrl-\)
        changed = False
        if self.filt:
            self.filt = ""
            changed = True
        elif self.server_search:
            self.server_search = ""
            self.raw_envelopes = self._collect_cached_envelopes(self._active_account_names(), self.mailbox)
            changed = True
        elif self.unread_only or self.flagged_only or self.attachments_only:
            self.unread_only = False
            self.flagged_only = False
            self.attachments_only = False
            changed = True
        if changed:
            self.redraw()
        self.query_one("#tbl", VimTable).focus()

    @on(CommandBar.FilterChanged)
    def _on_live_filter(self, ev: CommandBar.FilterChanged) -> None:
        self.filt = ev.value.strip()
        self.redraw()

    @on(CommandBar.Cancelled)
    def _on_cmd_cancelled(self, ev: CommandBar.Cancelled) -> None:
        if ev.mode == "/":
            self.filt = ""
            self.redraw()
        self.query_one("#tbl", VimTable).focus()

    @on(CommandBar.CommandSubmitted)
    def _on_cmd_submitted(self, ev: CommandBar.CommandSubmitted) -> None:
        self.query_one("#tbl", VimTable).focus()
        if ev.mode == "/":
            self.filt = ev.value
            self.redraw()
        elif ev.mode == "S":
            self.server_search = ev.value
            if ev.value:
                self.action_refresh()
            else:
                self.raw_envelopes = self._collect_cached_envelopes(self._active_account_names(), self.mailbox)
                self.redraw()
        elif ev.mode == ":":
            self.execute_command(ev.value)

    def execute_command(self, raw_cmd: str) -> None:
        cmd_str = raw_cmd.lstrip(":").strip()
        if not cmd_str:
            return
        parts = cmd_str.split(None, 1)
        head = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        lookup = build_command_lookup(
            [a.name for a in self.accounts],
            self.known_mailbox_names(),
            list(self.saved_views.keys()),
        )
        target = lookup.get(head)
        if target is None:
            self.notify(f"Unknown command ':{head}' — press ? for help", severity="warning", timeout=3, markup=False)
            return

        if target.startswith("view:"):
            v = self.saved_views.get(target[5:])
            if v:
                self.apply_saved_view(v)
        elif target.startswith("ctx:"):
            self.switch_context(target[4:])
        elif target.startswith("mb:"):
            self.switch_mailbox(target[3:])
        elif target in ("inbox", "sent", "drafts", "junk", "trash", "archive", "spam"):
            self.switch_mailbox(self._resolve_role_or_name(target))
        elif target == "mailboxes":
            if arg:
                self.switch_mailbox(arg)
            else:
                self.action_mailbox()
        elif target == "accounts":
            self.action_accounts()
        elif target == "pulse":
            self.action_pulse()
        elif target == "search":
            if arg:
                self.server_search = arg
                self.action_refresh()
            else:
                self.action_open_search()
        elif target == "threads":
            if not self.threaded:
                self.action_toggle_threads()
        elif target == "flat":
            if self.threaded:
                self.action_toggle_threads()
        elif target == "preview":
            if arg in ("off", "bottom", "right"):
                self.set_preview_mode(arg)
            else:
                self.action_toggle_preview()
        elif target == "unread":
            self.action_toggle_unread()
        elif target == "flagged":
            self.action_toggle_flagged()
        elif target == "attachments":
            self.action_toggle_attachments()
        elif target == "clear":
            self.filt = ""
            self.server_search = ""
            self.unread_only = False
            self.flagged_only = False
            self.attachments_only = False
            self.marked_keys.clear()
            self.visual_anchor = None
            self._visual_anchor_key = None
            self.query_one("#tbl", VimTable).pending_count = 0
            self.raw_envelopes = self._collect_cached_envelopes(self._active_account_names(), self.mailbox)
            self.redraw()
        elif target == "more":
            self.action_load_more()
        elif target == "refresh":
            self.action_refresh()
        elif target == "skin":
            if arg:
                self.apply_skin(arg)
            else:
                names = list(SKINS.keys())
                nxt = names[(names.index(self.skin.name) + 1) % len(names)]
                self.apply_skin(nxt)
        elif target == "rw":
            self.set_read_only(False)
        elif target == "ro":
            self.set_read_only(True)
        elif target == "undo":
            self.action_undo_last()
        elif target == "sort":
            if arg in SORT_MODES:
                self.action_sort_by(arg)
            else:
                self.action_cycle_sort()
        elif target == "all":
            self.switch_context("all")
        elif target == "help":
            self.action_help()
        elif target == "quit":
            self.exit()

    # ------------------------------------------------------------------
    # Resource Views & Inspectors
    # ------------------------------------------------------------------

    def action_accounts(self) -> None:
        def chosen(ctx: str | None) -> None:
            if ctx:
                self.switch_context(ctx)

        self.push_screen(AccountsScreen(self.backend, self.accounts, self.mailbox, self.ctx, self.skin), chosen)

    def action_mailbox(self) -> None:
        def chosen(mb: str | None) -> None:
            if mb:
                self.switch_mailbox(mb)

        self.push_screen(MailboxesScreen(self.mailboxes, self.mailbox, self.ctx, self.skin), chosen)

    def action_pulse(self) -> None:
        all_envs = self._collect_cached_envelopes([a.name for a in self.accounts], self.mailbox)
        envs = all_envs or list(self.raw_envelopes)

        def on_filter(filt_expr: str | None) -> None:
            if filt_expr:
                self.filt = filt_expr
                self.redraw()

        self.push_screen(PulseScreen(self.backend, self.accounts, envs, self.mailbox, self.skin), on_filter)

    def action_describe_current(self) -> None:
        env = self._current_envelope()
        if not env:
            return
        cached = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        self.push_screen(
            DescribeScreen(
                self.backend,
                env,
                self.skin,
                Path(self.cfg.download_dir),
                cached,
                trusted_authserv_ids=self.cfg.trusted_authserv_ids,
            )
        )

    def action_raw_current(self) -> None:
        env = self._current_envelope()
        if not env:
            return
        self.push_screen(RawSourceScreen(self.backend, env, self.skin, Path(self.cfg.download_dir)))

    def action_attachments_current(self) -> None:
        env = self._current_envelope()
        if not env:
            return
        self._open_attachments_for(env)

    @work(thread=True, exit_on_error=False)
    def _open_attachments_for(self, env: Envelope) -> None:
        try:
            msg = self.backend.read_message(env.account, env.mailbox, env.id)
            parts = [p for p in msg.parts if p.role in ("attachment", "inline")]
            if not parts:
                self.app.call_from_thread(self.notify, "No attachments on this message", timeout=2, markup=False)
                return
            self.app.call_from_thread(
                self.push_screen,
                AttachmentsModal(self.backend, msg, Path(self.cfg.download_dir), self.skin),
            )
        except Exception as exc:
            self.app.call_from_thread(self.notify, f"Error reading message: {exc}", severity="error", timeout=4, markup=False)

    def action_links_current(self) -> None:
        env = self._current_envelope()
        if not env:
            return
        self._open_links_for(env)

    @work(thread=True, exit_on_error=False)
    def _open_links_for(self, env: Envelope) -> None:
        try:
            msg = self.backend.read_message(env.account, env.mailbox, env.id)
            links = extract_message_links(msg)
            if not links:
                self.app.call_from_thread(self.notify, "No links found in this message", timeout=2, markup=False)
                return
            self.app.call_from_thread(self.push_screen, LinksModal(links, self.skin))
        except Exception as exc:
            self.app.call_from_thread(self.notify, f"Error reading message: {exc}", severity="error", timeout=4, markup=False)

    def action_copy_current(self) -> None:
        env = self._current_envelope()
        if not env:
            return
        cached = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        self.push_screen(CopyModal(env, cached, self.skin))

    def action_help(self) -> None:
        self.push_screen(HelpScreen(self.skin))

    # ------------------------------------------------------------------
    # Triage Mutations + 10-Step Undo (Gated by :rw / --rw)
    # ------------------------------------------------------------------

    def _guard_writable(self) -> bool:
        if self.backend.read_only:
            sel = len(self._target_envelopes())
            keep_msg = f" ({sel} selected — preserved)" if (self.visual_anchor is not None or self.marked_keys) else ""
            self.notify(
                f"Read-only mode [RO] — run :rw to unlock flag/archive/move/delete{keep_msg}",
                severity="warning",
                timeout=4,
                markup=False,
            )
            return False
        self._rw_last_activity = time.monotonic()
        return True

    def _record_undo(self, account: str, orig_mb: str, dest_mb: str, envs: list[Envelope]) -> None:
        if not dest_mb or not envs:
            return
        self._undo_stack.append((account, orig_mb, dest_mb, list(envs)))
        if len(self._undo_stack) > 10:
            del self._undo_stack[0]
        self._redraw_chrome()

    def _format_target_summary(self, targets: list[Envelope]) -> str:
        accts = sorted({account_label(e.account) for e in targets})
        visible_keys: set[tuple[str, str, str]] = set()
        for item in self.shown_items:
            visible_keys.update(self._item_keys(item))
        hidden = sum(1 for e in targets if e.key not in visible_keys)

        lines = [f"Accounts: {', '.join(accts)}   Count: {len(targets)}"]
        if hidden:
            lines.append(f"Warning: {hidden} selected message(s) are hidden by the current filter.")
        lines.append("")
        for e in targets[:5]:
            lines.append(f"  • [{e.account}@] {(e.subject or '(no subject)')[:56]}")
        if len(targets) > 5:
            lines.append(f"  … and {len(targets) - 5} more")
        return "\n".join(lines)

    def action_triage_toggle_seen(self) -> None:
        if not self._guard_writable():
            return
        targets = self._target_envelopes()
        if not targets:
            return
        enable = any(e.is_unread for e in targets)
        self._run_flag_batch(targets, "seen", enable)

    def action_triage_toggle_flag(self) -> None:
        if not self._guard_writable():
            return
        targets = self._target_envelopes()
        if not targets:
            return
        enable = not all(e.is_flagged for e in targets)
        self._run_flag_batch(targets, "flagged", enable)

    @work(thread=True, exit_on_error=False)
    def _run_flag_batch(self, targets: list[Envelope], flag: str, enable: bool) -> None:
        grouped: dict[tuple[str, str], list[Envelope]] = {}
        for e in targets:
            grouped.setdefault((e.account, e.mailbox), []).append(e)
        succeeded = 0
        errs: list[str] = []
        for (acct, mb), envs in grouped.items():
            try:
                self.backend.set_flag(acct, mb, [e.id for e in envs], flag, enable)
                for e in envs:
                    e.set_flag_local(flag, enable)
                succeeded += len(envs)
            except (ReadOnlyError, Exception) as exc:
                errs.append(f"{acct}: {exc}")

        def done() -> None:
            # Keep visual selection / marks intact so users can chain M (mark read) -> X (delete)!
            self.redraw()
            if errs:
                self.notify(f"Flag error ({succeeded}/{len(targets)} ok): {errs[0]}", severity="error", timeout=5, markup=False)
            else:
                verb = "Set" if enable else "Cleared"
                self.notify(f"{verb} '{flag}' on {succeeded} message(s)", title="m9s", timeout=3, markup=False)

        self.app.call_from_thread(done)

    def action_triage_archive(self) -> None:
        if not self._guard_writable():
            return
        targets = self._target_envelopes()
        if not targets:
            return
        dest_by_acct = {e.account: self.backend.resolve_mailbox_for_role(e.account, "archive") for e in targets}
        dest_label = ", ".join(sorted(set(dest_by_acct.values())))

        def confirmed(ok: bool) -> None:
            if ok:
                self._run_move_batch(targets, dest_by_acct)

        self.push_screen(
            ConfirmModal(
                f"Archive {len(targets)} message(s) → {dest_label}?",
                self._format_target_summary(targets),
            ),
            confirmed,
        )

    def action_triage_move(self) -> None:
        if not self._guard_writable():
            return
        targets = self._target_envelopes()
        if not targets:
            return

        # Intersect mailboxes when moving across multiple accounts so destination exists on all targeted accounts
        target_accts = sorted({e.account for e in targets})
        if len(target_accts) == 1:
            mbs = self.backend.get_cached_mailboxes(target_accts[0]) or self.mailboxes
        else:
            common: set[str] | None = None
            by_low: dict[str, MailboxInfo] = {}
            for a in target_accts:
                am = self.backend.get_cached_mailboxes(a) or self.mailboxes
                names = {m.name.lower() for m in am}
                for m in am:
                    by_low.setdefault(m.name.lower(), m)
                common = names if common is None else (common & names)
            mbs = [by_low[k] for k in sorted(common or [])] or self.mailboxes

        def on_dest(dest: str | None) -> None:
            if not dest or dest.lower() == self.mailbox.lower():
                return

            def confirmed(ok: bool) -> None:
                if ok:
                    self._run_move_batch(targets, {a: dest for a in target_accts})

            self.push_screen(
                ConfirmModal(
                    f"Move {len(targets)} message(s) → {dest}?",
                    self._format_target_summary(targets),
                ),
                confirmed,
            )

        self.push_screen(
            MailboxesScreen(mbs, self.mailbox, self.ctx, self.skin, title_prefix="Move To Mailbox"),
            on_dest,
        )

    @work(thread=True, exit_on_error=False)
    def _run_move_batch(self, targets: list[Envelope], dest_by_acct: dict[str, str]) -> None:
        grouped: dict[tuple[str, str], list[Envelope]] = {}
        for e in targets:
            grouped.setdefault((e.account, e.mailbox), []).append(e)
        succeeded_keys: set[tuple[str, str, str]] = set()
        undo_records: list[tuple[str, str, str, list[Envelope]]] = []
        errs: list[str] = []

        for (acct, mb), envs in grouped.items():
            dest = dest_by_acct.get(acct, "")
            if not dest or dest.lower() == mb.lower():
                continue
            try:
                self.backend.move_messages(acct, mb, dest, [e.id for e in envs])
                succeeded_keys.update(e.key for e in envs)
                undo_records.append((acct, mb, dest, envs))
            except Exception as exc:
                errs.append(f"{acct}: {exc}")

        def done() -> None:
            # Remove ONLY rows whose backend move actually succeeded!
            if succeeded_keys:
                self.raw_envelopes = [e for e in self.raw_envelopes if e.key not in succeeded_keys]
                self.marked_keys -= succeeded_keys
                self.visual_anchor = None
                self._visual_anchor_key = None
                self.query_one("#tbl", VimTable).pending_count = 0
                for rec in undo_records:
                    self._record_undo(*rec)
            self.redraw()
            if errs:
                self.notify(f"Move error ({len(succeeded_keys)}/{len(targets)} ok): {errs[0]}", severity="error", timeout=5, markup=False)
            elif succeeded_keys:
                dest_names = ", ".join(sorted({r[2] for r in undo_records}))
                self.notify(f"Moved {len(succeeded_keys)} message(s) → {dest_names} (U to undo)", title="m9s", timeout=4, markup=False)

        self.app.call_from_thread(done)

    def action_triage_delete(self) -> None:
        if not self._guard_writable():
            return
        targets = self._target_envelopes()
        if not targets:
            return

        any_in_trash = any(self.backend.mailbox_has_role(e.account, e.mailbox, "trash") for e in targets)
        note = (
            "WARNING: Permanently deletes messages already in Trash!"
            if any_in_trash
            else "Moves messages to Trash (press U afterward to undo)."
        )

        def confirmed(ok: bool) -> None:
            if ok:
                self._run_delete_batch(targets)

        self.push_screen(
            ConfirmModal(
                f"Delete {len(targets)} message(s)?",
                self._format_target_summary(targets) + f"\n\n{note}",
                danger=True,
            ),
            confirmed,
        )

    @work(thread=True, exit_on_error=False)
    def _run_delete_batch(self, targets: list[Envelope]) -> None:
        grouped: dict[tuple[str, str], list[Envelope]] = {}
        for e in targets:
            grouped.setdefault((e.account, e.mailbox), []).append(e)
        succeeded_keys: set[tuple[str, str, str]] = set()
        undo_records: list[tuple[str, str, str, list[Envelope]]] = []
        errs: list[str] = []

        for (acct, mb), envs in grouped.items():
            in_trash = self.backend.mailbox_has_role(acct, mb, "trash")
            try:
                self.backend.delete_messages(acct, mb, [e.id for e in envs])
                succeeded_keys.update(e.key for e in envs)
                if not in_trash:
                    trash = self.backend.resolve_mailbox_for_role(acct, "trash")
                    undo_records.append((acct, mb, trash, envs))
            except Exception as exc:
                errs.append(f"{acct}: {exc}")

        def done() -> None:
            if succeeded_keys:
                self.raw_envelopes = [e for e in self.raw_envelopes if e.key not in succeeded_keys]
                self.marked_keys -= succeeded_keys
                self.visual_anchor = None
                self._visual_anchor_key = None
                self.query_one("#tbl", VimTable).pending_count = 0
                for rec in undo_records:
                    self._record_undo(*rec)
            self.redraw()
            if errs:
                self.notify(f"Delete error ({len(succeeded_keys)}/{len(targets)} ok): {errs[0]}", severity="error", timeout=5, markup=False)
            elif succeeded_keys:
                hint = " (U to undo)" if undo_records else " (permanent)"
                self.notify(f"Deleted {len(succeeded_keys)} message(s){hint}", title="m9s", timeout=4, markup=False)

        self.app.call_from_thread(done)

    def action_undo_last(self) -> None:
        if not self._guard_writable():
            return
        if not self._undo_stack:
            self.notify("Nothing to undo", timeout=2, markup=False)
            return
        acct, orig_mb, dest_mb, envs = self._undo_stack.pop()
        self._redraw_chrome()
        self._run_undo(acct, orig_mb, dest_mb, envs)

    @work(thread=True, exit_on_error=False)
    def _run_undo(self, acct: str, orig_mb: str, dest_mb: str, envs: list[Envelope]) -> None:
        """Locate moved messages in dest_mb by Message-ID (since IMAP assigns new UIDs on move) and move back."""
        found_ids: list[str] = []
        errs: list[str] = []
        for e in envs:
            mid = e.message_id.strip("<> ")
            if mid:
                try:
                    matches, s_errs = self.backend.search_envelopes([acct], dest_mb, f"mid:{mid}", page=1, page_size=5)
                    if matches:
                        found_ids.append(matches[0].id)
                        continue
                    if s_errs:
                        errs.extend(s_errs.values())
                except Exception as exc:
                    errs.append(str(exc))
            # Fallback for mock/non-mid backends
            found_ids.append(e.id)

        restored = 0
        if found_ids:
            try:
                self.backend.move_messages(acct, dest_mb, orig_mb, found_ids)
                restored = len(found_ids)
            except Exception as exc:
                errs.append(str(exc))

        def done() -> None:
            if restored:
                self.notify(f"Undid move: restored {restored} message(s) {dest_mb} → {orig_mb}", title="m9s", timeout=4, markup=False)
                self.action_refresh()
            else:
                self.notify(f"Undo failed: {errs[0] if errs else 'message not found in ' + dest_mb}", severity="error", timeout=4, markup=False)

        self.app.call_from_thread(done)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="m9s",
        description="m9s — k9s-inspired mail TUI built on himalaya v3 (read-only by default).",
    )
    p.add_argument("-a", "--account", default="all", help="Initial account context (default: all)")
    p.add_argument("-m", "--mailbox", default="Inbox", help="Initial mailbox (default: Inbox)")
    p.add_argument("--rw", action="store_true", help="Start with write triage unlocked (flag/archive/move/delete)")
    p.add_argument("--skin", "--theme", dest="skin", choices=sorted(SKINS.keys()), help="Color skin")
    p.add_argument("-t", "--threads", action="store_true", default=None, help="Start in threaded conversation view")
    p.add_argument("--flat", action="store_true", help="Start in flat envelope list view")
    p.add_argument("-p", "--preview", choices=["off", "bottom", "right"], help="Initial split preview layout")
    p.add_argument("-s", "--page-size", type=int, help="Envelopes fetched per page (default: 60)")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    threaded: bool | None = None
    if args.threads:
        threaded = True
    elif args.flat:
        threaded = False

    app = M9sApp(
        initial_ctx=args.account,
        initial_mailbox=args.mailbox,
        read_only=not args.rw,
        skin_override=args.skin,
        threaded_override=threaded,
        preview_override=args.preview,
        page_size_override=args.page_size,
    )
    app.run()
