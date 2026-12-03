"""Rich email rendering: sanitized DOM HTML renderer, link spoof warnings, auth analysis, and raw source."""
from __future__ import annotations

import email
import email.policy
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from rich import box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.rule import Rule
from rich.style import Style
from rich.table import Table
from rich.text import Text

from .models import (
    AuthResult,
    LinkItem,
    MessageDetail,
    format_age,
    format_date_full,
    format_size,
    has_control_chars,
    sanitize_terminal_text,
)

# Invisible preheader/tracking characters commonly injected by marketing emails
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\u034f\ufeff\u00ad]+")
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")
_ANGLE_LINK_RE = re.compile(
    r"(?P<label>[^\n<>()\[\]]{2,70}?)\s*[\(<](?P<url>https?://[^\s<>()]+?)[\)>]"
)
_QUOTE_SPLIT_RE = re.compile(
    r"^(?:On .+ wrote:\s*$|-{3,}\s*Original Message\s*-{3,}|_{5,}\s*$|From:\s+.+@.+)",
    re.IGNORECASE,
)
_AUTH_TOKEN_RE = re.compile(r"\b(spf|dkim|dmarc)\s*=\s*([a-zA-Z0-9_-]+)", re.IGNORECASE)
_FOOTER_RE = re.compile(
    r"(?:^©\s*\d{4}|all rights reserved|you received this (?:email|message)|"
    r"update your (?:email )?preferences|manage (?:your )?preferences|"
    r"unsubscribe from|privacy policy\s*[|·•]|view (?:this email )?in (?:your )?browser)",
    re.IGNORECASE,
)
_TRACKING_IMG_RE = re.compile(
    r"(?:open|pixel|track|beacon|spacer|1x1|blank|shim|clear\.gif|wf/open|trk\.|click\.)",
    re.IGNORECASE,
)
_SOCIAL_WORDS = {
    "facebook", "twitter", "x", "linkedin", "instagram", "youtube", "github",
    "tiktok", "discord", "threads", "bluesky", "medium", "rss", "blog",
}
_NOISY_ALT_RE = re.compile(
    r"^(?:spacer|divider|pixel|line|icon|bullet|arrow|dot|img|image|photo|banner|logo|tracking|blank|\s*)$",
    re.IGNORECASE,
)
_PREHEADER_HINT_RE = re.compile(
    r"(?:preheader|preview[-_]?text|visually[-_]?hidden|sr[-_]?only|emailpreheader|mktpreview)",
    re.IGNORECASE,
)
_QUOTE_CONTAINER_RE = re.compile(r"(?:gmail_quote|yahoo_quoted|moz-cite-prefix|appendonsend)", re.IGNORECASE)
_DOMAIN_LIKE_RE = re.compile(r"^(?:https?://)?([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)+)(?:[/?#].*)?$", re.IGNORECASE)
_BASE64_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]{56,}$")


def clean_invisible(text: str) -> str:
    return _ZERO_WIDTH_RE.sub("", sanitize_terminal_text(text or "", keep_newlines=True))


def _trim_url(url: str) -> str:
    return url.rstrip(".,;:!?)>]}")


def _is_safe_url(url: str) -> bool:
    if not url or has_control_chars(url):
        return False
    low = url.lower()
    return low.startswith(("http://", "https://"))


def _is_unsubscribe(url: str, label: str) -> bool:
    hay = f"{url} {label}".lower()
    return any(
        k in hay
        for k in ("unsubscribe", "optout", "opt-out", "email-preferences", "manage-preferences", "subscription")
    )


def _short_url_label(url: str) -> str:
    try:
        u = urlparse(url)
        host = u.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        path = (u.path or "").strip("/")
        if not path or len(path) > 28 or re.search(r"[A-Za-z0-9_-]{18,}", path):
            return host or url[:36]
        return f"{host}/{path}"
    except Exception:
        return url[:36]


def _host_base(host: str) -> str:
    h = host.lower().strip(".")
    if h.startswith("www."):
        h = h[4:]
    parts = h.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return h


def _detect_spoof_host(label: str, url: str) -> str:
    """Return actual href host if label looks like a different domain (OSC 8 anti-spoof)."""
    m = _DOMAIN_LIKE_RE.match((label or "").strip())
    if not m:
        return ""
    label_host = m.group(1).lower()
    # Ignore filenames like report.pdf or v2.0
    tld = label_host.rsplit(".", 1)[-1]
    if tld in {"pdf", "png", "jpg", "jpeg", "gif", "zip", "csv", "txt", "doc", "docx", "xlsx", "eml"} or tld.isdigit():
        return ""
    actual_host = (urlparse(url).hostname or "").lower()
    if not actual_host:
        return ""
    if _host_base(label_host) != _host_base(actual_host):
        return actual_host
    return ""


def _parse_style(style_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in (style_str or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            k = k.strip().lower()
            v = v.strip().lower()
            if k:
                out[k] = v
    return out


def _font_size_px(style_map: dict[str, str]) -> float | None:
    """Parse CSS font-size accurately, handling %, px, pt, em, rem without mistaking 100% for 100px."""
    raw = (style_map.get("font-size") or "").split("!", 1)[0].strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(px|pt|em|rem|%)?", raw, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "px").lower()
    if unit == "%":
        return (val / 100.0) * 16.0
    if unit == "pt":
        return val * 1.333
    if unit in ("em", "rem"):
        return val * 16.0
    if unit == "px":
        return val
    return None


def _is_bold_style(style_map: dict[str, str]) -> bool:
    fw = (style_map.get("font-weight") or "").split("!", 1)[0].strip()
    if fw in ("bold", "bolder"):
        return True
    try:
        return int(fw) >= 600
    except ValueError:
        return False


def _is_hidden_tag(tag: Tag, style_map: dict[str, str]) -> bool:
    """Detect truly hidden subtrees WITHOUT mistaking MJML `font-size:0` wrappers for hidden content."""
    if tag.has_attr("hidden"):
        return True
    if (tag.get("aria-hidden") or "").lower() == "true" and not tag.get_text(strip=True):
        return True
    disp = style_map.get("display", "")
    if disp.startswith("none"):
        return True
    vis = style_map.get("visibility", "")
    if vis.startswith("hidden"):
        return True
    op = style_map.get("opacity", "")
    if op in ("0", "0.0"):
        return True
    mh = style_map.get("max-height", "")
    ov = style_map.get("overflow", "")
    if mh in ("0", "0px", "0pt") and "hidden" in ov:
        return True
    id_cls = " ".join(filter(None, [str(tag.get("id") or ""), " ".join(tag.get("class") or [])]))
    if id_cls and _PREHEADER_HINT_RE.search(id_cls):
        return True
    return False


def _is_quote_container(tag: Tag) -> bool:
    id_cls = " ".join(filter(None, [str(tag.get("id") or ""), " ".join(tag.get("class") or [])]))
    return bool(id_cls and _QUOTE_CONTAINER_RE.search(id_cls))


def _is_cta_link(tag: Tag, style_map: dict[str, str], label: str) -> bool:
    if not label or len(label) > 56 or len(label) < 2:
        return False
    cls = " ".join(tag.get("class") or []).lower()
    if any(w in cls for w in ("btn", "button", "cta")):
        return True
    bg = style_map.get("background-color") or style_map.get("background") or ""
    if bg and not any(x in bg for x in ("transparent", "none", "inherit", "#fff", "#ffffff", "white", "rgb(255, 255, 255)")):
        return True
    if "border-radius" in style_map and ("padding" in style_map or "border" in style_map):
        return True
    parent = tag.parent
    if isinstance(parent, Tag) and parent.name in ("td", "div", "span"):
        p_style = _parse_style(str(parent.get("style") or ""))
        p_bg = p_style.get("background-color") or str(parent.get("bgcolor") or "").lower()
        p_cls = " ".join(parent.get("class") or []).lower()
        if any(w in p_cls for w in ("btn", "button", "cta")):
            return True
        if p_bg and not any(x in p_bg for x in ("transparent", "none", "#fff", "#ffffff", "white", "#f", "#e", "rgb(255")):
            parent_txt = clean_invisible(parent.get_text(" ", strip=True))
            if parent_txt and len(parent_txt) <= len(label) + 4:
                return True
    return False


def _is_data_table(table: Tag) -> bool:
    """Distinguish genuine data tables (invoices, metrics) from email layout wrapper tables."""
    role = (table.get("role") or "").lower()
    if role in ("presentation", "none"):
        return False
    if table.find("table") is not None:
        return False
    rows = [r for r in table.find_all("tr", recursive=False)]
    if not rows:
        tbody = table.find("tbody", recursive=False)
        thead = table.find("thead", recursive=False)
        if thead:
            rows.extend(thead.find_all("tr", recursive=False))
        if tbody:
            rows.extend(tbody.find_all("tr", recursive=False))
    if len(rows) < 2 or len(rows) > 30:
        return False
    col_counts: list[int] = []
    non_empty_cells = 0
    total_cells = 0
    has_th = False
    for r in rows:
        cells = r.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        if any(c.name == "th" for c in cells):
            has_th = True
        col_counts.append(len(cells))
        for c in cells:
            total_cells += 1
            txt = clean_invisible(c.get_text(" ", strip=True))
            if txt:
                non_empty_cells += 1
            if len(txt) > 140:
                return False
    if not col_counts:
        return False
    max_cols = max(col_counts)
    min_cols = min(col_counts)
    if max_cols < 2 or max_cols > 5:
        return False
    if max_cols != min_cols and not has_th:
        return False
    if total_cells == 0 or (non_empty_cells / total_cells) < 0.65:
        return False
    return True


def _is_tiny_or_tracking_img(tag: Tag) -> bool:
    src = str(tag.get("src") or "")
    alt = clean_invisible(str(tag.get("alt") or "")).strip()
    if _TRACKING_IMG_RE.search(src):
        return True
    for dim_attr in ("width", "height"):
        raw = str(tag.get(dim_attr) or "").strip().lower().rstrip("px")
        if raw.isdigit() and int(raw) <= 24:
            return True
    if not alt or _NOISY_ALT_RE.match(alt):
        return True
    return False


def _is_social_or_icon_link(tag: Tag, label: str) -> bool:
    low = label.lower().strip()
    if low in _SOCIAL_WORDS:
        return True
    if tag.find("img") is not None and not clean_invisible(
        "".join(s for s in tag.strings if s.parent and s.parent.name != "img")
    ).strip():
        if len(low) <= 24:
            return True
    return False


def _clean_ws(s: str) -> str:
    return re.sub(r"[ \t\r\n\f\v\u00a0]+", " ", clean_invisible(s))


@dataclass
class RenderedDocument:
    renderable: RenderableType
    plain_text: str
    links: list[LinkItem]
    mode: str
    match_lines: list[int]


# ---------------------------------------------------------------------------
# Thread-safe RenderedDocument Cache
# ---------------------------------------------------------------------------

class _RenderCache:
    def __init__(self, maxsize: int = 64):
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, RenderedDocument] = OrderedDict()

    def get(self, key: Any) -> RenderedDocument | None:
        with self._lock:
            val = self._data.get(key)
            if val is not None:
                self._data.move_to_end(key)
            return val

    def put(self, key: Any, val: RenderedDocument) -> None:
        with self._lock:
            self._data[key] = val
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)


_RENDER_CACHE = _RenderCache(maxsize=64)


# ---------------------------------------------------------------------------
# DOM-based Rich HTML Renderer
# ---------------------------------------------------------------------------

class _RichHTMLBuilder:
    """Walks a cleaned BeautifulSoup HTML email tree and builds Rich renderables + clean text."""

    SKIP_TAGS = {"script", "style", "head", "title", "noscript", "svg", "template", "meta", "link", "object"}
    HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(
        self,
        *,
        accent: str = "#ff8700",
        accent2: str = "#5fafff",
        link_color: str = "#87d7af",
        quote_color: str = "#6e7b8b",
        fg: str = "#d8dee9",
        crumb_fg: str = "#0b0f14",
        surface: str = "#161d27",
        warning_color: str = "#ff5f5f",
        search_query: str = "",
        collapse_quotes: bool = False,
    ) -> None:
        self.accent = accent
        self.accent2 = accent2
        self.link_color = link_color
        self.quote_color = quote_color
        self.fg = fg
        self.crumb_fg = crumb_fg
        self.surface = surface
        self.warning_color = warning_color
        self.search_pattern = re.compile(re.escape(search_query), re.IGNORECASE) if search_query else None
        self.collapse_quotes = collapse_quotes

        self.links: list[LinkItem] = []
        self._url_to_idx: dict[str, int] = {}
        self.blocks: list[RenderableType] = []
        self.plain_lines: list[str] = []
        self._cur = Text()
        self._in_footer = False
        self._footer_started = False
        self._social_bar: list[tuple[str, str]] = []
        self._last_was_rule = False
        self._last_text_norm = ""

    def _register_link(self, url: str, label: str) -> tuple[int, str]:
        """Register validated HTML href verbatim (no URL trimming!) and check spoof host."""
        clean_url = url.strip()
        spoof = _detect_spoof_host(label, clean_url)
        if clean_url in self._url_to_idx:
            return self._url_to_idx[clean_url], spoof
        idx = len(self.links) + 1
        self._url_to_idx[clean_url] = idx
        self.links.append(
            LinkItem(
                url=clean_url,
                label=(label or _short_url_label(clean_url))[:100],
                is_unsubscribe=_is_unsubscribe(clean_url, label),
                spoof_host=spoof,
            )
        )
        return idx, spoof

    def _append_styled(self, text: str, style: Style | str = "") -> None:
        if not text:
            return
        if self.search_pattern:
            pos = 0
            for m in self.search_pattern.finditer(text):
                if m.start() > pos:
                    self._cur.append(text[pos:m.start()], style=style)
                self._cur.append(text[m.start():m.end()], style="bold #0b0f14 on #ffaf00")
                pos = m.end()
            if pos < len(text):
                self._cur.append(text[pos:], style=style)
        else:
            self._cur.append(text, style=style)

    def _flush_social_bar(self) -> None:
        if not self._social_bar:
            return
        if len(self._social_bar) >= 2:
            t = Text()
            t.append("Links: ", style="dim")
            for i, (lbl, url) in enumerate(self._social_bar):
                if i > 0:
                    t.append("  ·  ", style="dim")
                t.append(lbl, style=Style(color=self.link_color, dim=True, underline=True, link=url))
            self.blocks.append(t)
            self.plain_lines.append(t.plain)
        self._social_bar.clear()

    def _flush_paragraph(self, *, heading_level: int = 0, quote_depth: int = 0, extra_space: bool = True) -> None:
        raw = self._cur.plain.strip()
        if not raw:
            self._cur = Text()
            return

        # Only deduplicate long adjacent responsive desktop+mobile duplicate paragraphs (>40 chars)
        norm = re.sub(r"\s+", " ", raw).lower()
        if len(norm) > 40 and norm == self._last_text_norm:
            self._cur = Text()
            return
        self._last_text_norm = norm

        if not self._in_footer and len(self.blocks) >= 2 and _FOOTER_RE.search(raw):
            self._in_footer = True
            if not self._footer_started:
                self._footer_started = True
                self._flush_social_bar()
                self.blocks.append(Rule(style="dim"))
                self.plain_lines.append("─" * 48)

        self._flush_social_bar()

        para = self._cur.copy()
        para.rstrip()
        lead_ws = len(para.plain) - len(para.plain.lstrip())
        if lead_ws > 0:
            para = para[lead_ws:]

        if self._in_footer:
            para.stylize("dim")
        elif heading_level == 1:
            if re.fullmatch(r"\d{4,8}", raw):
                self.blocks.append(
                    Panel(
                        Text(f"  {raw}  ", style=f"bold {self.accent}"),
                        title="Code",
                        border_style=self.accent,
                        box=box.ROUNDED,
                        expand=False,
                    )
                )
                self.plain_lines.append(raw)
                self._last_was_rule = False
                self._cur = Text()
                return
            para.stylize(f"bold {self.accent}")
            if self.blocks and not self._last_was_rule:
                self.blocks.append(Text(""))
            self.blocks.append(para)
            self.blocks.append(Rule(style=f"dim {self.accent}"))
            self.plain_lines.append(f"▸ {para.plain}")
            self._last_was_rule = True
            self._cur = Text()
            return
        elif heading_level == 2:
            para.stylize(f"bold {self.accent2}")
            if self.blocks:
                self.blocks.append(Text(""))
            self.blocks.append(para)
            self.plain_lines.append(f"▸ {para.plain}")
            self._last_was_rule = False
            self._cur = Text()
            return

        if quote_depth > 0:
            bar = Text("│ " * quote_depth, style=self.quote_color)
            para.stylize(self.quote_color)
            quoted = Text()
            for idx, line in enumerate(para.split("\n")):
                if idx > 0:
                    quoted.append("\n")
                quoted.append_text(bar)
                quoted.append_text(line)
            self.blocks.append(quoted)
            self.plain_lines.extend(quoted.plain.splitlines())
        else:
            self.blocks.append(para)
            self.plain_lines.extend(para.plain.splitlines())
            if extra_space:
                self.blocks.append(Text(""))

        self._last_was_rule = False
        self._cur = Text()

    def _add_cta_button(self, label: str, url: str) -> None:
        self._flush_paragraph(extra_space=False)
        self._flush_social_bar()
        idx, spoof = self._register_link(url, label)
        btn = Text()
        btn.append(
            f" ▸ {label} ↗ ",
            style=Style(
                color=self.crumb_fg,
                bgcolor=self.accent,
                bold=True,
                link=url,
            ),
        )
        btn.append(f"  [{idx}]", style="dim")
        if spoof:
            btn.append(f"  ⚠ {spoof}", style=f"bold {self.warning_color}")
        self.blocks.append(btn)
        self.blocks.append(Text(""))
        self.plain_lines.append(f"[▸ {label}] [{idx}]")
        self._last_was_rule = False

    def _add_data_table(self, table_tag: Tag) -> None:
        self._flush_paragraph(extra_space=False)
        self._flush_social_bar()
        rows_tags = table_tag.find_all("tr")
        if not rows_tags:
            return
        parsed_rows: list[tuple[bool, list[str]]] = []
        for tr in rows_tags:
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            is_hdr = any(c.name == "th" for c in cells)
            # Extract links inside data tables so they reach Links drawer & LinksModal!
            for a in tr.find_all("a"):
                href = str(a.get("href") or "").strip()
                if _is_safe_url(href):
                    lbl = _clean_ws(a.get_text(" ", strip=True)).strip()
                    self._register_link(href, lbl)
            vals = [_clean_ws(c.get_text(" ", strip=True)).strip() for c in cells]
            if any(vals):
                parsed_rows.append((is_hdr, vals))
        if not parsed_rows:
            return

        ncols = max(len(r[1]) for r in parsed_rows)
        has_header = parsed_rows[0][0]
        rt = Table(
            box=box.ROUNDED,
            border_style="dim",
            header_style=f"bold {self.accent2}",
            show_header=has_header,
            expand=False,
            padding=(0, 1),
        )
        start = 0
        if has_header:
            hdr_vals = parsed_rows[0][1] + [""] * (ncols - len(parsed_rows[0][1]))
            for h in hdr_vals:
                rt.add_column(h)
            self.plain_lines.append(" | ".join(hdr_vals))
            start = 1
        else:
            for _ in range(ncols):
                rt.add_column("")
        for _, vals in parsed_rows[start:]:
            padded = vals + [""] * (ncols - len(vals))
            rt.add_row(*padded)
            self.plain_lines.append(" | ".join(padded))

        self.blocks.append(rt)
        self.blocks.append(Text(""))
        self._last_was_rule = False

    def _walk(
        self,
        node: Any,
        *,
        bold: bool = False,
        italic: bool = False,
        code: bool = False,
        quote_depth: int = 0,
        font_zero_self: bool = False,
        list_stack: list[tuple[str, int]] | None = None,
    ) -> None:
        if list_stack is None:
            list_stack = []

        if isinstance(node, Comment):
            return

        if isinstance(node, NavigableString):
            if font_zero_self:
                return
            txt = _clean_ws(str(node))
            if not txt.strip():
                if self._cur.plain and not self._cur.plain.endswith((" ", "\n")):
                    self._cur.append(" ")
                return
            if not self._cur.plain:
                txt = txt.lstrip()
            st = Style(
                bold=bold,
                italic=italic,
                color=self.accent2 if code else None,
                bgcolor=self.surface if code else None,
            )
            self._append_styled(txt, style=st)
            return

        if not isinstance(node, Tag):
            return

        name = node.name.lower()
        if name in self.SKIP_TAGS:
            return

        style_map = _parse_style(str(node.get("style") or ""))
        if _is_hidden_tag(node, style_map):
            return

        # Collapse quoted replies cleanly in rich mode when Q is active
        if self.collapse_quotes and (name == "blockquote" or _is_quote_container(node)):
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            q_lines = max(1, len(clean_invisible(node.get_text("\n", strip=True)).splitlines()))
            note = f"── [{q_lines} quoted line(s) hidden — press Q to expand] ──"
            self.blocks.append(Text(note, style=f"italic {self.accent}"))
            self.blocks.append(Text(""))
            self.plain_lines.append(note)
            return

        fs = _font_size_px(style_map)
        cur_font_zero = (fs == 0.0) if fs is not None else font_zero_self

        if name == "br":
            if self._cur.plain and not self._cur.plain.endswith("\n"):
                self._cur.append("\n")
            return

        if name == "hr":
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            if not self._last_was_rule:
                self.blocks.append(Rule(style="dim"))
                self.plain_lines.append("─" * 48)
                self._last_was_rule = True
            return

        if name == "img":
            if _is_tiny_or_tracking_img(node):
                return
            alt = _clean_ws(str(node.get("alt") or "")).strip()
            if alt and len(alt) <= 72:
                self._append_styled(f" 🖼 {alt} ", style="dim italic")
            return

        if name == "pre":
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            code_txt = clean_invisible(node.get_text()).strip("\n")
            if code_txt:
                panel = Panel(
                    Text(code_txt, style=self.fg),
                    border_style="dim",
                    box=box.ROUNDED,
                    padding=(0, 1),
                    expand=False,
                )
                self.blocks.append(panel)
                self.blocks.append(Text(""))
                self.plain_lines.extend(code_txt.splitlines())
                self._last_was_rule = False
            return

        if name == "table" and _is_data_table(node):
            self._add_data_table(node)
            return

        if name == "a":
            href = str(node.get("href") or "").strip()
            raw_label = _clean_ws(node.get_text(" ", strip=True)).strip()
            if not raw_label:
                img = node.find("img")
                if isinstance(img, Tag) and not _is_tiny_or_tracking_img(img):
                    raw_label = _clean_ws(str(img.get("alt") or "")).strip()

            if _is_safe_url(href):
                if raw_label and _is_social_or_icon_link(node, raw_label):
                    self._register_link(href, raw_label)
                    self._social_bar.append((raw_label, href))
                    return

                if not raw_label:
                    return

                if _is_cta_link(node, style_map, raw_label) and not self._in_footer:
                    self._add_cta_button(raw_label, href)
                    return

                idx, spoof = self._register_link(href, raw_label)
                display = (
                    _short_url_label(href)
                    if raw_label.startswith(("http://", "https://")) and len(raw_label) > 54
                    else raw_label
                )
                if self._cur.plain and not self._cur.plain.endswith((" ", "\n", "(", "[")):
                    self._cur.append(" ")
                link_style = Style(
                    color=self.link_color,
                    bold=bold or _is_bold_style(style_map),
                    italic=italic,
                    underline=True,
                    link=href,
                )
                suffix = "" if display.endswith(("↗", "→", "❯", "›", "»")) else " ↗"
                self._append_styled(f"{display}{suffix}", style=link_style)
                if spoof:
                    self._cur.append(f" ⚠ {spoof}", style=f"bold {self.warning_color}")
                self._cur.append(f"[{idx}]", style="dim")
                return
            elif href.lower().startswith("mailto:") and not has_control_chars(href):
                addr = sanitize_terminal_text(href[7:].split("?", 1)[0], keep_newlines=False)
                display = raw_label or addr
                self._append_styled(display, style=Style(color=self.accent2, underline=True))
                return
            for child in node.children:
                self._walk(
                    child,
                    bold=bold,
                    italic=italic,
                    code=code,
                    quote_depth=quote_depth,
                    font_zero_self=cur_font_zero,
                    list_stack=list_stack,
                )
            return

        next_bold = bold or name in ("b", "strong", "th") or _is_bold_style(style_map)
        next_italic = italic or name in ("i", "em") or style_map.get("font-style") == "italic"
        next_code = code or name in ("code", "kbd", "samp")

        heading_level = 0
        if name in ("h1", "h2"):
            heading_level = 1
        elif name in ("h3", "h4", "h5", "h6"):
            heading_level = 2
        elif name in ("p", "div", "td", "span") and fs is not None and fs >= 21.0:
            txt_preview = _clean_ws(node.get_text(" ", strip=True)).strip()
            if 2 <= len(txt_preview) <= 110 and node.find("table") is None:
                heading_level = 1
        elif name in ("p", "div", "td") and fs is not None and fs >= 17.0 and next_bold:
            txt_preview = _clean_ws(node.get_text(" ", strip=True)).strip()
            if 2 <= len(txt_preview) <= 110 and node.find("table") is None:
                heading_level = 2

        if name == "blockquote":
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            for child in node.children:
                self._walk(
                    child,
                    bold=next_bold,
                    italic=next_italic,
                    code=next_code,
                    quote_depth=quote_depth + 1,
                    font_zero_self=cur_font_zero,
                    list_stack=list_stack,
                )
            self._flush_paragraph(quote_depth=quote_depth + 1)
            return

        if name in ("ul", "ol"):
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            list_stack.append((name, 0))
            for child in node.children:
                self._walk(
                    child,
                    bold=next_bold,
                    italic=next_italic,
                    code=next_code,
                    quote_depth=quote_depth,
                    font_zero_self=cur_font_zero,
                    list_stack=list_stack,
                )
            list_stack.pop()
            self.blocks.append(Text(""))
            return

        if name == "li":
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            indent = "  " * max(0, len(list_stack) - 1)
            if list_stack and list_stack[-1][0] == "ol":
                kind, num = list_stack[-1]
                num += 1
                list_stack[-1] = (kind, num)
                self._cur.append(f"{indent}{num}. ", style=f"bold {self.accent}")
            else:
                self._cur.append(f"{indent}• ", style=f"bold {self.accent}")
            for child in node.children:
                self._walk(
                    child,
                    bold=next_bold,
                    italic=next_italic,
                    code=next_code,
                    quote_depth=quote_depth,
                    font_zero_self=cur_font_zero,
                    list_stack=list_stack,
                )
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            return

        is_block = name in (
            "p", "div", "section", "article", "header", "footer", "main", "aside",
            "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
        )
        if is_block and heading_level > 0:
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            for child in node.children:
                self._walk(
                    child,
                    bold=True,
                    italic=next_italic,
                    code=next_code,
                    quote_depth=quote_depth,
                    font_zero_self=cur_font_zero,
                    list_stack=list_stack,
                )
            self._flush_paragraph(heading_level=heading_level, quote_depth=quote_depth)
            return

        if name in ("td", "div", "table") and "border-top" in style_map and not _clean_ws(node.get_text(strip=True)):
            self._flush_paragraph(quote_depth=quote_depth, extra_space=False)
            if not self._last_was_rule:
                self.blocks.append(Rule(style="dim"))
                self._last_was_rule = True
            return

        if is_block and name in ("p", "tr"):
            self._flush_paragraph(quote_depth=quote_depth, extra_space=(name == "p"))

        for child in node.children:
            self._walk(
                child,
                bold=next_bold,
                italic=next_italic,
                code=next_code,
                quote_depth=quote_depth,
                font_zero_self=cur_font_zero,
                list_stack=list_stack,
            )

        if is_block and name in ("p", "div", "tr", "td", "th", "section", "article", "header", "footer"):
            self._flush_paragraph(quote_depth=quote_depth, extra_space=(name == "p"))

    def build(self, html_body: str) -> RenderedDocument:
        soup = BeautifulSoup(html_body or "", "html.parser")
        root = soup.body or soup
        self._walk(root)
        self._flush_paragraph(extra_space=False)
        self._flush_social_bar()

        compact: list[RenderableType] = []
        for blk in self.blocks:
            is_blank = isinstance(blk, Text) and not blk.plain.strip()
            if is_blank:
                if not compact:
                    continue
                prev = compact[-1]
                if isinstance(prev, Rule) or (isinstance(prev, Text) and not prev.plain.strip()):
                    continue
            elif isinstance(blk, Rule):
                while compact and isinstance(compact[-1], Text) and not compact[-1].plain.strip():
                    compact.pop()
                if compact and isinstance(compact[-1], Rule):
                    continue
            compact.append(blk)
        while compact and isinstance(compact[-1], Text) and not compact[-1].plain.strip():
            compact.pop()
        self.blocks = compact

        if self.links:
            self.blocks.append(Text(""))
            self.blocks.append(Rule(title=f"Links ({len(self.links)}) — press f<#> to copy or o for all", style="dim"))
            for idx, item in enumerate(self.links[:25], 1):
                row = Text()
                row.append(f"  [{idx:>2}] ", style=f"bold {self.accent}")
                lbl = item.label if item.label and not item.label.startswith("http") else _short_url_label(item.url)
                shown_lbl = (lbl[:45].rstrip() + "…") if len(lbl) > 46 else lbl
                row.append(shown_lbl, style=Style(color=self.link_color, underline=True, link=item.url))
                host = _short_url_label(item.url)
                if item.spoof_host:
                    row.append(f"  ⚠ {item.spoof_host}", style=f"bold {self.warning_color}")
                elif host.lower() != lbl.lower():
                    row.append(f"  ({host})", style="dim")
                if item.is_unsubscribe:
                    row.append("  [unsub]", style="dim italic")
                self.blocks.append(row)
            if len(self.links) > 25:
                self.blocks.append(Text(f"  … +{len(self.links) - 25} more links (press o to view all)", style="dim"))

        plain = "\n".join(self.plain_lines).strip()
        # Estimate rendered line indices for search navigation
        match_lines: list[int] = []
        if self.search_pattern:
            y = 0
            for blk in self.blocks:
                if isinstance(blk, Text):
                    for sub in (blk.plain.splitlines() or [""]):
                        if self.search_pattern.search(sub):
                            match_lines.append(y)
                        y += 1
                else:
                    y += 2

        renderable: RenderableType = Group(*self.blocks) if self.blocks else Text("(empty)", style="dim")
        return RenderedDocument(
            renderable=renderable,
            plain_text=plain,
            links=list(self.links),
            mode="rich",
            match_lines=match_lines,
        )


# ---------------------------------------------------------------------------
# Clean Text & Link Extraction Helpers
# ---------------------------------------------------------------------------

def html_to_text_and_links(html_body: str) -> tuple[str, list[LinkItem]]:
    if not html_body:
        return "", []
    builder = _RichHTMLBuilder()
    doc = builder.build(html_body)
    seen = {l.url for l in doc.links}
    links = list(doc.links)
    for extra in extract_links_from_text(doc.plain_text):
        if extra.url not in seen:
            seen.add(extra.url)
            links.append(extra)
    return doc.plain_text, links


def extract_links_from_text(text: str) -> list[LinkItem]:
    links: list[LinkItem] = []
    seen: set[str] = set()
    for m in _URL_RE.finditer(sanitize_terminal_text(text or "")):
        url = _trim_url(m.group(0))
        if _is_safe_url(url) and url not in seen:
            seen.add(url)
            host = urlparse(url).netloc
            links.append(LinkItem(url=url, label=host, is_unsubscribe=_is_unsubscribe(url, host)))
    return links


def extract_message_links(msg: MessageDetail, precomputed: list[LinkItem] | None = None) -> list[LinkItem]:
    links: list[LinkItem] = []
    seen: set[str] = set()
    if precomputed is not None:
        for item in precomputed:
            if item.url not in seen:
                seen.add(item.url)
                links.append(item)
    elif msg.html:
        _, html_links = html_to_text_and_links(msg.html)
        for item in html_links:
            if item.url not in seen:
                seen.add(item.url)
                links.append(item)
    if msg.text and precomputed is None:
        for item in extract_links_from_text(msg.text):
            if item.url not in seen:
                seen.add(item.url)
                links.append(item)
    lu = msg.headers.get("listUnsubscribe")
    if lu:
        for item in extract_links_from_text(str(lu)):
            if item.url not in seen:
                seen.add(item.url)
                links.append(LinkItem(url=item.url, label="List-Unsubscribe", is_unsubscribe=True))
    return links


def collapse_quoted_lines(text: str) -> tuple[str, int]:
    """Collapse trailing reply chains and deep '>' quoted sections."""
    lines = text.splitlines()
    out: list[str] = []
    hidden = 0
    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        if _QUOTE_SPLIT_RE.match(ln.strip()) and i > 0:
            rem = n - i
            if rem >= 3:
                hidden += rem
                out.append(f"── [{rem} quoted lines hidden — press Q to expand] ──")
                break
        if ln.lstrip().startswith(">"):
            j = i
            while j < n and (lines[j].lstrip().startswith(">") or not lines[j].strip()):
                j += 1
            block_len = j - i
            if block_len >= 4:
                hidden += block_len
                out.append(f"── [{block_len} quoted lines hidden — press Q to expand] ──")
                i = j
                continue
        out.append(ln)
        i += 1
    return "\n".join(out), hidden


def _plain_text_is_messy(plain: str, html_src: str) -> bool:
    if not html_src:
        return False
    if not plain:
        return True
    urls = _URL_RE.findall(plain)
    if any(len(u) >= 85 for u in urls):
        return True
    if len(urls) >= 3 and len(html_src) > len(plain) * 2:
        return True
    low = html_src.lower()
    if len(html_src) >= 4000 and ("<table" in low or "<style" in low or "background-color" in low):
        return True
    return False


def get_body_text(
    msg: MessageDetail,
    prefer: str = "auto",
    collapse_quotes: bool = False,
) -> tuple[str, str]:
    plain = clean_invisible((msg.text or "").replace("\r\n", "\n")).strip()
    html_src = (msg.html or "").strip()

    if prefer in ("rich", "html") and html_src:
        body, _ = html_to_text_and_links(html_src)
        mode = "rich"
    elif prefer in ("text", "clean-text", "raw-text") and plain:
        body = plain
        mode = prefer
    else:
        if html_src and _plain_text_is_messy(plain, html_src):
            body, _ = html_to_text_and_links(html_src)
            mode = "rich"
        elif plain:
            body = plain
            mode = "clean-text"
        elif html_src:
            body, _ = html_to_text_and_links(html_src)
            mode = "rich"
        else:
            body = "(empty body)"
            mode = "empty"

    if collapse_quotes and body:
        body, _ = collapse_quoted_lines(body)
    return body, mode


def _append_with_search(out: Text, segment: str, style: Style | str, pattern: re.Pattern[str] | None) -> bool:
    if not segment:
        return False
    if not pattern:
        out.append(segment, style=style)
        return False
    pos = 0
    found = False
    for m in pattern.finditer(segment):
        found = True
        if m.start() > pos:
            out.append(segment[pos:m.start()], style=style)
        out.append(segment[m.start():m.end()], style="bold #0b0f14 on #ffaf00")
        pos = m.end()
    if pos < len(segment):
        out.append(segment[pos:], style=style)
    return found


def _render_clean_plain(
    plain: str,
    *,
    collapse_links: bool = True,
    collapse_quotes: bool = False,
    search_query: str = "",
    accent: str = "#ff8700",
    accent2: str = "#5fafff",
    quote_color: str = "#6e7b8b",
    link_color: str = "#87d7af",
    warning_color: str = "#ff5f5f",
    mode_name: str = "clean-text",
) -> RenderedDocument:
    """Render text/plain with tracking-URL collapsing (even during search) and OSC 8 links."""
    text = clean_invisible(plain).strip()
    text = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", text)
    if collapse_quotes and text:
        text, _ = collapse_quoted_lines(text)

    links: list[LinkItem] = []
    url_idx: dict[str, int] = {}

    def reg(url: str, label: str = "") -> tuple[int, str]:
        clean_u = _trim_url(url)
        spoof = _detect_spoof_host(label, clean_u)
        if clean_u in url_idx:
            return url_idx[clean_u], spoof
        i = len(links) + 1
        url_idx[clean_u] = i
        links.append(
            LinkItem(
                url=clean_u,
                label=(label or _short_url_label(clean_u))[:100],
                is_unsubscribe=_is_unsubscribe(clean_u, label),
                spoof_host=spoof,
            )
        )
        return i, spoof

    pattern = re.compile(re.escape(search_query), re.IGNORECASE) if search_query else None
    out = Text()
    match_lines: list[int] = []
    lines = text.splitlines() or ["(empty body)"]
    in_footer = False

    for idx, line in enumerate(lines):
        if idx > 0:
            out.append("\n")

        stripped = line.lstrip()
        if not in_footer and idx > 4 and _FOOTER_RE.search(stripped):
            in_footer = True

        base_style = "dim" if in_footer else ""
        display = line
        if stripped.startswith("── [") and stripped.endswith("] ──"):
            base_style = f"italic {accent}"
        elif stripped.startswith(">"):
            depth = 0
            pos = 0
            while pos < len(stripped) and stripped[pos] in "> ":
                if stripped[pos] == ">":
                    depth += 1
                pos += 1
            display = ("│ " * max(1, depth)) + stripped[pos:]
            base_style = quote_color
        elif re.match(r"^[-_=─]{8,}$", stripped):
            display = "─" * 56
            base_style = "dim"

        line_matched = False

        if not collapse_links:
            pos = 0
            for m in _URL_RE.finditer(display):
                if m.start() > pos:
                    line_matched |= _append_with_search(out, display[pos:m.start()], base_style, pattern)
                u = _trim_url(m.group(0))
                lstyle = Style(color=link_color, underline=True, link=u if _is_safe_url(u) else None)
                line_matched |= _append_with_search(out, m.group(0), lstyle, pattern)
                pos = m.end()
            if pos < len(display):
                line_matched |= _append_with_search(out, display[pos:], base_style, pattern)
            if line_matched:
                match_lines.append(idx)
            continue

        # Collapse "Label <https://500-char-url>" and bare long URLs into clickable OSC 8 links
        pos = 0
        cursor_tokens: list[tuple[int, int, str, str]] = []
        for m in _ANGLE_LINK_RE.finditer(display):
            lbl = m.group("label").strip()
            url = _trim_url(m.group("url"))
            if _is_safe_url(url):
                cursor_tokens.append((m.start(), m.end(), lbl, url))

        for m in _URL_RE.finditer(display):
            if any(s <= m.start() < e for s, e, _, _ in cursor_tokens):
                continue
            url = _trim_url(m.group(0))
            if not _is_safe_url(url):
                continue
            lbl = _short_url_label(url) if len(url) > 54 else url
            s, e = m.start(), m.end()
            if s > 0 and display[s - 1] == "<" and e < len(display) and display[e] == ">":
                s -= 1
                e += 1
            cursor_tokens.append((s, e, lbl, url))

        cursor_tokens.sort(key=lambda x: x[0])
        for s, e, lbl, url in cursor_tokens:
            if s < pos:
                continue
            if s > pos:
                line_matched |= _append_with_search(out, display[pos:s], base_style, pattern)
            ref, spoof = reg(url, lbl)
            lstyle = Style(color=link_color, underline=True, link=url)
            line_matched |= _append_with_search(out, f"{lbl} ↗", lstyle, pattern)
            if spoof:
                out.append(f" ⚠ {spoof}", style=f"bold {warning_color}")
            out.append(f"[{ref}]", style="dim")
            pos = e
        if pos < len(display):
            line_matched |= _append_with_search(out, display[pos:], base_style, pattern)
        if line_matched:
            match_lines.append(idx)

    blocks: list[RenderableType] = [out]
    if collapse_links and links:
        blocks.append(Text(""))
        blocks.append(Rule(title=f"Links ({len(links)}) — press f<#> to copy or o for all", style="dim"))
        for idx, item in enumerate(links[:20], 1):
            row = Text()
            row.append(f"  [{idx:>2}] ", style=f"bold {accent}")
            shown_lbl = (item.label[:45].rstrip() + "…") if len(item.label) > 46 else item.label
            row.append(shown_lbl, style=Style(color=link_color, underline=True, link=item.url))
            host = _short_url_label(item.url)
            if item.spoof_host:
                row.append(f"  ⚠ {item.spoof_host}", style=f"bold {warning_color}")
            elif host.lower() != item.label.lower():
                row.append(f"  ({host})", style="dim")
            blocks.append(row)

    return RenderedDocument(
        renderable=Group(*blocks),
        plain_text=out.plain,
        links=links,
        mode=mode_name,
        match_lines=match_lines,
    )


def render_message_document(
    msg: MessageDetail,
    *,
    prefer: str = "auto",
    collapse_quotes: bool = False,
    search_query: str = "",
    accent: str = "#ff8700",
    accent2: str = "#5fafff",
    quote_color: str = "#6e7b8b",
    link_color: str = "#87d7af",
    fg: str = "#d8dee9",
    crumb_fg: str = "#0b0f14",
    surface: str = "#161d27",
    warning_color: str = "#ff5f5f",
) -> RenderedDocument:
    """Render a message into a cached, sanitized, readable terminal document."""
    env = msg.envelope
    cache_key = (
        env.account,
        env.mailbox,
        env.id,
        len(msg.text),
        len(msg.html),
        prefer,
        collapse_quotes,
        search_query,
        accent,
        accent2,
    )
    cached = _RENDER_CACHE.get(cache_key)
    if cached is not None:
        return cached

    plain = (msg.text or "").strip()
    html_src = (msg.html or "").strip()

    use_rich = False
    if prefer in ("rich", "html") and html_src:
        use_rich = True
    elif prefer == "auto":
        if html_src and _plain_text_is_messy(plain, html_src):
            use_rich = True
        elif not plain and html_src:
            use_rich = True

    if use_rich:
        builder = _RichHTMLBuilder(
            accent=accent,
            accent2=accent2,
            link_color=link_color,
            quote_color=quote_color,
            fg=fg,
            crumb_fg=crumb_fg,
            surface=surface,
            warning_color=warning_color,
            search_query=search_query,
            collapse_quotes=collapse_quotes,
        )
        doc = builder.build(html_src)
        if len(doc.plain_text) < 20 and len(plain) > 60:
            doc = _render_clean_plain(
                plain,
                collapse_links=True,
                collapse_quotes=collapse_quotes,
                search_query=search_query,
                accent=accent,
                accent2=accent2,
                quote_color=quote_color,
                link_color=link_color,
                warning_color=warning_color,
                mode_name="clean-text",
            )
    elif prefer == "raw-text":
        doc = _render_clean_plain(
            plain or (html_to_text_and_links(html_src)[0] if html_src else "(empty body)"),
            collapse_links=False,
            collapse_quotes=collapse_quotes,
            search_query=search_query,
            accent=accent,
            accent2=accent2,
            quote_color=quote_color,
            link_color=link_color,
            warning_color=warning_color,
            mode_name="raw-text",
        )
    else:
        doc = _render_clean_plain(
            plain or "(empty body)",
            collapse_links=True,
            collapse_quotes=collapse_quotes,
            search_query=search_query,
            accent=accent,
            accent2=accent2,
            quote_color=quote_color,
            link_color=link_color,
            warning_color=warning_color,
            mode_name="clean-text",
        )

    _RENDER_CACHE.put(cache_key, doc)
    return doc


def render_styled_body(
    body: str,
    search_query: str = "",
    accent: str = "#ff8700",
    quote_color: str = "#6e7b8b",
    heading_color: str = "#5fafff",
    link_color: str = "#87d7af",
) -> tuple[Text, list[int]]:
    doc = _render_clean_plain(
        body,
        collapse_links=True,
        search_query=search_query,
        accent=accent,
        accent2=heading_color,
        quote_color=quote_color,
        link_color=link_color,
    )
    first = doc.renderable.renderables[0] if isinstance(doc.renderable, Group) and doc.renderable.renderables else Text(body)
    return (first if isinstance(first, Text) else Text(body)), doc.match_lines


# ---------------------------------------------------------------------------
# Hardened Auth Analyzer, Describe (`d`), Raw Source (`y`)
# ---------------------------------------------------------------------------

def analyze_auth(
    msg: MessageDetail,
    raw_bytes: bytes | None = None,
    trusted_authserv_ids: list[str] | None = None,
) -> AuthResult:
    """Inspect only the topmost Authentication-Results header and verify authserv-id trust."""
    res = AuthResult()
    from_addr = msg.envelope.primary_from.email.lower()
    res.from_addr = from_addr
    if msg.reply_to_addrs:
        rt = msg.reply_to_addrs[0].email.lower()
        res.reply_to_addr = rt
        if rt and from_addr and rt != from_addr:
            from_dom = from_addr.rsplit("@", 1)[-1]
            rt_dom = rt.rsplit("@", 1)[-1]
            if from_dom != rt_dom:
                res.reply_to_mismatch = True

    if raw_bytes:
        try:
            parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            # Only inspect the TOPMOST Authentication-Results header (added by our receiving MX),
            # never lower headers that a remote sender could forge.
            auth_headers = parsed.get_all("Authentication-Results") or []
            trusted_set = {t.lower().strip() for t in (trusted_authserv_ids or []) if t.strip()}
            if auth_headers:
                top_hdr = sanitize_terminal_text(str(auth_headers[0]), keep_newlines=False)
                res.raw_auth_headers.append(top_hdr)
                authserv = top_hdr.split(";", 1)[0].strip().split()[0].lower() if ";" in top_hdr else ""
                res.authserv_id = authserv
                res.trusted_auth = bool(trusted_set and authserv in trusted_set)
                for m in _AUTH_TOKEN_RE.finditer(top_hdr):
                    mech = m.group(1).lower()
                    val = m.group(2).lower()
                    if mech == "spf" and res.spf is None:
                        res.spf = val
                    elif mech == "dkim" and res.dkim is None:
                        res.dkim = val
                    elif mech == "dmarc" and res.dmarc is None:
                        res.dmarc = val
        except Exception:
            pass
    return res


def _format_header_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, dict) and ("email" in item or "name" in item):
                name = sanitize_terminal_text(str(item.get("name") or ""), keep_newlines=False)
                addr = sanitize_terminal_text(str(item.get("email") or ""), keep_newlines=False)
                parts.append(f"{name} <{addr}>" if name else addr)
            else:
                parts.append(sanitize_terminal_text(str(item), keep_newlines=False))
        return ", ".join(p for p in parts if p)
    if isinstance(val, dict):
        non_empty = {k: v for k, v in val.items() if v}
        return sanitize_terminal_text(str(non_empty), keep_newlines=False) if non_empty else ""
    return sanitize_terminal_text(str(val), keep_newlines=False)


def render_describe(
    msg: MessageDetail,
    auth: AuthResult | None = None,
    raw_bytes: bytes | None = None,
    trusted_authserv_ids: list[str] | None = None,
    accent: str = "#ff8700",
    key_color: str = "#5fafff",
) -> Text:
    """Render a k9s-style `describe` inspection document for a message."""
    env = msg.envelope
    out = Text()

    def section(title: str) -> None:
        if out.plain:
            out.append("\n")
        out.append(f"{title}\n", style=f"bold {accent}")
        out.append("─" * 64 + "\n", style="dim")

    def kv(k: str, v: str, v_style: str = "") -> None:
        if not v:
            return
        out.append(f"  {k:<18}", style=f"bold {key_color}")
        out.append(f"{sanitize_terminal_text(v, keep_newlines=False)}\n", style=v_style)

    section("Envelope")
    kv("Account:", f"{env.account}@")
    kv("Mailbox:", env.mailbox)
    kv("UID / ID:", env.id)
    kv("Subject:", env.subject or "(no subject)", "bold")
    kv("From:", ", ".join(a.full for a in env.from_addrs) or "(unknown)")
    kv("To:", ", ".join(a.full for a in env.to_addrs) or "(none)")
    if msg.cc_addrs:
        kv("Cc:", ", ".join(a.full for a in msg.cc_addrs))
    if msg.reply_to_addrs:
        kv("Reply-To:", ", ".join(a.full for a in msg.reply_to_addrs))
    kv("Date:", f"{format_date_full(env.date)} ({format_age(env.date)} ago)")
    kv("Size:", f"{format_size(env.size)} ({env.size:,} bytes)" if env.size is not None else "-")
    flag_names = [sanitize_terminal_text(str(f.get("iana") or f.get("raw") or ""), keep_newlines=False) for f in env.flags]
    kv("Flags:", ", ".join(x for x in flag_names if x) or "(none)")

    section("Security & Authentication")
    if auth is None:
        auth = analyze_auth(msg, raw_bytes, trusted_authserv_ids=trusted_authserv_ids)

    if auth.authserv_id:
        trust_note = "trusted" if auth.trusted_auth else "unverified MX (add to trusted_authserv_ids in config.json)"
        kv("Authserv-ID:", f"{auth.authserv_id} ({trust_note})", "#87d787" if auth.trusted_auth else "dim")

    def auth_badge(label: str, val: str | None) -> None:
        out.append(f"  {label:<18}", style=f"bold {key_color}")
        if not val:
            out.append("unknown\n", style="dim")
        elif val == "pass":
            if auth.trusted_auth:
                out.append("PASS (trusted)\n", style="bold #87d787")
            else:
                out.append("pass (unverified header)\n", style="bold #d7af5f")
        elif val in {"none", "neutral", "softfail"}:
            out.append(f"{val.upper()}\n", style="bold #d7af5f")
        else:
            out.append(f"FAIL ({val})\n", style="bold #ff5f5f")

    auth_badge("SPF:", auth.spf)
    auth_badge("DKIM:", auth.dkim)
    auth_badge("DMARC:", auth.dmarc)
    if auth.reply_to_mismatch:
        kv(
            "Warning:",
            f"Reply-To domain differs from From ({auth.reply_to_addr} vs {auth.from_addr})",
            "bold #ff5f5f",
        )
    else:
        kv("Reply-To Check:", "aligned", "#87d787")

    section("Threading & List Headers")
    kv("Message-ID:", env.message_id)
    if env.in_reply_to:
        kv("In-Reply-To:", ", ".join(env.in_reply_to))
    refs = msg.headers.get("references") or []
    if refs:
        kv("References:", ", ".join(str(r) for r in refs[:6]) + (f" (+{len(refs)-6} more)" if len(refs) > 6 else ""))
    for hk, label in (
        ("listId", "List-ID:"),
        ("listUnsubscribe", "List-Unsubscribe:"),
        ("precedence", "Precedence:"),
        ("autoSubmitted", "Auto-Submitted:"),
    ):
        val = _format_header_val(msg.headers.get(hk))
        if val:
            kv(label, val)

    section(f"MIME Parts ({len(msg.parts)})")
    if not msg.parts:
        out.append("  (no leaf parts reported)\n", style="dim")
    for p in msg.parts:
        role_color = {"attachment": "#ffaf00", "inline": "#5fd7d7", "body": "#87d787"}.get(p.role, "dim")
        out.append(f"  [{p.id}] ", style="dim")
        out.append(f"{p.role:<10} ", style=f"bold {role_color}")
        out.append(f"{p.mime:<28} ", style="")
        out.append(f"{format_size(p.size):>6} ", style="dim")
        if p.filename:
            out.append(f" {p.filename}", style="bold")
        if p.charset:
            out.append(f" ({p.charset})", style="dim")
        out.append("\n")

    if raw_bytes:
        try:
            parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            received = parsed.get_all("Received") or []
            if received:
                section(f"Delivery Hops ({len(received)})")
                for i, hop in enumerate(received[:8], 1):
                    compact = sanitize_terminal_text(re.sub(r"\s+", " ", str(hop)).strip(), keep_newlines=False)
                    out.append(f"  {i}. ", style=f"bold {key_color}")
                    out.append(f"{compact[:140]}\n", style="dim")
        except Exception:
            pass

    return out


def render_raw_source(
    raw_bytes: bytes,
    search_query: str = "",
    key_color: str = "#5fafff",
    max_lines: int = 4000,
) -> tuple[Text, list[int]]:
    """Render sanitized raw RFC 5322 bytes, collapsing large base64 payloads to keep UI snappy."""
    decoded = sanitize_terminal_text(raw_bytes.decode("utf-8", errors="replace"), keep_newlines=True)
    raw_lines = decoded.splitlines()

    # Collapse contiguous base64 payload runs (>20 lines) so 5 MB attachments render in milliseconds
    display_lines: list[tuple[int | None, str]] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        if _BASE64_LINE_RE.match(raw_lines[i]):
            j = i
            while j < n and _BASE64_LINE_RE.match(raw_lines[j]):
                j += 1
            run = j - i
            if run >= 20:
                display_lines.append((i + 1, raw_lines[i]))
                display_lines.append((None, f"── [base64 payload collapsed: {run - 2:,} lines — press e to export full .eml] ──"))
                display_lines.append((j, raw_lines[j - 1]))
                i = j
                continue
        display_lines.append((i + 1, raw_lines[i]))
        i += 1
        if len(display_lines) >= max_lines:
            rem = n - i
            if rem > 0:
                display_lines.append((None, f"── [truncated {rem:,} remaining lines — press e to export full .eml] ──"))
            break

    out = Text()
    match_lines: list[int] = []
    pattern = re.compile(re.escape(search_query), re.IGNORECASE) if search_query else None
    in_headers = True
    width = max(3, len(str(n)))

    for out_idx, (orig_no, line) in enumerate(display_lines):
        if out_idx > 0:
            out.append("\n")
        if in_headers and orig_no is not None and line == "":
            in_headers = False

        if orig_no is None:
            out.append(f"{'···':>{width}} │ ", style="dim")
            out.append(line, style="italic #ff8700")
            continue

        out.append(f"{orig_no:>{width}} │ ", style="dim")

        if pattern and pattern.search(line):
            match_lines.append(out_idx)
            pos = 0
            for m in pattern.finditer(line):
                if m.start() > pos:
                    out.append(line[pos:m.start()])
                out.append(line[m.start():m.end()], style="bold #0b0f14 on #ffaf00")
                pos = m.end()
            if pos < len(line):
                out.append(line[pos:])
        elif in_headers and ":" in line and not line[0].isspace():
            k, v = line.split(":", 1)
            out.append(k, style=f"bold {key_color}")
            out.append(":", style="dim")
            out.append(v)
        elif in_headers:
            out.append(line, style="dim")
        else:
            out.append(line)

    return out, match_lines


def safe_markup(text: str) -> str:
    """Sanitize and escape ALL brackets safely for Textual/Rich markup."""
    cleaned = clean_invisible(sanitize_terminal_text(text or "", keep_newlines=False))
    return cleaned.replace("\\", "\\\\").replace("[", "\\[")
