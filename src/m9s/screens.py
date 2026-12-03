"""Dedicated k9s views and modals: Reader (with full triage + link # copy), Thread, Describe, Raw, Pulse, Accounts, Mailboxes."""
from __future__ import annotations

import re
import shlex
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from rich.console import Group, RenderableType
from rich.rule import Rule
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import DataTable, Input, Static

from .backend import HimalayaBackend, ReadOnlyError
from .models import (
    AccountInfo,
    Envelope,
    LinkItem,
    MailboxInfo,
    MessageDetail,
    MessagePart,
    ThreadGroup,
    account_color,
    account_label,
    format_age,
    format_date_full,
    format_date_short,
    format_size,
    parse_iso_date,
)
from .rendering import (
    RenderedDocument,
    analyze_auth,
    extract_message_links,
    get_body_text,
    render_describe,
    render_message_document,
    render_raw_source,
    safe_markup,
)
from .themes import Skin
from .widgets import CrumbBar, PreviewPane, VimTable


def _safe_fs_token(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s or "mailbox").strip("_") or "mailbox"


def _scroll_helper(container: VerticalScroll, how: str) -> None:
    half = max(1, container.size.height // 2)
    actions = {
        "down": lambda: container.scroll_relative(y=2, animate=False),
        "up": lambda: container.scroll_relative(y=-2, animate=False),
        "home": lambda: container.scroll_home(animate=False),
        "end": lambda: container.scroll_end(animate=False),
        "half_down": lambda: container.scroll_relative(y=half, animate=False),
        "half_up": lambda: container.scroll_relative(y=-half, animate=False),
        "page_down": lambda: container.scroll_page_down(animate=False),
        "page_up": lambda: container.scroll_page_up(animate=False),
    }
    fn = actions.get(how)
    if fn:
        fn()


def _scroll_to_line(container: VerticalScroll, line_idx: int) -> None:
    target = max(0, line_idx - 2)
    container.scroll_to(y=target, animate=False)


# ---------------------------------------------------------------------------
# Modals: Confirm, Copy, Links, Attachments, Help
# ---------------------------------------------------------------------------

class ConfirmModal(ModalScreen[bool]):
    """Confirmation dialog. When danger=True, ONLY `y` confirms (never Enter)."""

    BINDINGS = [
        Binding("escape,n", "cancel", "cancel", show=False),
        Binding("y", "confirm", "confirm", show=False),
        Binding("enter", "confirm_if_safe", "confirm", show=False),
    ]

    def __init__(self, title: str, message: str, danger: bool = False):
        super().__init__()
        self._title = title
        self._message = message
        self._danger = danger

    def compose(self) -> ComposeResult:
        cls = "modal-box modal-danger" if self._danger else "modal-box"
        foot = (
            "[b #ff5f5f]<y>[/] confirm delete   [dim]<n/esc> cancel (Enter disabled for safety)[/]"
            if self._danger
            else "[b #87d787]<y/enter>[/] confirm   [dim]<n/esc> cancel[/]"
        )
        with Vertical(classes=cls, id="confirm-box"):
            yield Static(f"[b]{safe_markup(self._title)}[/]", id="modal-title")
            yield Static(safe_markup(self._message), id="confirm-msg")
            yield Static(foot, id="modal-foot")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_confirm_if_safe(self) -> None:
        if not self._danger:
            self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class CopyModal(ModalScreen[str | None]):
    """Quick 1-key clipboard yank modal (uses Textual OSC 52 copy_to_clipboard)."""

    BINDINGS = [
        Binding("escape,q", "dismiss_none", "close", show=False),
        Binding("f", "yank('from')", show=False),
        Binding("s", "yank('subject')", show=False),
        Binding("b", "yank('body')", show=False),
        Binding("i", "yank('message_id')", show=False),
        Binding("h", "yank('himalaya')", show=False),
    ]

    def __init__(self, env: Envelope, msg: MessageDetail | None, skin: Skin):
        super().__init__()
        self.env = env
        self.msg = msg
        self.skin = skin

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        cli_preview = shlex.join(
            ["himalaya", "message", "read", "-a", self.env.account, "-m", self.env.mailbox, "--", self.env.id]
        )
        with Vertical(classes="modal-box", id="copy-box"):
            yield Static(f"[b {k}]Copy / Yank (OSC 52 Clipboard)[/]", id="modal-title")
            yield Static(
                f"[{k}]<f>[/]  From address    [dim]{safe_markup(self.env.primary_from.email or '(none)')}[/]\n"
                f"[{k}]<s>[/]  Subject         [dim]{safe_markup((self.env.subject or '')[:46])}[/]\n"
                f"[{k}]<b>[/]  Body text       [dim]{'ready' if self.msg else 'envelope only'}[/]\n"
                f"[{k}]<i>[/]  Message-ID      [dim]{safe_markup((self.env.message_id or '')[:46])}[/]\n"
                f"[{k}]<h>[/]  Himalaya CLI    [dim]{safe_markup(cli_preview[:56])}[/]\n\n"
                "[dim]<esc> cancel[/]"
            )

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    def action_yank(self, what: str) -> None:
        env = self.env
        if what == "from":
            text = env.primary_from.email or env.primary_from.full
            label = "From email"
        elif what == "subject":
            text = env.subject
            label = "Subject"
        elif what == "body":
            text = get_body_text(self.msg)[0] if self.msg else env.subject
            label = "Message body"
        elif what == "message_id":
            text = env.message_id
            label = "Message-ID"
        else:
            text = shlex.join(["himalaya", "message", "read", "-a", env.account, "-m", env.mailbox, "--", env.id])
            label = "Himalaya CLI command"

        if text:
            self.app.copy_to_clipboard(text)
            self.app.notify(f"Copied {label} to clipboard", title="m9s", timeout=3, markup=False)
        else:
            self.app.notify(f"No {label} available", severity="warning", timeout=3, markup=False)
        self.dismiss(what)


class LinksModal(ModalScreen[None]):
    """Interactive extracted URL picker with spoof badges, filter, and OSC 52 copy."""

    BINDINGS = [
        Binding("escape,q", "close_or_clear", "close", show=False),
        Binding("slash", "start_filter", "filter", show=False),
    ]

    def __init__(self, links: list[LinkItem], skin: Skin):
        super().__init__()
        self.all_links = links
        self.shown_links = list(links)
        self.skin = skin
        self._filt = ""

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-wide", id="links-box"):
            yield Static(
                f"[b {self.skin.accent}]Extracted Links ({len(self.all_links)})[/]  "
                f"[dim]<enter> copy URL  </> filter  <esc> close[/]",
                id="modal-title",
            )
            yield Input(placeholder="filter links by label or URL…", id="links-filter")
            yield VimTable(cursor_type="row", id="links-tbl")

    def on_mount(self) -> None:
        inp = self.query_one("#links-filter", Input)
        inp.display = False
        inp.can_focus = False
        tbl = self.query_one("#links-tbl", VimTable)
        tbl.add_column("#", width=3)
        tbl.add_column("TAG", width=8)
        tbl.add_column("LABEL", width=30)
        tbl.add_column("URL")
        self._populate()
        tbl.focus()

    def _populate(self) -> None:
        tbl = self.query_one("#links-tbl", VimTable)
        tbl.clear()
        f = self._filt.lower()
        self.shown_links = [
            item for item in self.all_links
            if not f or f in item.label.lower() or f in item.url.lower()
        ]
        for idx, item in enumerate(self.shown_links, 1):
            if item.spoof_host:
                tag = Text("⚠ SPOOF", style=f"bold {self.skin.error}")
            elif item.is_unsubscribe:
                tag = Text("unsub", style=self.skin.warning)
            else:
                tag = Text("link", style="dim")
            tbl.add_row(
                Text(str(idx), style="dim"),
                tag,
                Text((item.label or "-")[:30], style="bold"),
                Text(item.url, style=self.skin.error if item.spoof_host else self.skin.link),
                key=str(idx - 1),
            )

    def action_start_filter(self) -> None:
        inp = self.query_one("#links-filter", Input)
        inp.display = True
        inp.can_focus = True
        inp.focus()

    def action_close_or_clear(self) -> None:
        inp = self.query_one("#links-filter", Input)
        if inp.display:
            inp.display = False
            inp.can_focus = False
            inp.value = ""
            self._filt = ""
            self._populate()
            self.query_one("#links-tbl", VimTable).focus()
        else:
            self.dismiss(None)

    @on(Input.Changed, "#links-filter")
    def _on_filt(self, ev: Input.Changed) -> None:
        self._filt = ev.value.strip()
        self._populate()

    @on(Input.Submitted, "#links-filter")
    def _on_filt_done(self, ev: Input.Submitted) -> None:
        self.query_one("#links-tbl", VimTable).focus()

    @on(DataTable.RowSelected, "#links-tbl")
    def _pick(self, ev: DataTable.RowSelected) -> None:
        idx = int(ev.row_key.value)
        if 0 <= idx < len(self.shown_links):
            url = self.shown_links[idx].url
            self.app.copy_to_clipboard(url)
            self.app.notify(f"Copied URL: {url[:72]}", title="m9s", timeout=4, markup=False)
            self.dismiss(None)


class AttachmentsModal(ModalScreen[None]):
    """Inspect and download message attachments to local disk (read-only on IMAP)."""

    BINDINGS = [
        Binding("escape,q", "dismiss_none", "close", show=False),
        Binding("A", "download_all", "download all", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        msg: MessageDetail,
        download_dir: Path,
        skin: Skin,
    ):
        super().__init__()
        self.backend = backend
        self.msg = msg
        self.download_dir = download_dir
        self.skin = skin
        self.parts: list[MessagePart] = [p for p in msg.parts if p.role in ("attachment", "inline")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-wide", id="att-box"):
            yield Static(
                f"[b {self.skin.accent}]Attachments & Inline Parts ({len(self.parts)})[/]  "
                f"[dim]<enter> download selected  <A> download all  <esc> close[/]",
                id="modal-title",
            )
            yield Static(f"[dim]Destination:[/] {safe_markup(str(self.download_dir))}", id="att-dest")
            yield VimTable(cursor_type="row", id="att-tbl")
            yield Static("", id="att-status")

    def on_mount(self) -> None:
        tbl = self.query_one("#att-tbl", VimTable)
        tbl.add_column("ID", width=5)
        tbl.add_column("ROLE", width=11)
        tbl.add_column("SIZE", width=8)
        tbl.add_column("MIME", width=28)
        tbl.add_column("FILENAME")
        for idx, p in enumerate(self.parts):
            rstyle = self.skin.accent if p.role == "attachment" else self.skin.accent2
            tbl.add_row(
                Text(p.id, style="dim"),
                Text(p.role, style=f"bold {rstyle}"),
                Text(format_size(p.size), style="dim"),
                Text(p.mime[:28]),
                Text(p.filename or "(unnamed)", style="bold"),
                key=str(idx),
            )
        tbl.focus()

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    def _safe_set_status(self, markup_text: str) -> None:
        if not self.is_attached:
            return
        self.query_one("#att-status", Static).update(markup_text)

    @on(DataTable.RowSelected, "#att-tbl")
    def _download_one(self, ev: DataTable.RowSelected) -> None:
        idx = int(ev.row_key.value)
        if 0 <= idx < len(self.parts):
            p = self.parts[idx]
            self._run_download([p.id], p.filename or f"part-{p.id}")

    def action_download_all(self) -> None:
        if not self.parts:
            return
        self._run_download(None, f"{len(self.parts)} part(s)")

    @work(thread=True, exit_on_error=False)
    def _run_download(self, part_ids: list[str] | None, label: str) -> None:
        env = self.msg.envelope
        sub_dir = self.download_dir / f"{_safe_fs_token(env.account)}-{_safe_fs_token(env.mailbox)}-{_safe_fs_token(env.id)}"
        self.app.call_from_thread(
            self._safe_set_status,
            f"[{self.skin.accent2}]Downloading {safe_markup(label)}…[/]",
        )
        try:
            self.backend.download_attachments(
                env.account,
                env.mailbox,
                env.id,
                sub_dir,
                part_ids=part_ids,
                include_inline=(part_ids is None),
            )
            self.app.call_from_thread(
                self._safe_set_status,
                f"[b {self.skin.success}]Saved {safe_markup(label)} → {safe_markup(str(sub_dir))}[/]",
            )
            self.app.call_from_thread(
                self.app.notify, f"Saved {label} to {sub_dir}", title="m9s", timeout=5, markup=False
            )
        except Exception as exc:
            self.app.call_from_thread(
                self._safe_set_status,
                f"[b {self.skin.error}]Download error: {safe_markup(str(exc))}[/]",
            )


class HelpScreen(ModalScreen[None]):
    """Full categorized k9s-style keybinding & command cheat sheet."""

    BINDINGS = [
        Binding("escape,q,question_mark", "dismiss_none", "close", show=False),
        Binding("j", "scroll('down')", show=False),
        Binding("k", "scroll('up')", show=False),
        Binding("ctrl+d,space", "scroll('half_down')", show=False),
        Binding("ctrl+u", "scroll('half_up')", show=False),
        Binding("g", "scroll('home')", show=False),
        Binding("G", "scroll('end')", show=False),
    ]

    def __init__(self, skin: Skin):
        super().__init__()
        self.skin = skin

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        k2 = self.skin.accent2
        body = f"""[b {k}]NAVIGATION & SELECTION[/]
  [{k}]j / k[/]           Move cursor down / up
  [{k}]g / G[/]           Jump to top / bottom
  [{k}]Ctrl-d / Ctrl-u[/] Half page down / up  ·  [{k}]Ctrl-f / Ctrl-b[/] full page
  [{k}]l / Enter[/]       Open message or drill into thread
  [{k}]h / Esc[/]         Pop view / exit Visual / clear filter
  [{k}]V[/]               Visual Line mode (select range with j/k, 4j, g/G, Ctrl-d/u; o flips ends)
  [{k}]Space[/]           Mark single row (or pin Visual range)  ·  [{k}]Ctrl-a[/] mark all  ·  [{k}]Ctrl-\\[/] clear
  [{k}]:q / Ctrl-c[/]     Quit m9s (root q disabled so double-q from Reader never exits)

[b {k}]CONTEXTS, VIEWS, PIVOTS & PREVIEW[/]
  [{k}]0 / 1 / 2 / 3[/]   Switch account context (0 = all, 1..9 = configured accounts)
  [{k}]- [/]              Toggle previous context & mailbox
  [{k}]=f / =d / =s / =t[/] Pivot filter to cursor's sender / domain / subject / thread
  [{k}]m[/]               Mailboxes resource view (dynamic per-account IMAP discovery)
  [{k}]p / P[/]           Toggle split preview pane / cycle bottom ↔ right
  [{k}]Ctrl-j / Ctrl-k[/] Scroll split preview pane while staying focused on the table  ·  [{k}]Tab[/] swap focus
  [{k}]t[/]               Toggle conversation threading (flat ↔ threaded)
  [{k}]~[/]               Open Mail Telemetry Pulse dashboard (:pulse)
  [{k}]s / D / F / Z / A[/] Cycle sort or sort by Date / From / Size / Account
  [{k}]n / r[/]           Load next page from IMAP / refresh current mailbox

[b {k}]FILTERING, SEARCH & :COMMANDS[/]
  [{k2}]/[/]               Live local filter (from:, to:, acct:, subj:, is:unread, is:star,
                   has:att, size:>50k, age:<24h, -negation, ~regex)
  [{self.skin.search}]S[/]               Server-side IMAP search (full pimdir SEARCH across all mail)
  [{k}]:[/]               k9s command bar with Tab autocomplete, saved views (~/.config/m9s/views.toml)
  [{k}]u[/]               Quick toggle Unread-only filter
  [{k}]Ctrl-p[/]          Command Palette

[b {k}]INSPECTION & READER[/]
  [{k}]d[/]               Describe message (Envelope, SPF/DKIM/DMARC + authserv-id, MIME parts, hops)
  [{k}]y[/]               Raw RFC 5322 source viewer (base64 collapsed, / search, e export .eml)
  [{k}]a / o / c[/]       Attachments modal / Links modal (with spoof badges) / Copy menu
  [{k}]f[/]               In Reader: copy numbered link \\[n] directly (e.g. f -> 2 -> Enter)
  [{k}]T / W / Q / H[/]   In Reader: cycle rich↔clean↔raw / wide width / collapse quotes / headers
  [{k}]\\[/]  or  J/K[/]  In Reader: previous / next message without leaving Reader
  [{k}]/  n / N[/]        In Reader & Raw: search inside message & jump to matches

[b {k}]TRIAGE ACTIONS (READ-ONLY BY DEFAULT — UNLOCK WITH :rw)[/]
  [{k}]:rw / :ro[/]       Unlock write triage (warning border + idle auto-relock) / lock read-only
  [{k}]M / *[/]           Toggle Read/Unread or Star on selection or open Reader message (keeps selection!)
  [{k}]e / v[/]           Archive (by role) or Move to mailbox (works in List AND inside Reader!)
  [{k}]X / Del[/]         Delete (moves to Trash; requires explicit y confirm; works inside Reader!)
  [{k}]U[/]               Undo last move or delete (10-step stack)

[b {k}]POPULAR :COMMANDS[/]
  :inbox (:in)  :sent (:st)  :drafts (:dr)  :archive (:ar)  :junk  :trash  :spam  :mb  :ac
  :pulse (:pu)  :search <query>  :threads  :flat  :preview [off|bottom|right]  :undo
  :skin <k9s|dracula|catppuccin|nord|tokyo-night|gruvbox>  :rw  :ro  :more  :q
"""
        with Vertical(classes="modal-box modal-help", id="help-box"):
            yield Static(f"[b {k}]m9s Help[/]  [dim]<j/k> scroll  <esc/q/?> close[/]", id="modal-title")
            with VerticalScroll(id="help-scroll"):
                yield Static(body)

    def on_mount(self) -> None:
        self.query_one("#help-scroll", VerticalScroll).focus()

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    def action_scroll(self, how: str) -> None:
        _scroll_helper(self.query_one("#help-scroll", VerticalScroll), how)


# ---------------------------------------------------------------------------
# Describe Screen (`d`) and Raw RFC 5322 Screen (`y`)
# ---------------------------------------------------------------------------

class DescribeScreen(Screen):
    """k9s `describe` view: structured metadata, hardened auth checks, MIME tree, hops."""

    BINDINGS = [
        Binding("escape,q,h,backspace", "app.pop_screen", "back", show=False),
        Binding("y", "open_raw", "raw", show=False),
        Binding("a", "open_attachments", "attachments", show=False),
        Binding("o", "open_links", "links", show=False),
        Binding("c", "open_copy", "copy", show=False),
        Binding("j", "scroll('down')", show=False),
        Binding("k", "scroll('up')", show=False),
        Binding("g", "scroll('home')", show=False),
        Binding("G", "scroll('end')", show=False),
        Binding("ctrl+d,space", "scroll('half_down')", show=False),
        Binding("ctrl+u", "scroll('half_up')", show=False),
        Binding("ctrl+f", "scroll('page_down')", show=False),
        Binding("ctrl+b", "scroll('page_up')", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        env: Envelope,
        skin: Skin,
        download_dir: Path,
        msg: MessageDetail | None = None,
        trusted_authserv_ids: list[str] | None = None,
    ):
        super().__init__()
        self.backend = backend
        self.env = env
        self.skin = skin
        self.download_dir = download_dir
        self.msg = msg
        self.trusted_authserv_ids = trusted_authserv_ids or []
        self.raw_bytes: bytes | None = None

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        yield Static(
            f"[b {k}]Describe[/] [dim]#{safe_markup(self.env.id)} · {safe_markup(account_label(self.env.account))} · {safe_markup(self.env.mailbox)}[/]   "
            f"[{k}]<h/esc>[/] back  [{k}]<y>[/] raw RFC  [{k}]<a>[/] attach  [{k}]<o>[/] links  [{k}]<c>[/] copy",
            id="sub-head",
        )
        with Vertical(id="sub-frame"):
            with VerticalScroll(id="sub-scroll"):
                yield Static("[dim]Loading message metadata and authentication headers…[/]", id="sub-body")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        frame = self.query_one("#sub-frame", Vertical)
        frame.border_title = f" Describe: {safe_markup(self.env.account)}/{safe_markup(self.env.mailbox)}/#{safe_markup(self.env.id)} "
        self.query_one("#sub-scroll", VerticalScroll).focus()
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            [self.env.account, self.env.mailbox, f"#{self.env.id}", "describe"],
            "[dim]<j/k> scroll  <y> raw  <esc> back[/]",
            self.skin,
        )
        self._load()

    def _safe_update_body(self, renderable: RenderableType) -> None:
        if not self.is_attached:
            return
        self.query_one("#sub-body", Static).update(renderable)

    @work(thread=True, exit_on_error=False)
    def _load(self) -> None:
        try:
            msg = self.msg or self.backend.read_message(self.env.account, self.env.mailbox, self.env.id)
            self.msg = msg
            raw: bytes | None = None
            try:
                raw = self.backend.read_raw(self.env.account, self.env.mailbox, self.env.id)
                self.raw_bytes = raw
            except Exception:
                raw = None
            auth = analyze_auth(msg, raw, trusted_authserv_ids=self.trusted_authserv_ids)
            doc = render_describe(
                msg,
                auth=auth,
                raw_bytes=raw,
                trusted_authserv_ids=self.trusted_authserv_ids,
                accent=self.skin.accent,
                key_color=self.skin.accent2,
            )
            self.app.call_from_thread(self._safe_update_body, doc)
        except Exception as exc:
            self.app.call_from_thread(
                self._safe_update_body,
                Text(f"Error describing message: {exc}", style=self.skin.error),
            )

    def action_scroll(self, how: str) -> None:
        _scroll_helper(self.query_one("#sub-scroll", VerticalScroll), how)

    def action_open_raw(self) -> None:
        self.app.push_screen(RawSourceScreen(self.backend, self.env, self.skin, self.download_dir, self.raw_bytes))

    def action_open_attachments(self) -> None:
        if self.msg:
            self.app.push_screen(AttachmentsModal(self.backend, self.msg, self.download_dir, self.skin))

    def action_open_links(self) -> None:
        if self.msg:
            self.app.push_screen(LinksModal(extract_message_links(self.msg), self.skin))

    def action_open_copy(self) -> None:
        self.app.push_screen(CopyModal(self.env, self.msg, self.skin))


class RawSourceScreen(Screen):
    """k9s `y` view: sanitized raw RFC 5322 inspector with base64 collapse, search, and .eml export."""

    BINDINGS = [
        Binding("escape", "cancel_or_back", "back", show=False),
        Binding("q,h,backspace", "app.pop_screen", "back", show=False),
        Binding("slash", "open_search", "search", show=False),
        Binding("n", "next_match", "next match", show=False),
        Binding("N", "prev_match", "prev match", show=False),
        Binding("e", "export_eml", "export .eml", show=False),
        Binding("c", "copy_raw", "copy raw", show=False),
        Binding("j", "scroll('down')", show=False),
        Binding("k", "scroll('up')", show=False),
        Binding("g", "scroll('home')", show=False),
        Binding("G", "scroll('end')", show=False),
        Binding("ctrl+d,space", "scroll('half_down')", show=False),
        Binding("ctrl+u", "scroll('half_up')", show=False),
        Binding("ctrl+f", "scroll('page_down')", show=False),
        Binding("ctrl+b", "scroll('page_up')", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        env: Envelope,
        skin: Skin,
        download_dir: Path,
        raw_bytes: bytes | None = None,
    ):
        super().__init__()
        self.backend = backend
        self.env = env
        self.skin = skin
        self.download_dir = download_dir
        self.raw_bytes = raw_bytes
        self._search = ""
        self._matches: list[int] = []
        self._match_idx = 0

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        yield Static(
            f"[b {k}]Raw RFC 5322[/] [dim]#{safe_markup(self.env.id)} · {safe_markup(account_label(self.env.account))}[/]   "
            f"[{k}]<h/esc>[/] back  [{k}]</>[/] search  [{k}]<n/N>[/] match  [{k}]<e>[/] export .eml  [{k}]<c>[/] copy",
            id="sub-head",
        )
        yield Input(placeholder="search raw RFC 5322… (enter to jump, esc to clear)", id="sub-search")
        with Vertical(id="sub-frame"):
            with VerticalScroll(id="sub-scroll"):
                yield Static("[dim]Fetching raw RFC 5322 source…[/]", id="sub-body")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        inp = self.query_one("#sub-search", Input)
        inp.display = False
        inp.can_focus = False
        self.query_one("#sub-scroll", VerticalScroll).focus()
        self.query_one("#sub-frame", Vertical).border_title = f" Raw RFC 5322: #{safe_markup(self.env.id)} "
        self._update_crumbs()
        if self.raw_bytes is not None:
            self._render_source()
        else:
            self._load()

    def _update_crumbs(self) -> None:
        if not self.is_attached:
            return
        match_str = ""
        if self._search:
            if self._matches:
                match_str = f"[{self.skin.accent}]/{safe_markup(self._search)} [{self._match_idx + 1}/{len(self._matches)}][/]  "
            else:
                match_str = f"[{self.skin.error}]/{safe_markup(self._search)} [0 matches][/]  "
        sz = format_size(len(self.raw_bytes)) if self.raw_bytes else "…"
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            [self.env.account, self.env.mailbox, f"#{self.env.id}", "raw"],
            f"{match_str}[dim]{sz} · <e> export .eml[/]",
            self.skin,
        )

    def _safe_apply_raw(self, raw_bytes: bytes | None, doc: Text | None, matches: list[int], err: str | None) -> None:
        if not self.is_attached:
            return
        if err:
            self.query_one("#sub-body", Static).update(Text(f"Error fetching raw source: {err}", style=self.skin.error))
            return
        if raw_bytes is not None:
            self.raw_bytes = raw_bytes
        if doc is not None:
            self._matches = matches
            self._match_idx = 0
            self.query_one("#sub-body", Static).update(doc)
            self._update_crumbs()
            if matches:
                _scroll_to_line(self.query_one("#sub-scroll", VerticalScroll), matches[0])

    @work(thread=True, exit_on_error=False)
    def _load(self) -> None:
        try:
            raw = self.backend.read_raw(self.env.account, self.env.mailbox, self.env.id)
            doc, matches = render_raw_source(raw, search_query=self._search, key_color=self.skin.accent2)
            self.app.call_from_thread(self._safe_apply_raw, raw, doc, matches, None)
        except Exception as exc:
            self.app.call_from_thread(self._safe_apply_raw, None, None, [], str(exc))

    def _render_source(self) -> None:
        if self.raw_bytes is None or not self.is_attached:
            return
        doc, matches = render_raw_source(self.raw_bytes, search_query=self._search, key_color=self.skin.accent2)
        self._safe_apply_raw(None, doc, matches, None)

    def action_scroll(self, how: str) -> None:
        _scroll_helper(self.query_one("#sub-scroll", VerticalScroll), how)

    def action_open_search(self) -> None:
        inp = self.query_one("#sub-search", Input)
        inp.display = True
        inp.can_focus = True
        inp.value = self._search
        inp.focus()

    def action_cancel_or_back(self) -> None:
        inp = self.query_one("#sub-search", Input)
        if inp.display:
            inp.display = False
            inp.can_focus = False
            self._search = ""
            self._render_source()
            self.query_one("#sub-scroll", VerticalScroll).focus()
        elif self._search:
            self._search = ""
            self._render_source()
        else:
            self.app.pop_screen()

    @on(Input.Submitted, "#sub-search")
    def _search_submit(self, ev: Input.Submitted) -> None:
        self._search = ev.value.strip()
        ev.input.display = False
        ev.input.can_focus = False
        self._render_source()
        self.query_one("#sub-scroll", VerticalScroll).focus()

    def action_next_match(self) -> None:
        if not self._matches:
            return
        self._match_idx = (self._match_idx + 1) % len(self._matches)
        _scroll_to_line(self.query_one("#sub-scroll", VerticalScroll), self._matches[self._match_idx])
        self._update_crumbs()

    def action_prev_match(self) -> None:
        if not self._matches:
            return
        self._match_idx = (self._match_idx - 1) % len(self._matches)
        _scroll_to_line(self.query_one("#sub-scroll", VerticalScroll), self._matches[self._match_idx])
        self._update_crumbs()

    def action_export_eml(self) -> None:
        if not self.raw_bytes:
            return
        self.download_dir.mkdir(parents=True, exist_ok=True)
        path = self.download_dir / f"msg-{_safe_fs_token(self.env.account)}-{_safe_fs_token(self.env.mailbox)}-{_safe_fs_token(self.env.id)}.eml"
        path.write_bytes(self.raw_bytes)
        self.app.notify(f"Exported raw RFC 5322 to {path}", title="m9s", timeout=5, markup=False)

    def action_copy_raw(self) -> None:
        if not self.raw_bytes:
            return
        text = self.raw_bytes.decode("utf-8", errors="replace")
        self.app.copy_to_clipboard(text[:100_000])
        self.app.notify("Copied raw message to clipboard", title="m9s", timeout=3, markup=False)


# ---------------------------------------------------------------------------
# Full Message Reader Screen (`Enter` / `l`) with Full Triage Loop + Link # Jump
# ---------------------------------------------------------------------------

class ReaderScreen(Screen):
    """Full-screen mail reader with Rich rendering, next/prev, link # copy, and complete RW triage."""

    BINDINGS = [
        Binding("escape", "cancel_or_back", "back", show=False),
        Binding("q,h,backspace", "close_reader", "back", show=False),
        Binding("T", "toggle_format", "cycle rich/clean/raw", show=False),
        Binding("W", "toggle_width", "toggle reading width", show=False),
        Binding("Q", "toggle_quotes", "toggle quotes", show=False),
        Binding("H", "toggle_headers", "headers", show=False),
        Binding("d", "open_describe", "describe", show=False),
        Binding("y", "open_raw", "raw", show=False),
        Binding("a", "open_attachments", "attachments", show=False),
        Binding("o", "open_links", "links", show=False),
        Binding("f", "open_link_jump", "copy link #", show=False),
        Binding("c", "open_copy", "copy", show=False),
        Binding("slash", "open_search", "search", show=False),
        Binding("n", "next_match", "next match", show=False),
        Binding("N", "prev_match", "prev match", show=False),
        Binding("right_square_bracket,J", "next_msg", "next message", show=False),
        Binding("left_square_bracket,K", "prev_msg", "prev message", show=False),
        Binding("M", "toggle_seen", "toggle seen", show=False),
        Binding("asterisk", "toggle_flag", "toggle star", show=False),
        Binding("e", "archive_msg", "archive", show=False),
        Binding("v", "move_msg", "move", show=False),
        Binding("X,delete", "delete_msg", "delete", show=False),
        Binding("j", "scroll('down')", show=False),
        Binding("k", "scroll('up')", show=False),
        Binding("g", "scroll('home')", show=False),
        Binding("G", "scroll('end')", show=False),
        Binding("ctrl+d,space", "scroll('half_down')", show=False),
        Binding("ctrl+u", "scroll('half_up')", show=False),
        Binding("ctrl+f", "scroll('page_down')", show=False),
        Binding("ctrl+b", "scroll('page_up')", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        envelopes: list[Envelope],
        index: int,
        skin: Skin,
        download_dir: Path,
        collapse_quotes: bool = False,
        trusted_authserv_ids: list[str] | None = None,
        on_mutated: Callable[[], None] | None = None,
        on_closed: Callable[[tuple[str, str, str]], None] | None = None,
        on_record_undo: Callable[[str, str, str, list[Envelope]], None] | None = None,
    ):
        super().__init__()
        self.backend = backend
        self.envelopes = list(envelopes)
        self.index = max(0, min(index, len(self.envelopes) - 1))
        self.skin = skin
        self.download_dir = download_dir
        self.collapse_quotes = collapse_quotes
        self.trusted_authserv_ids = trusted_authserv_ids or []
        self.on_mutated = on_mutated
        self.on_closed = on_closed
        self.on_record_undo = on_record_undo
        self.full_headers = False
        self.wide_mode = False
        self.prefer_format = "auto"
        self.active_mode = "rich"
        self.msg: MessageDetail | None = None
        self._last_doc: RenderedDocument | None = None
        self._input_mode: str = ""  # "search" | "link"
        self._search = ""
        self._matches: list[int] = []
        self._match_idx = 0
        self._load_gen = 0

    @property
    def env(self) -> Envelope:
        return self.envelopes[self.index]

    def compose(self) -> ComposeResult:
        yield Static(id="rhead")
        yield Input(placeholder="search in message… (enter to jump, n/N next/prev, esc clear)", id="sub-search")
        with Vertical(id="sub-frame"):
            with VerticalScroll(id="rbody"):
                yield Static("[dim]Loading…[/]", id="rtext", classes="reading-measure")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        inp = self.query_one("#sub-search", Input)
        inp.display = False
        inp.can_focus = False
        self.query_one("#rbody", VerticalScroll).focus()
        self._load_current()

    def action_close_reader(self) -> None:
        if self.on_closed and self.envelopes:
            self.on_closed(self.env.key)
        self.app.pop_screen()

    def _render_header(self, mode_used: str = "") -> None:
        if not self.is_attached or not self.envelopes:
            return
        e = self.env
        k = self.skin.accent
        acct_col = account_color(e.account)
        pos = f"{self.index + 1}/{len(self.envelopes)}"
        flags = []
        if e.is_unread:
            flags.append(f"[b {self.skin.unread}]UNREAD[/]")
        if e.is_flagged:
            flags.append(f"[b {self.skin.flagged}]★ STAR[/]")
        if e.is_answered:
            flags.append(f"[{self.skin.accent2}]↩ REPLIED[/]")
        if self.msg and self.msg.attachments:
            flags.append(f"[{k}]⊕ {len(self.msg.attachments)} ATT[/]")
        flag_str = ("  " + " ".join(flags)) if flags else ""

        cc_line = ""
        if self.msg and self.msg.cc_addrs:
            cc_line = f"   [dim]Cc:[/] {safe_markup(', '.join(a.email for a in self.msg.cc_addrs))}"

        ro_hint = "" if self.backend.read_only else f"  [{k}]<M/*/e/v/X>[/] triage"
        self.query_one("#rhead", Static).update(
            f"[b {k}]m[/][b {self.skin.accent2}]9s[/]  "
            f"[{k}]<h/esc>[/] back  [{k}]<\\[/]>[/] prev/next ({pos})  [{k}]<T>[/] view  [{k}]<W>[/] width  "
            f"[{k}]<Q>[/] quotes  [{k}]<H>[/] hdrs  [{k}]<d>[/] desc  [{k}]<y>[/] raw  "
            f"[{k}]<a>[/] att  [{k}]<o/f>[/] links  [{k}]<c>[/] copy  [{k}]</>[/] find{ro_hint}\n"
            f"[b]{safe_markup(e.subject or '(no subject)')}[/]{flag_str}\n"
            f"[dim]From:[/] {safe_markup(e.primary_from.full or '(unknown)')}   "
            f"[dim]To:[/] {safe_markup(', '.join(a.email for a in e.to_addrs) or '-')}{cc_line}\n"
            f"[dim]Date:[/] {format_date_full(e.date)} ({format_age(e.date)} ago)   "
            f"[dim]Size:[/] {format_size(e.size)}   "
            f"[dim]Account:[/] [{acct_col}]{safe_markup(account_label(e.account))}[/]"
        )

        frame = self.query_one("#sub-frame", Vertical)
        mode_tag = f" ({mode_used})" if mode_used else ""
        q_tag = " · quotes:collapsed" if self.collapse_quotes else ""
        frame.border_title = f" Message #{safe_markup(e.id)}{mode_tag}{q_tag} ({pos}) "
        self._update_crumbs()

    def _update_crumbs(self) -> None:
        if not self.is_attached or not self.envelopes:
            return
        e = self.env
        right = []
        if self._search:
            if self._matches:
                right.append(f"[{self.skin.accent}]/{safe_markup(self._search)} [{self._match_idx + 1}/{len(self._matches)}][/]")
            else:
                right.append(f"[{self.skin.error}]/{safe_markup(self._search)} [0][/]")
        if self._last_doc and self._last_doc.links:
            right.append(f"[dim]{len(self._last_doc.links)} links (<f>/<o>)[/]")
        if self.msg and self.msg.attachments:
            right.append(f"[{self.skin.accent}]{len(self.msg.attachments)} attach (<a>)[/]")
        right.append("[dim]RO[/]" if self.backend.read_only else f"[{self.skin.warning}]RW[/]")
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            [e.account, e.mailbox, f"#{e.id}"],
            "  ·  ".join(right),
            self.skin,
        )

    def _build_doc(self, detail: MessageDetail) -> RenderedDocument:
        return render_message_document(
            detail,
            prefer=self.prefer_format,
            collapse_quotes=self.collapse_quotes,
            search_query=self._search,
            accent=self.skin.accent,
            accent2=self.skin.accent2,
            quote_color=self.skin.quote,
            link_color=self.skin.link,
            fg=self.skin.fg,
            crumb_fg=self.skin.crumb_fg,
            surface=self.skin.panel,
            warning_color=self.skin.error,
        )

    def _load_current(self) -> None:
        if not self.envelopes:
            self.action_close_reader()
            return
        self._load_gen += 1
        gen = self._load_gen
        self.msg = None
        self._last_doc = None
        self._matches = []
        self._match_idx = 0
        self._render_header()

        cached = self.backend.get_cached_message(self.env.account, self.env.mailbox, self.env.id)
        if cached is not None:
            self.msg = cached
            self._render_body()
            self._prefetch_neighbors()
            return

        self.query_one("#rtext", Static).update("[dim]Loading message…[/]")
        self._fetch_message(gen, self.env)

    @work(thread=True, exit_on_error=False)
    def _fetch_message(self, gen: int, env: Envelope) -> None:
        try:
            detail = self.backend.read_message(env.account, env.mailbox, env.id)
            doc = self._build_doc(detail)
            if gen == self._load_gen:
                self.app.call_from_thread(self._on_loaded, gen, detail, doc)
        except Exception as exc:
            if gen == self._load_gen:
                self.app.call_from_thread(self._on_load_error, gen, str(exc))

    def _on_load_error(self, gen: int, err: str) -> None:
        if not self.is_attached or gen != self._load_gen:
            return
        self.query_one("#rtext", Static).update(Text(f"Error loading message: {err}", style=self.skin.error))

    def _on_loaded(self, gen: int, detail: MessageDetail, doc: RenderedDocument) -> None:
        if not self.is_attached or gen != self._load_gen:
            return
        self.msg = detail
        self._apply_rendered_doc(doc)
        self._prefetch_neighbors()

    @work(thread=True, exit_on_error=False)
    def _prefetch_neighbors(self) -> None:
        """Warm cache for immediate neighbors so stepping with ] / [ is instant."""
        for offset in (1, -1, 2):
            idx = self.index + offset
            if 0 <= idx < len(self.envelopes):
                e = self.envelopes[idx]
                if self.backend.get_cached_message(e.account, e.mailbox, e.id) is None:
                    try:
                        self.backend.read_message(e.account, e.mailbox, e.id)
                    except Exception:
                        pass

    def _render_body(self) -> None:
        if self.msg is None or not self.is_attached:
            return
        doc = self._build_doc(self.msg)
        self._apply_rendered_doc(doc)

    def _apply_rendered_doc(self, doc: RenderedDocument) -> None:
        if self.msg is None or not self.is_attached:
            return
        self._last_doc = doc
        prefix_lines = 0
        blocks: list[RenderableType] = []
        if self.full_headers:
            hdr_txt = Text()
            for hk, hv in (self.msg.headers or {}).items():
                if not hv:
                    continue
                if isinstance(hv, dict) and not any(hv.values()):
                    continue
                hdr_txt.append(f"{hk}: ", style=f"bold {self.skin.accent2}")
                hdr_txt.append(f"{hv}\n", style="dim")
                prefix_lines += 1
            blocks.append(hdr_txt)
            blocks.append(Rule(style="dim"))
            blocks.append(Text(""))
            prefix_lines += 2

        blocks.append(doc.renderable)

        atts = self.msg.attachments
        if atts:
            blocks.append(Text(""))
            blocks.append(Rule(title="Attachments — press a to download", style=self.skin.accent))
            for p in atts:
                blocks.append(
                    Text(f"  [{p.id}] ⊕ {p.filename or '(unnamed)'}  ({p.mime}, {format_size(p.size)})")
                )

        self._matches = [m + prefix_lines for m in doc.match_lines]
        self._match_idx = 0
        self.active_mode = doc.mode
        rtext = self.query_one("#rtext", Static)
        rtext.set_class(not self.wide_mode, "reading-measure")
        rtext.update(Group(*blocks))
        self._render_header(mode_used=doc.mode)
        if self._matches:
            _scroll_to_line(self.query_one("#rbody", VerticalScroll), self._matches[0])
        else:
            self.query_one("#rbody", VerticalScroll).scroll_home(animate=False)

    def action_scroll(self, how: str) -> None:
        _scroll_helper(self.query_one("#rbody", VerticalScroll), how)

    def action_toggle_format(self) -> None:
        order = ["rich", "clean-text", "raw-text"]
        cur = self.active_mode if self.active_mode in order else "rich"
        self.prefer_format = order[(order.index(cur) + 1) % len(order)]
        if self.msg:
            self._render_body()

    def action_toggle_width(self) -> None:
        self.wide_mode = not self.wide_mode
        self.query_one("#rtext", Static).set_class(not self.wide_mode, "reading-measure")

    def action_toggle_quotes(self) -> None:
        self.collapse_quotes = not self.collapse_quotes
        if self.msg:
            self._render_body()

    def action_toggle_headers(self) -> None:
        self.full_headers = not self.full_headers
        if self.msg:
            self._render_body()

    def action_next_msg(self) -> None:
        if self.index + 1 < len(self.envelopes):
            self.index += 1
            self._load_current()
        else:
            self.app.notify("Last message in list", timeout=2, markup=False)

    def action_prev_msg(self) -> None:
        if self.index > 0:
            self.index -= 1
            self._load_current()
        else:
            self.app.notify("First message in list", timeout=2, markup=False)

    def action_open_describe(self) -> None:
        self.app.push_screen(
            DescribeScreen(
                self.backend,
                self.env,
                self.skin,
                self.download_dir,
                self.msg,
                trusted_authserv_ids=self.trusted_authserv_ids,
            )
        )

    def action_open_raw(self) -> None:
        self.app.push_screen(RawSourceScreen(self.backend, self.env, self.skin, self.download_dir))

    def action_open_attachments(self) -> None:
        if not self.msg:
            self.app.notify("Still loading message…", timeout=2, markup=False)
            return
        parts = [p for p in self.msg.parts if p.role in ("attachment", "inline")]
        if not parts:
            self.app.notify("No attachments on this message", timeout=2, markup=False)
            return
        self.app.push_screen(AttachmentsModal(self.backend, self.msg, self.download_dir, self.skin))

    def action_open_links(self) -> None:
        if not self.msg:
            self.app.notify("Still loading message…", timeout=2, markup=False)
            return
        pre = self._last_doc.links if self._last_doc else None
        links = extract_message_links(self.msg, precomputed=pre)
        if not links:
            self.app.notify("No links found in this message", timeout=2, markup=False)
            return
        self.app.push_screen(LinksModal(links, self.skin))

    def action_open_link_jump(self) -> None:
        links = self._last_doc.links if self._last_doc else []
        if not links:
            self.app.notify("No numbered links in this message", timeout=2, markup=False)
            return
        self._input_mode = "link"
        inp = self.query_one("#sub-search", Input)
        inp.placeholder = f"Copy link # (1–{len(links)}) + Enter  (esc to cancel)"
        inp.display = True
        inp.can_focus = True
        inp.value = ""
        inp.focus()

    def action_open_copy(self) -> None:
        self.app.push_screen(CopyModal(self.env, self.msg, self.skin))

    def action_open_search(self) -> None:
        self._input_mode = "search"
        inp = self.query_one("#sub-search", Input)
        inp.placeholder = "search in message… (enter to jump, n/N next/prev, esc clear)"
        inp.display = True
        inp.can_focus = True
        inp.value = self._search
        inp.focus()

    def action_cancel_or_back(self) -> None:
        inp = self.query_one("#sub-search", Input)
        if inp.display:
            mode = self._input_mode
            self._input_mode = ""
            inp.display = False
            inp.can_focus = False
            if mode == "search":
                self._search = ""
                if self.msg:
                    self._render_body()
            self.query_one("#rbody", VerticalScroll).focus()
        elif self._search:
            self._search = ""
            if self.msg:
                self._render_body()
        else:
            self.action_close_reader()

    @on(Input.Submitted, "#sub-search")
    def _input_submit(self, ev: Input.Submitted) -> None:
        mode = self._input_mode
        self._input_mode = ""
        val = ev.value.strip()
        ev.input.display = False
        ev.input.can_focus = False
        self.query_one("#rbody", VerticalScroll).focus()

        if mode == "link":
            links = self._last_doc.links if self._last_doc else []
            if val.isdigit():
                num = int(val)
                if 1 <= num <= len(links):
                    item = links[num - 1]
                    self.app.copy_to_clipboard(item.url)
                    warn = f" ⚠ actual host: {item.spoof_host}" if item.spoof_host else ""
                    self.app.notify(f"Copied [{num}] {item.url[:68]}{warn}", title="m9s", timeout=4, markup=False)
                else:
                    self.app.notify(f"Link #{num} out of range (1–{len(links)})", severity="warning", timeout=3, markup=False)
            return

        self._search = val
        if self.msg:
            self._render_body()

    def action_next_match(self) -> None:
        if not self._matches:
            return
        self._match_idx = (self._match_idx + 1) % len(self._matches)
        _scroll_to_line(self.query_one("#rbody", VerticalScroll), self._matches[self._match_idx])
        self._update_crumbs()

    def action_prev_match(self) -> None:
        if not self._matches:
            return
        self._match_idx = (self._match_idx - 1) % len(self._matches)
        _scroll_to_line(self.query_one("#rbody", VerticalScroll), self._matches[self._match_idx])
        self._update_crumbs()

    # --- Complete Reader RW Triage ---

    def _guard_rw(self) -> bool:
        if self.backend.read_only:
            self.app.notify("Read-only mode [RO] — close Reader and run :rw to unlock triage", severity="warning", timeout=4, markup=False)
            return False
        return True

    def action_toggle_seen(self) -> None:
        if not self._guard_rw():
            return
        env = self.env
        self._toggle_flag(env, "seen", enable=env.is_unread)

    def action_toggle_flag(self) -> None:
        if not self._guard_rw():
            return
        env = self.env
        self._toggle_flag(env, "flagged", enable=not env.is_flagged)

    @work(thread=True, exit_on_error=False)
    def _toggle_flag(self, env: Envelope, flag: str, enable: bool) -> None:
        try:
            self.backend.set_flag(env.account, env.mailbox, [env.id], flag, enable)
            env.set_flag_local(flag, enable)
            verb = "Marked" if enable else "Unmarked"
            self.app.call_from_thread(self._after_flag, f"{verb} {flag} on #{env.id}", None)
        except (ReadOnlyError, Exception) as exc:
            self.app.call_from_thread(self._after_flag, None, str(exc))

    def _after_flag(self, ok_msg: str | None, err_msg: str | None) -> None:
        if self.on_mutated and ok_msg:
            self.on_mutated()
        if err_msg:
            self.app.notify(f"Flag error: {err_msg}", severity="error", timeout=4, markup=False)
            return
        if self.is_attached:
            self._render_header(mode_used=self.active_mode)
        if ok_msg:
            self.app.notify(ok_msg, timeout=3, markup=False)

    def _remove_and_advance(self, target_key: tuple[str, str, str]) -> None:
        if not self.is_attached:
            return
        for i, e in enumerate(self.envelopes):
            if e.key == target_key:
                self.envelopes.pop(i)
                if i < self.index:
                    self.index -= 1
                break
        if not self.envelopes:
            self.app.pop_screen()
            return
        self.index = max(0, min(self.index, len(self.envelopes) - 1))
        self._load_current()

    def action_archive_msg(self) -> None:
        if not self._guard_rw():
            return
        env = self.env
        dest = self.backend.resolve_mailbox_for_role(env.account, "archive")
        if dest.lower() == env.mailbox.lower():
            self.app.notify(f"Already in {dest}", timeout=2, markup=False)
            return

        def confirmed(ok: bool) -> None:
            if ok:
                self._run_move(env, dest)

        self.app.push_screen(
            ConfirmModal(
                "Archive message?",
                f"Archive #{env.id} ({env.subject[:56]}) from {env.mailbox} → {dest}?",
            ),
            confirmed,
        )

    def action_move_msg(self) -> None:
        if not self._guard_rw():
            return
        env = self.env
        mbs = self.backend.list_mailboxes(env.account)

        def on_dest(dest: str | None) -> None:
            if not dest or dest.lower() == env.mailbox.lower():
                return

            def confirmed(ok: bool) -> None:
                if ok:
                    self._run_move(env, dest)

            self.app.push_screen(
                ConfirmModal(
                    "Move message?",
                    f"Move #{env.id} ({env.subject[:56]}) from {env.mailbox} → {dest}?",
                ),
                confirmed,
            )

        self.app.push_screen(
            MailboxesScreen(mbs, env.mailbox, env.account, self.skin, title_prefix="Move To Mailbox"),
            on_dest,
        )

    @work(thread=True, exit_on_error=False)
    def _run_move(self, env: Envelope, dest: str) -> None:
        try:
            self.backend.move_messages(env.account, env.mailbox, dest, [env.id])
            self.app.call_from_thread(self._after_remove, env, dest, "move", None)
        except Exception as exc:
            self.app.call_from_thread(self._after_remove, env, dest, "move", str(exc))

    def action_delete_msg(self) -> None:
        if not self._guard_rw():
            return
        env = self.env
        in_trash = self.backend.mailbox_has_role(env.account, env.mailbox, "trash")
        note = "PERMANENTLY delete (already in Trash)!" if in_trash else "Move to Trash via himalaya."

        def confirmed(ok: bool) -> None:
            if ok:
                self._run_delete(env, in_trash)

        self.app.push_screen(
            ConfirmModal(
                "Delete message?",
                f"[{env.account}@/{env.mailbox}] #{env.id}\n{env.subject[:64]}\n\n{note}",
                danger=True,
            ),
            confirmed,
        )

    @work(thread=True, exit_on_error=False)
    def _run_delete(self, env: Envelope, permanent: bool) -> None:
        try:
            self.backend.delete_messages(env.account, env.mailbox, [env.id])
            trash = "" if permanent else self.backend.resolve_mailbox_for_role(env.account, "trash")
            self.app.call_from_thread(self._after_remove, env, trash, "delete", None)
        except Exception as exc:
            self.app.call_from_thread(self._after_remove, env, "", "delete", str(exc))

    def _after_remove(self, env: Envelope, dest: str, op: str, err: str | None) -> None:
        if err:
            self.app.notify(f"{op.title()} error: {err}", severity="error", timeout=4, markup=False)
            return
        if dest and self.on_record_undo:
            self.on_record_undo(env.account, env.mailbox, dest, [env])
        if self.on_mutated:
            self.on_mutated()
        self._remove_and_advance(env.key)
        verb = f"Moved to {dest}" if op == "move" else ("Permanently deleted" if not dest else f"Moved to {dest}")
        self.app.notify(f"{verb}: #{env.id} (U to undo)" if dest else f"{verb}: #{env.id}", title="m9s", timeout=3, markup=False)


# ---------------------------------------------------------------------------
# Thread Drill-Down Screen
# ---------------------------------------------------------------------------

class ThreadScreen(Screen):
    """Drill-down view for a multi-message conversation thread with live preview."""

    BINDINGS = [
        Binding("escape,q,h,backspace", "app.pop_screen", "back", show=False),
        Binding("d", "open_describe", "describe", show=False),
        Binding("y", "open_raw", "raw", show=False),
        Binding("a", "open_attachments", "attachments", show=False),
        Binding("o", "open_links", "links", show=False),
        Binding("c", "open_copy", "copy", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        thread: ThreadGroup,
        skin: Skin,
        download_dir: Path,
        collapse_quotes: bool = False,
        trusted_authserv_ids: list[str] | None = None,
        on_mutated: Any = None,
        on_record_undo: Any = None,
    ):
        super().__init__()
        self.backend = backend
        self.thread = thread
        self.skin = skin
        self.download_dir = download_dir
        self.collapse_quotes = collapse_quotes
        self.trusted_authserv_ids = trusted_authserv_ids or []
        self.on_mutated = on_mutated
        self.on_record_undo = on_record_undo
        self._pv_gen = 0

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        subj = safe_markup(self.thread.latest.subject or "(no subject)")
        yield Static(
            f"[b {k}]Thread ({self.thread.count} messages)[/]  [b]{subj}[/]\n"
            f"[{k}]<h/esc>[/] back  [{k}]<j/k>[/] select  [{k}]<enter/l>[/] full reader  "
            f"[{k}]<d>[/] describe  [{k}]<y>[/] raw  [{k}]<a>[/] attach  [{k}]<o>[/] links  [{k}]<c>[/] copy",
            id="sub-head",
        )
        with Vertical(id="thread-top"):
            yield VimTable(cursor_type="row", id="thread-tbl")
        yield PreviewPane(id="thread-pv")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        top = self.query_one("#thread-top", Vertical)
        top.border_title = f" Conversation ({self.thread.count}) · {self.thread.unread_count} unread "
        tbl = self.query_one("#thread-tbl", VimTable)
        tbl.add_column("ST", width=4)
        tbl.add_column("FROM", width=26)
        tbl.add_column("DATE", width=12)
        tbl.add_column("SIZE", width=6)
        tbl.add_column("SUBJECT")

        n = len(self.thread.messages)
        for i, m in enumerate(self.thread.messages):
            tree_glyph = "┌─ " if i == 0 else ("└─ " if i == n - 1 else "├─ ")
            st = Text()
            st.append("●" if m.is_unread else " ", style=self.skin.unread)
            st.append("★" if m.is_flagged else " ", style=self.skin.flagged)
            st.append("⊕" if m.has_attachment else " ", style=self.skin.accent)
            bold = "bold" if m.is_unread else ""
            tbl.add_row(
                st,
                Text(m.primary_from.display[:26], style=bold),
                Text(format_date_short(m.date), style="dim"),
                Text(format_size(m.size), style="dim"),
                Text(tree_glyph + (m.subject or "(no subject)"), style=bold or self.skin.fg),
                key=str(i),
            )
        if n:
            tbl.move_cursor(row=n - 1)
            self._preview_index(n - 1)
        tbl.focus()

        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            [self.thread.latest.account, self.thread.latest.mailbox, f"thread:{n}"],
            f"[dim]{len(self.thread.participants)} participants · {format_size(self.thread.total_size)}[/]",
            self.skin,
        )

    def _current_env(self) -> Envelope | None:
        tbl = self.query_one("#thread-tbl", VimTable)
        if 0 <= tbl.cursor_row < len(self.thread.messages):
            return self.thread.messages[tbl.cursor_row]
        return None

    @on(DataTable.RowHighlighted, "#thread-tbl")
    def _on_highlight(self, ev: DataTable.RowHighlighted) -> None:
        if ev.row_key and ev.row_key.value is not None:
            self._preview_index(int(ev.row_key.value))

    def _preview_index(self, idx: int) -> None:
        if not (0 <= idx < len(self.thread.messages)):
            return
        env = self.thread.messages[idx]
        pv = self.query_one("#thread-pv", PreviewPane)
        acct_col = account_color(env.account)
        self._pv_gen += 1
        gen = self._pv_gen
        cached = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        if cached is not None:
            pv.show_message(cached, self.skin, acct_col, collapse_quotes=self.collapse_quotes)
            return
        pv.show_loading(env, self.skin, acct_col)
        self._load_pv(gen, env, acct_col)

    def _safe_show_pv(self, gen: int, env: Envelope, acct_col: str, detail: MessageDetail | None, doc: RenderedDocument | None, err: str | None) -> None:
        if not self.is_attached or gen != self._pv_gen:
            return
        pv = self.query_one("#thread-pv", PreviewPane)
        if err:
            pv.show_error(env, err, self.skin, acct_col)
        elif detail is not None:
            pv.show_message(detail, self.skin, acct_col, collapse_quotes=self.collapse_quotes, doc=doc)

    @work(thread=True, exit_on_error=False)
    def _load_pv(self, gen: int, env: Envelope, acct_col: str) -> None:
        try:
            detail = self.backend.read_message(env.account, env.mailbox, env.id)
            doc = render_message_document(
                detail,
                prefer="auto",
                collapse_quotes=self.collapse_quotes,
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
                self.app.call_from_thread(self._safe_show_pv, gen, env, acct_col, detail, doc, None)
        except Exception as exc:
            if gen == self._pv_gen:
                self.app.call_from_thread(self._safe_show_pv, gen, env, acct_col, None, None, str(exc))

    @on(DataTable.RowSelected, "#thread-tbl")
    def _open_full(self, ev: DataTable.RowSelected) -> None:
        idx = int(ev.row_key.value)
        self.app.push_screen(
            ReaderScreen(
                self.backend,
                self.thread.messages,
                idx,
                self.skin,
                self.download_dir,
                collapse_quotes=self.collapse_quotes,
                trusted_authserv_ids=self.trusted_authserv_ids,
                on_mutated=self.on_mutated,
                on_record_undo=self.on_record_undo,
            )
        )

    def action_open_describe(self) -> None:
        env = self._current_env()
        if env:
            self.app.push_screen(
                DescribeScreen(
                    self.backend,
                    env,
                    self.skin,
                    self.download_dir,
                    trusted_authserv_ids=self.trusted_authserv_ids,
                )
            )

    def action_open_raw(self) -> None:
        env = self._current_env()
        if env:
            self.app.push_screen(RawSourceScreen(self.backend, env, self.skin, self.download_dir))

    def action_open_attachments(self) -> None:
        env = self._current_env()
        if not env:
            return
        msg = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        if msg:
            self.app.push_screen(AttachmentsModal(self.backend, msg, self.download_dir, self.skin))
        else:
            self.app.notify("Open or wait for preview to inspect attachments", timeout=2, markup=False)

    def action_open_links(self) -> None:
        env = self._current_env()
        if not env:
            return
        msg = self.backend.get_cached_message(env.account, env.mailbox, env.id)
        if msg:
            links = extract_message_links(msg)
            if links:
                self.app.push_screen(LinksModal(links, self.skin))
            else:
                self.app.notify("No links in message", timeout=2, markup=False)

    def action_open_copy(self) -> None:
        env = self._current_env()
        if env:
            msg = self.backend.get_cached_message(env.account, env.mailbox, env.id)
            self.app.push_screen(CopyModal(env, msg, self.skin))


# ---------------------------------------------------------------------------
# k9s Resource Views: Accounts (`:ac`), Mailboxes (`:mb` / `m`), Pulse (`:pulse` / `~`)
# ---------------------------------------------------------------------------

class AccountsScreen(Screen[str | None]):
    """k9s resource table for configured himalaya accounts with live health stats."""

    BINDINGS = [
        Binding("escape,q,h,backspace", "dismiss_none", "back", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        accounts: list[AccountInfo],
        mailbox: str,
        current_ctx: str,
        skin: Skin,
    ):
        super().__init__()
        self.backend = backend
        self.accounts = accounts
        self.mailbox = mailbox
        self.current_ctx = current_ctx
        self.skin = skin

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        yield Static(
            f"[b {k}]Accounts (Contexts)[/]  [dim]<enter/l> switch context  <h/esc> back[/]",
            id="sub-head",
        )
        with Vertical(id="sub-frame"):
            yield VimTable(cursor_type="row", id="acct-tbl")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        self.query_one("#sub-frame", Vertical).border_title = f" Accounts({len(self.accounts) + 1}) · {safe_markup(self.mailbox)} "
        tbl = self.query_one("#acct-tbl", VimTable)
        tbl.add_column("ACTIVE", width=6)
        tbl.add_column("CONTEXT", width=16)
        tbl.add_column("BACKENDS", width=10)
        tbl.add_column("LOADED", width=8)
        tbl.add_column("SERVER", width=8)
        tbl.add_column("UNREAD", width=8)
        tbl.add_column("LATEST", width=8)
        tbl.add_column("RTT", width=9)
        tbl.add_column("STATUS")

        all_loaded = 0
        all_total = 0
        all_unread = 0
        latest_ts = 0.0
        latest_iso = ""
        for a in self.accounts:
            entry = self.backend.get_cached_folder(a.name, self.mailbox)
            if entry:
                all_loaded += len(entry.envelopes)
                all_total += entry.total or len(entry.envelopes)
                all_unread += sum(1 for e in entry.envelopes if e.is_unread)
                for e in entry.envelopes:
                    if e.timestamp > latest_ts:
                        latest_ts = e.timestamp
                        latest_iso = e.date

        tbl.add_row(
            Text("●" if self.current_ctx == "all" else " ", style=self.skin.accent),
            Text("all inboxes", style="bold"),
            Text("imap", style="dim"),
            Text(str(all_loaded)),
            Text(str(all_total) if all_total else "-"),
            Text(str(all_unread), style=f"bold {self.skin.unread}" if all_unread else "dim"),
            Text(format_age(latest_iso) if latest_iso else "-", style="dim"),
            Text("-", style="dim"),
            Text("aggregated", style=self.skin.success),
            key="all",
        )

        for a in self.accounts:
            entry = self.backend.get_cached_folder(a.name, self.mailbox)
            loaded = len(entry.envelopes) if entry else 0
            srv_total = entry.total if entry and entry.total is not None else None
            unread = sum(1 for e in entry.envelopes if e.is_unread) if entry else 0
            newest = entry.envelopes[0].date if entry and entry.envelopes else ""
            rtt = self.backend.get_rtt_ms(a.name)
            err = self.backend.get_last_error(a.name)
            status = (
                Text(err[:40], style=self.skin.error)
                if err
                else Text("connected" if rtt is not None else "idle", style=self.skin.success if rtt is not None else "dim")
            )
            tbl.add_row(
                Text("●" if self.current_ctx == a.name else " ", style=self.skin.accent),
                Text(account_label(a.name), style=f"bold {a.color}"),
                Text(",".join(a.backends) or "imap", style="dim"),
                Text(str(loaded)),
                Text(str(srv_total) if srv_total is not None else "-"),
                Text(str(unread), style=f"bold {self.skin.unread}" if unread else "dim"),
                Text(format_age(newest) if newest else "-", style="dim"),
                Text(f"{rtt:.0f}ms" if rtt is not None else "-", style=self.skin.accent2),
                status,
                key=a.name,
            )

        tbl.focus()
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            ["accounts"], f"[dim]{len(self.accounts)} configured himalaya accounts[/]", self.skin
        )

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    @on(DataTable.RowSelected, "#acct-tbl")
    def _pick(self, ev: DataTable.RowSelected) -> None:
        self.dismiss(str(ev.row_key.value))


class MailboxesScreen(Screen[str | None]):
    """k9s resource table of dynamically discovered mailboxes with quick filter."""

    BINDINGS = [
        Binding("escape,q,h,backspace", "cancel_or_back", "back", show=False),
        Binding("slash", "start_filter", "filter", show=False),
    ]

    def __init__(
        self,
        mailboxes: list[MailboxInfo],
        current_mailbox: str,
        ctx_label: str,
        skin: Skin,
        title_prefix: str = "Mailboxes",
    ):
        super().__init__()
        self.all_mailboxes = mailboxes
        self.shown_mailboxes = list(mailboxes)
        self.current_mailbox = current_mailbox
        self.ctx_label = ctx_label
        self.skin = skin
        self.title_prefix = title_prefix
        self._filt = ""

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        yield Static(
            f"[b {k}]{safe_markup(self.title_prefix)}[/] [dim]({safe_markup(self.ctx_label)})[/]   "
            f"[{k}]<enter/l>[/] select  [{k}]</>[/] filter  [{k}]<h/esc>[/] back",
            id="sub-head",
        )
        yield Input(placeholder="filter mailboxes…", id="sub-search")
        with Vertical(id="sub-frame"):
            yield VimTable(cursor_type="row", id="mb-tbl")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        inp = self.query_one("#sub-search", Input)
        inp.display = False
        inp.can_focus = False
        self.query_one("#sub-frame", Vertical).border_title = f" {safe_markup(self.title_prefix)}({len(self.all_mailboxes)}) "
        tbl = self.query_one("#mb-tbl", VimTable)
        tbl.add_column("ACT", width=3)
        tbl.add_column("MAILBOX", width=24)
        tbl.add_column("ROLE", width=12)
        tbl.add_column("ID")
        self._populate()
        tbl.focus()
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            [self.ctx_label, "mailboxes"], "[dim]discovered from IMAP[/]", self.skin
        )

    def _populate(self) -> None:
        tbl = self.query_one("#mb-tbl", VimTable)
        tbl.clear()
        f = self._filt.lower()
        self.shown_mailboxes = [
            m for m in self.all_mailboxes
            if not f or f in m.name.lower() or f in (m.role or "").lower()
        ]
        cur_idx = 0
        for i, m in enumerate(self.shown_mailboxes):
            is_cur = m.name.lower() == self.current_mailbox.lower()
            if is_cur:
                cur_idx = i
            tbl.add_row(
                Text("●" if is_cur else " ", style=self.skin.accent),
                Text(m.name, style=f"bold {self.skin.accent2}" if is_cur else "bold"),
                Text(m.role or "-", style=self.skin.success if m.role else "dim"),
                Text(m.id, style="dim"),
                key=m.name,
            )
        if self.shown_mailboxes:
            tbl.move_cursor(row=cur_idx)

    def action_start_filter(self) -> None:
        inp = self.query_one("#sub-search", Input)
        inp.display = True
        inp.can_focus = True
        inp.focus()

    def action_cancel_or_back(self) -> None:
        inp = self.query_one("#sub-search", Input)
        if inp.display:
            inp.display = False
            inp.can_focus = False
            inp.value = ""
            self._filt = ""
            self._populate()
            self.query_one("#mb-tbl", VimTable).focus()
        else:
            self.dismiss(None)

    @on(Input.Changed, "#sub-search")
    def _on_filt(self, ev: Input.Changed) -> None:
        self._filt = ev.value.strip()
        self._populate()

    @on(Input.Submitted, "#sub-search")
    def _on_filt_done(self, ev: Input.Submitted) -> None:
        self.query_one("#mb-tbl", VimTable).focus()

    @on(DataTable.RowSelected, "#mb-tbl")
    def _pick(self, ev: DataTable.RowSelected) -> None:
        self.dismiss(str(ev.row_key.value))


class PulseScreen(Screen[str | None]):
    """k9s `:pulses`-inspired telemetry dashboard: per-account health, local-TZ 14d sparkline, top senders."""

    BINDINGS = [
        Binding("escape,q,h,backspace", "dismiss_none", "back", show=False),
    ]

    def __init__(
        self,
        backend: HimalayaBackend,
        accounts: list[AccountInfo],
        envelopes: list[Envelope],
        mailbox: str,
        skin: Skin,
    ):
        super().__init__()
        self.backend = backend
        self.accounts = accounts
        self.envelopes = envelopes
        self.mailbox = mailbox
        self.skin = skin

    def compose(self) -> ComposeResult:
        k = self.skin.accent
        yield Static(
            f"[b {k}]Mail Pulse[/] [dim]({safe_markup(self.mailbox)} · {len(self.envelopes)} loaded envelopes)[/]   "
            f"[{k}]<enter>[/] filter by sender  [{k}]<h/esc>[/] back",
            id="sub-head",
        )
        yield Static(id="pulse-cards")
        yield Static(id="pulse-spark")
        with Vertical(id="sub-frame"):
            yield VimTable(cursor_type="row", id="pulse-tbl")
        yield CrumbBar(id="sub-crumbs")

    def on_mount(self) -> None:
        self._render_cards()
        self._render_sparkline()
        self._render_senders()
        self.query_one("#pulse-tbl", VimTable).focus()
        self.query_one("#sub-crumbs", CrumbBar).update_crumbs(
            ["pulse", self.mailbox],
            "[dim]<enter> jump to sender filter · <esc> back[/]",
            self.skin,
        )

    def _render_cards(self) -> None:
        lines: list[str] = []
        by_acct: dict[str, list[Envelope]] = {a.name: [] for a in self.accounts}
        for e in self.envelopes:
            by_acct.setdefault(e.account, []).append(e)

        for a in self.accounts:
            envs = by_acct.get(a.name, [])
            entry = self.backend.get_cached_folder(a.name, self.mailbox)
            srv_total = entry.total if entry and entry.total is not None else len(envs)
            unread = sum(1 for e in envs if e.is_unread)
            flagged = sum(1 for e in envs if e.is_flagged)
            att = sum(1 for e in envs if e.has_attachment)
            total_sz = sum(e.size or 0 for e in envs)
            pct = (unread / len(envs) * 100.0) if envs else 0.0
            rtt = self.backend.get_rtt_ms(a.name)
            rtt_str = f"{rtt:.0f}ms" if rtt is not None else "-"
            bar_len = 16
            filled = int(round((unread / len(envs)) * bar_len)) if envs else 0
            bar = f"[{self.skin.unread}]{'█' * filled}[/][dim]{'░' * (bar_len - filled)}[/]"
            lines.append(
                f"  [b {a.color}]{safe_markup(account_label(a.name)):<10}[/]  "
                f"loaded:[b]{len(envs):>3}[/]/{srv_total:<4}  "
                f"unread:[b {self.skin.unread}]{unread:>3}[/] ({pct:4.0f}%) {bar}  "
                f"star:[{self.skin.flagged}]{flagged:<2}[/]  att:[{self.skin.accent}]{att:<2}[/]  "
                f"size:[dim]{format_size(total_sz):>6}[/]  rtt:[{self.skin.accent2}]{rtt_str}[/]"
            )
        self.query_one("#pulse-cards", Static).update(
            f"[b {self.skin.accent}]Account Health[/]\n" + ("\n".join(lines) or "  [dim](no accounts loaded)[/]")
        )

    def _render_sparkline(self) -> None:
        blocks = "▁▂▃▄▅▆▇█"
        now_local = datetime.now().astimezone().date()
        days = [now_local - timedelta(days=offset) for offset in range(13, -1, -1)]
        counts: Counter[Any] = Counter()
        for e in self.envelopes:
            d = parse_iso_date(e.date)
            if d:
                counts[d.astimezone().date()] += 1
        vals = [counts.get(day, 0) for day in days]
        peak = max(vals) if vals else 0
        spark_chars = []
        for v in vals:
            if peak == 0:
                spark_chars.append("▁")
            else:
                idx = min(len(blocks) - 1, int(round((v / peak) * (len(blocks) - 1))))
                spark_chars.append(blocks[idx])
        spark = "".join(spark_chars)
        total_14d = sum(vals)
        start_lbl = days[0].strftime("%b %d")
        end_lbl = days[-1].strftime("%b %d")
        self.query_one("#pulse-spark", Static).update(
            f"[b {self.skin.accent}]14-Day Volume (loaded pages, local TZ)[/]  [dim]{start_lbl} → {end_lbl}[/]   "
            f"[{self.skin.accent2}]{' '.join(spark)}[/]   "
            f"[dim]total:[/] [b]{total_14d}[/]   [dim]peak:[/] [b {self.skin.accent}]{peak}/day[/]"
        )

    def _render_senders(self) -> None:
        self.query_one("#sub-frame", Vertical).border_title = " Top Senders (Enter to filter inbox) "
        tbl = self.query_one("#pulse-tbl", VimTable)
        tbl.add_column("SENDER", width=28)
        tbl.add_column("ADDRESS", width=32)
        tbl.add_column("MSGS", width=5)
        tbl.add_column("UNREAD", width=6)
        tbl.add_column("SIZE", width=7)
        tbl.add_column("VOLUME")

        stats: dict[str, dict[str, Any]] = {}
        for e in self.envelopes:
            addr = (e.primary_from.email or e.primary_from.display or "(unknown)").lower()
            rec = stats.setdefault(addr, {"name": e.primary_from.display or addr, "count": 0, "unread": 0, "size": 0})
            rec["count"] += 1
            if e.is_unread:
                rec["unread"] += 1
            rec["size"] += e.size or 0

        ranked = sorted(stats.items(), key=lambda kv: (-kv[1]["count"], -kv[1]["unread"], kv[0]))[:30]
        max_c = ranked[0][1]["count"] if ranked else 1
        for email_addr, rec in ranked:
            bar_w = max(1, int(round((rec["count"] / max_c) * 20)))
            tbl.add_row(
                Text(rec["name"][:28], style="bold"),
                Text(email_addr[:32], style="dim"),
                Text(str(rec["count"]), style=f"bold {self.skin.accent}"),
                Text(str(rec["unread"]), style=f"bold {self.skin.unread}" if rec["unread"] else "dim"),
                Text(format_size(rec["size"]), style="dim"),
                Text("█" * bar_w, style=self.skin.accent2),
                key=email_addr,
            )

    def action_dismiss_none(self) -> None:
        self.dismiss(None)

    @on(DataTable.RowSelected, "#pulse-tbl")
    def _pick_sender(self, ev: DataTable.RowSelected) -> None:
        addr = str(ev.row_key.value)
        if addr:
            self.dismiss(f"from:{addr}")
