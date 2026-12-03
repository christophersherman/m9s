"""Signature k9s TUI widgets: 3-column HUD, : / S command bar, VimTable, PreviewPane, CrumbBar."""
from __future__ import annotations

from rich.console import Group, RenderableType
from rich.rule import Rule
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import DataTable, Input, Static

from .cache import load_command_history, save_command_history
from .models import AccountInfo, Envelope, MessageDetail, account_label, format_age, format_date_full, format_size
from .query import suggest_commands
from .rendering import RenderedDocument, render_message_document, safe_markup
from .themes import SKINS, Skin

ASCII_LOGO = [
    r"           ___       ",
    r" _ __ ___ / _ \ ___  ",
    r"| '_ ` _ \ (_) / __| ",
    r"| | | | | \__, \__ \ ",
    r"|_| |_| |_| /_/|___/ ",
]


class K9sHeader(Horizontal):
    """Authentic 3-column k9s header: telemetry left, shortcut columns center, ASCII logo right."""

    def compose(self) -> ComposeResult:
        yield Static(id="hdr-info")
        yield Static(id="hdr-keys")
        yield Static(id="hdr-logo")

    def update_hud(
        self,
        *,
        skin: Skin,
        ctx_label: str,
        mailbox: str,
        read_only: bool,
        threaded: bool,
        preview_mode: str,
        shown: int,
        loaded: int,
        total: int | None,
        unread: int,
        marked: int,
        visual_count: int = 0,
        new_count: int = 0,
        sort_label: str,
        status: str,
        server_search: str,
        accounts: list[AccountInfo],
        width: int = 120,
    ) -> None:
        mode_badge = (
            f"[b {skin.success}]RO[/]"
            if read_only
            else f"[b {skin.crumb_fg} on {skin.warning}] RW [/]"
        )
        view_badge = f"[{skin.accent2}]threads[/]" if threaded else "[dim]flat[/]"
        pv_badge = f" [{skin.accent}]pv:{preview_mode}[/]" if preview_mode != "off" else ""
        total_str = f"{shown}/{loaded}" + (f" (srv:{total})" if total is not None and total > loaded else "")
        mark_str = ""
        if visual_count:
            mark_str = f"  [b {skin.crumb_fg} on {skin.search}] VISUAL:{visual_count} [/]"
        elif marked:
            mark_str = f"  [dim]Marked:[/] [b {skin.flagged}]{marked}[/]"
        new_str = f"  [b {skin.success}]+{new_count} new[/]" if new_count else ""
        search_str = f"  [b {skin.search}]IMAP:{safe_markup(server_search[:22])}[/]" if server_search else ""

        info_lines = [
            f"[dim]Context:[/] [b]{safe_markup(ctx_label)}[/]  {mode_badge}",
            f"[dim]Mailbox:[/] [b {skin.accent2}]{safe_markup(mailbox)}[/]  {view_badge}{pv_badge}{search_str}",
            f"[dim]Shown:[/]   [b]{total_str}[/]  [dim]Unread:[/] [b {skin.unread}]{unread}[/]{new_str}{mark_str}",
            f"[dim]Sort:[/]    [{skin.accent}]{sort_label}[/]  [dim]Sync:[/] [dim]{safe_markup(status[:46])}[/]",
        ]
        self.query_one("#hdr-info", Static).update("\n".join(info_lines))

        # Pixel-aligned k9s shortcut columns (padded by visible character width)
        k = skin.accent
        k2 = skin.accent2

        def cell(color: str, key: str, label: str, width_col: int) -> str:
            vis = f"<{key}> {label}"
            pad = " " * max(1, width_col - len(vis))
            return f"[{color}]<{key}>[/] {label}{pad}"

        acct_slots = "  ".join(f"[{k}]<{i}>[/] {safe_markup(a.name)}" for i, a in enumerate(accounts[:5], 1))
        col_specs = [
            [(k, ":", "cmd"), (k2, "/", "filter"), (skin.search, "S", "imap search"), (k, "p", "preview")],
            [(k, "m", "mailboxes"), (k, "t", "threads"), (k, "d", "describe"), (k, "y", "raw")],
            [(k, "u", "unread"), (k, "=", "pivot"), (k, "-", "last view"), (k, "~", "pulse")],
            [
                (k, "V", "visual") if read_only else (k, "V/M", "vis/read"),
                (k, "c", "copy") if read_only else (k, "*/v/X", "act/U"),
                (k, "n", "more"),
                (k, "?", "help"),
            ],
        ]
        widths = (15, 13, 17, 12)
        rendered_keys = [f"[{k}]<0>[/] all  {acct_slots}"]
        cols = 4 if width >= 115 else (3 if width >= 90 else 2)
        for row in col_specs:
            rendered_keys.append(
                "".join(cell(c, ky, lb, widths[i]) for i, (c, ky, lb) in enumerate(row[:cols])).rstrip()
            )
        self.query_one("#hdr-keys", Static).update("\n".join(rendered_keys))

        logo_widget = self.query_one("#hdr-logo", Static)
        if width >= 112:
            logo_widget.display = True
            logo_txt = Text()
            for idx, ln in enumerate(ASCII_LOGO):
                if idx > 0:
                    logo_txt.append("\n")
                logo_txt.append(ln[:10], style=f"bold {skin.accent}")
                logo_txt.append(ln[10:], style=f"bold {skin.accent2}")
            logo_widget.update(logo_txt)
        else:
            logo_widget.display = False


class CommandBar(Vertical):
    """Top-docked k9s prompt bar for :command, /filter, and S server search with autocomplete & persisted history."""

    class CommandSubmitted(Message):
        def __init__(self, mode: str, value: str) -> None:
            super().__init__()
            self.mode = mode
            self.value = value

    class FilterChanged(Message):
        def __init__(self, value: str) -> None:
            super().__init__()
            self.value = value

    class Cancelled(Message):
        def __init__(self, mode: str) -> None:
            super().__init__()
            self.mode = mode

    BINDINGS = [
        Binding("escape", "cancel", "cancel", show=False),
        Binding("tab", "complete", "complete", show=False),
        Binding("up", "hist_prev", "prev history", show=False),
        Binding("down", "hist_next", "next history", show=False),
    ]

    def __init__(self, persist_history: bool = True, **kwargs):
        super().__init__(**kwargs)
        self.persist_history = persist_history
        self.mode: str = ""  # ":" | "/" | "S"
        self._history: dict[str, list[str]] = (
            load_command_history() if persist_history else {":": [], "/": [], "S": []}
        )
        self._hist_idx: int = -1
        self._suggestions: list[tuple[str, str]] = []
        self._account_names: list[str] = []
        self._mailbox_names: list[str] = []
        self._saved_views: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        with Horizontal(id="cmd-row"):
            yield Static("", id="cmd-prefix")
            inp = Input(id="cmd-input")
            inp.can_focus = False
            yield inp
        yield Static("", id="cmd-hints")

    def set_completion_context(
        self,
        accounts: list[str],
        mailboxes: list[str],
        saved_views: dict[str, str] | None = None,
    ) -> None:
        self._account_names = list(accounts)
        self._mailbox_names = list(mailboxes)
        if saved_views is not None:
            self._saved_views = dict(saved_views)

    def open_mode(self, mode: str, initial: str = "") -> None:
        self.mode = mode
        self._hist_idx = -1
        self.remove_class("mode-cmd", "mode-filter", "mode-search")
        inp = self.query_one("#cmd-input", Input)
        prefix = self.query_one("#cmd-prefix", Static)

        if mode == ":":
            self.add_class("mode-cmd")
            prefix.update(" : ")
            inp.placeholder = "command: inbox, sent, pulse, search <q>, threads, skin dracula, rw, ro, undo, q  (Tab)"
        elif mode == "/":
            self.add_class("mode-filter")
            prefix.update(" / ")
            inp.placeholder = "filter: text, -neg, from:, to:, acct:, is:unread, has:att, size:>50k, age:<24h, ~regex"
        else:
            self.add_class("mode-search")
            prefix.update(" S ")
            inp.placeholder = "IMAP search: from:alice date:7d body:invoice is:unread has:attachment \"exact phrase\""

        self.add_class("open")
        inp.can_focus = True
        inp.value = initial
        inp.cursor_position = len(initial)
        inp.focus()
        self._update_hints(initial)

    def close(self) -> None:
        self.remove_class("open", "mode-cmd", "mode-filter", "mode-search")
        self.query_one("#cmd-input", Input).can_focus = False
        self.mode = ""
        self._suggestions = []

    def _update_hints(self, val: str) -> None:
        hints = self.query_one("#cmd-hints", Static)
        if self.mode == ":":
            self._suggestions = suggest_commands(
                val,
                self._account_names,
                self._mailbox_names,
                list(SKINS.keys()),
                saved_views=self._saved_views,
                limit=6,
            )
            if self._suggestions:
                parts = [f"[b]:{safe_markup(name)}[/] [dim]{safe_markup(desc)}[/]" for name, desc in self._suggestions]
                hints.update("  ·  ".join(parts[:4]))
                hints.display = True
            else:
                hints.update("[dim]no matching command[/]")
                hints.display = True
        elif self.mode == "/":
            hints.update(
                "[dim]tokens:[/] from:  to:  acct:  subj:  is:unread  is:star  has:att  size:>50k  age:<24h  -neg  ~regex"
            )
            hints.display = True
        elif self.mode == "S":
            hints.update(
                "[dim]pimdir IMAP search:[/] from:  to:  subject:  body:  is:unread  is:flagged  has:attachment  date:7d  or  not"
            )
            hints.display = True
        else:
            hints.display = False

    @on(Input.Changed, "#cmd-input")
    def _on_changed(self, ev: Input.Changed) -> None:
        if not self.has_class("open"):
            return
        self._update_hints(ev.value)
        if self.mode == "/":
            self.post_message(self.FilterChanged(ev.value))

    @on(Input.Submitted, "#cmd-input")
    def _on_submitted(self, ev: Input.Submitted) -> None:
        if not self.has_class("open"):
            return
        val = ev.value.strip()
        mode = self.mode
        if val:
            hist = self._history.setdefault(mode, [])
            if not hist or hist[-1] != val:
                hist.append(val)
                if len(hist) > 50:
                    del hist[0]
                if self.persist_history:
                    save_command_history(self._history)
        self.close()
        self.post_message(self.CommandSubmitted(mode, val))

    def action_cancel(self) -> None:
        mode = self.mode
        self.close()
        self.post_message(self.Cancelled(mode))

    def action_complete(self) -> None:
        if self.mode == ":" and self._suggestions:
            inp = self.query_one("#cmd-input", Input)
            chosen = self._suggestions[0][0]
            if chosen in ("search", "skin", "mb", "sort", "preview"):
                chosen += " "
            inp.value = chosen
            inp.cursor_position = len(chosen)
            self._update_hints(chosen)

    def action_hist_prev(self) -> None:
        hist = self._history.get(self.mode, [])
        if not hist:
            return
        if self._hist_idx < 0:
            self._hist_idx = len(hist) - 1
        else:
            self._hist_idx = max(0, self._hist_idx - 1)
        inp = self.query_one("#cmd-input", Input)
        inp.value = hist[self._hist_idx]
        inp.cursor_position = len(inp.value)

    def action_hist_next(self) -> None:
        hist = self._history.get(self.mode, [])
        if not hist or self._hist_idx < 0:
            return
        if self._hist_idx >= len(hist) - 1:
            self._hist_idx = -1
            val = ""
        else:
            self._hist_idx += 1
            val = hist[self._hist_idx]
        inp = self.query_one("#cmd-input", Input)
        inp.value = val
        inp.cursor_position = len(val)


class VimTable(DataTable):
    """DataTable with k9s/vim navigation, count motions, and multi-select row marking."""

    class MarkToggled(Message):
        def __init__(self, table: "VimTable", row_index: int) -> None:
            super().__init__()
            self.table = table
            self.row_index = row_index

        @property
        def control(self) -> "VimTable":
            return self.table

    class MarksCleared(Message):
        def __init__(self, table: "VimTable") -> None:
            super().__init__()
            self.table = table

        @property
        def control(self) -> "VimTable":
            return self.table

    class MotionRequested(Message):
        def __init__(self, table: "VimTable", direction: str) -> None:
            super().__init__()
            self.table = table
            self.direction = direction

        @property
        def control(self) -> "VimTable":
            return self.table

    BINDINGS = [
        Binding("j", "move_dir('down')", "down", show=False),
        Binding("k", "move_dir('up')", "up", show=False),
        Binding("g", "scroll_top", "top", show=False),
        Binding("G", "scroll_bottom", "bottom", show=False),
        Binding("ctrl+f", "page_down", "page down", show=False),
        Binding("ctrl+b", "page_up", "page up", show=False),
        Binding("ctrl+d", "half('down')", "half down", show=False),
        Binding("ctrl+u", "half('up')", "half up", show=False),
        Binding("l", "select_cursor", "open", show=False),
        Binding("space", "toggle_mark", "mark row", show=False),
        Binding("ctrl+backslash", "clear_marks", "clear marks", show=False),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending_count: int = 0

    def action_move_dir(self, direction: str) -> None:
        if self.row_count == 0:
            self.pending_count = 0
            return
        steps = self.pending_count if self.pending_count > 0 else 1
        self.pending_count = 0
        delta = steps if direction == "down" else -steps
        target = max(0, min(self.row_count - 1, self.cursor_row + delta))
        self.move_cursor(row=target)
        self.post_message(self.MotionRequested(self, direction))

    def action_half(self, direction: str) -> None:
        if self.row_count == 0:
            return
        self.pending_count = 0
        step = max(1, self.size.height // 2)
        target = self.cursor_row + (step if direction == "down" else -step)
        self.move_cursor(row=max(0, min(self.row_count - 1, target)))

    def action_toggle_mark(self) -> None:
        if self.row_count == 0:
            return
        idx = self.cursor_row
        self.post_message(self.MarkToggled(self, idx))
        if idx + 1 < self.row_count:
            self.move_cursor(row=idx + 1)

    def action_clear_marks(self) -> None:
        self.post_message(self.MarksCleared(self))


class PreviewPane(Vertical):
    """Live split preview pane with preserved scroll position and Ctrl-j/k scrolling."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._shown_key: tuple[str, str, str] | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="pv-meta")
        with VerticalScroll(id="pv-scroll"):
            yield Static("[dim]Select a message to preview[/]", id="pv-body")

    def scroll_lines(self, delta: int) -> None:
        self.query_one("#pv-scroll", VerticalScroll).scroll_relative(y=delta, animate=False)

    def show_loading(self, env: Envelope, skin: Skin, acct_color: str) -> None:
        self._shown_key = None
        self.border_title = f" Preview #{safe_markup(env.id)} · loading… "
        self._render_meta(env, None, skin, acct_color)
        self.query_one("#pv-body", Static).update("[dim]Fetching message body…[/]")

    def show_error(self, env: Envelope, err: str, skin: Skin, acct_color: str) -> None:
        self._shown_key = None
        self.border_title = f" Preview #{safe_markup(env.id)} · error "
        self._render_meta(env, None, skin, acct_color)
        self.query_one("#pv-body", Static).update(f"[{skin.error}]{safe_markup(err)}[/]")

    def show_message(
        self,
        msg: MessageDetail,
        skin: Skin,
        acct_color: str,
        collapse_quotes: bool = False,
        doc: RenderedDocument | None = None,
    ) -> None:
        env = msg.envelope
        same_msg = (self._shown_key == env.key)
        self._shown_key = env.key

        if doc is None:
            doc = render_message_document(
                msg,
                prefer="auto",
                collapse_quotes=collapse_quotes,
                accent=skin.accent,
                accent2=skin.accent2,
                quote_color=skin.quote,
                link_color=skin.link,
                fg=skin.fg,
                crumb_fg=skin.crumb_fg,
                surface=skin.panel,
                warning_color=skin.error,
            )
        atts = msg.attachments
        att_hint = f" · {len(atts)} att" if atts else ""
        self.border_title = f" Preview #{safe_markup(env.id)} ({doc.mode}){att_hint} · <C-j/k> scroll  <enter> full "
        self._render_meta(env, msg, skin, acct_color)
        parts: list[RenderableType] = [doc.renderable]
        if atts:
            parts.append(Text(""))
            parts.append(Rule(title="Attachments — press a to download", style=skin.accent))
            for p in atts:
                parts.append(Text(f"  ⊕ {p.filename or '(unnamed)'}  ({p.mime}, {format_size(p.size)})", style="dim"))
        self.query_one("#pv-body", Static).update(Group(*parts))
        if not same_msg:
            self.query_one("#pv-scroll", VerticalScroll).scroll_home(animate=False)

    def _render_meta(self, env: Envelope, msg: MessageDetail | None, skin: Skin, acct_color: str) -> None:
        from_str = safe_markup(env.primary_from.full or "(unknown)")
        to_str = safe_markup(", ".join(a.email for a in env.to_addrs[:3]) or "-")
        subj = safe_markup(env.subject or "(no subject)")
        cc = ""
        if msg and msg.cc_addrs:
            cc = f"  [dim]Cc:[/] {safe_markup(', '.join(a.email for a in msg.cc_addrs[:2]))}"
        self.query_one("#pv-meta", Static).update(
            f"[b]{subj}[/]\n"
            f"[dim]From:[/] {from_str}  [dim]To:[/] {to_str}{cc}  "
            f"[dim]Date:[/] {format_date_full(env.date)} ({format_age(env.date)})  "
            f"[{acct_color}]{safe_markup(account_label(env.account))}[/]"
        )


class CrumbBar(Horizontal):
    """Authentic bottom k9s breadcrumb bar with chevron pills and live telemetry."""

    def compose(self) -> ComposeResult:
        yield Static(id="crumbs-left")
        yield Static(id="crumbs-right")

    def update_crumbs(
        self,
        crumbs: list[str],
        right_text: str,
        skin: Skin,
    ) -> None:
        pills: list[str] = []
        for idx, c in enumerate(crumbs):
            bg = skin.accent if idx == len(crumbs) - 1 else skin.accent2
            fg = skin.crumb_fg
            pills.append(f"[b {fg} on {bg}] <{safe_markup(c)}> [/]")
        self.query_one("#crumbs-left", Static).update(" [dim]›[/] ".join(pills))
        self.query_one("#crumbs-right", Static).update(right_text)
