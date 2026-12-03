"""k9s-inspired color skins, validated user configuration, and saved views (~/.config/m9s/views.toml)."""
from __future__ import annotations

import json
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from textual.theme import Theme


CONFIG_DIR = Path.home() / ".config" / "m9s"
CONFIG_PATH = CONFIG_DIR / "config.json"
VIEWS_PATH = CONFIG_DIR / "views.toml"


@dataclass(frozen=True)
class Skin:
    name: str
    bg: str
    surface: str
    panel: str
    border: str
    accent: str
    accent2: str
    search: str
    fg: str
    muted: str
    cursor_bg: str
    unread: str
    flagged: str
    success: str
    warning: str
    error: str
    crumb_fg: str
    quote: str
    link: str

    def to_textual_theme(self) -> Theme:
        return Theme(
            name=f"m9s-{self.name}",
            primary=self.accent,
            secondary=self.accent2,
            accent=self.search,
            foreground=self.fg,
            background=self.bg,
            surface=self.surface,
            panel=self.panel,
            warning=self.warning,
            error=self.error,
            success=self.success,
            dark=True,
            variables={
                "border-color": self.border,
                "cursor-bg": self.cursor_bg,
                "muted-fg": self.muted,
                "crumb-fg": self.crumb_fg,
            },
        )


SKINS: dict[str, Skin] = {
    "k9s": Skin(
        name="k9s",
        bg="#0b0f14",
        surface="#11161d",
        panel="#161d27",
        border="#303846",
        accent="#ff8700",
        accent2="#5fafff",
        search="#af87ff",
        fg="#d8dee9",
        muted="#6e7b8b",
        cursor_bg="#264f78",
        unread="#ff5f5f",
        flagged="#ffcf54",
        success="#87d787",
        warning="#d7af5f",
        error="#ff5f5f",
        crumb_fg="#0b0f14",
        quote="#6e7b8b",
        link="#87d7af",
    ),
    "dracula": Skin(
        name="dracula",
        bg="#1e1f29",
        surface="#282a36",
        panel="#313442",
        border="#44475a",
        accent="#ffb86c",
        accent2="#8be9fd",
        search="#bd93f9",
        fg="#f8f8f2",
        muted="#6272a4",
        cursor_bg="#44475a",
        unread="#ff5555",
        flagged="#f1fa8c",
        success="#50fa7b",
        warning="#ffb86c",
        error="#ff5555",
        crumb_fg="#1e1f29",
        quote="#6272a4",
        link="#8be9fd",
    ),
    "catppuccin": Skin(
        name="catppuccin",
        bg="#181825",
        surface="#1e1e2e",
        panel="#252538",
        border="#45475a",
        accent="#fab387",
        accent2="#89b4fa",
        search="#cba6f7",
        fg="#cdd6f4",
        muted="#7f849c",
        cursor_bg="#313244",
        unread="#f38ba8",
        flagged="#f9e2af",
        success="#a6e3a1",
        warning="#fab387",
        error="#f38ba8",
        crumb_fg="#181825",
        quote="#7f849c",
        link="#94e2d5",
    ),
    "nord": Skin(
        name="nord",
        bg="#242933",
        surface="#2e3440",
        panel="#3b4252",
        border="#4c566a",
        accent="#88c0d0",
        accent2="#81a1c1",
        search="#b48ead",
        fg="#eceff4",
        muted="#7b88a1",
        cursor_bg="#434c5e",
        unread="#bf616a",
        flagged="#ebcb8b",
        success="#a3be8c",
        warning="#d08770",
        error="#bf616a",
        crumb_fg="#242933",
        quote="#7b88a1",
        link="#8fbcbb",
    ),
    "tokyo-night": Skin(
        name="tokyo-night",
        bg="#16161e",
        surface="#1a1b26",
        panel="#24283b",
        border="#3b4261",
        accent="#ff9e64",
        accent2="#7aa2f7",
        search="#bb9af7",
        fg="#c0caf5",
        muted="#565f89",
        cursor_bg="#2e3c64",
        unread="#f7768e",
        flagged="#e0af68",
        success="#9ece6a",
        warning="#e0af68",
        error="#f7768e",
        crumb_fg="#16161e",
        quote="#565f89",
        link="#73daca",
    ),
    "gruvbox": Skin(
        name="gruvbox",
        bg="#1d2021",
        surface="#282828",
        panel="#32302f",
        border="#504945",
        accent="#fe8019",
        accent2="#83a598",
        search="#d3869b",
        fg="#ebdbb2",
        muted="#928374",
        cursor_bg="#3c3836",
        unread="#fb4934",
        flagged="#fabd2f",
        success="#b8bb26",
        warning="#fabd2f",
        error="#fb4934",
        crumb_fg="#1d2021",
        quote="#928374",
        link="#8ec07c",
    ),
}


def get_skin(name: str) -> Skin:
    return SKINS.get((name or "").lower(), SKINS["k9s"])


def _as_int(val: Any, default: int, *, low: int = 0, high: int = 86400) -> int:
    try:
        iv = int(val)
        return max(low, min(high, iv))
    except (TypeError, ValueError):
        return default


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.lower() in ("1", "true", "yes", "on")
    return default


@dataclass(frozen=True)
class SavedView:
    name: str
    context: str = "all"
    mailbox: str = "Inbox"
    filter: str = ""
    search: str = ""
    sort: str = "date"
    threaded: bool | None = None
    unread_only: bool = False
    description: str = ""


def load_saved_views(path: Path = VIEWS_PATH) -> dict[str, SavedView]:
    if not path.exists():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    views: dict[str, SavedView] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        key = str(name).strip().lower()
        if not key:
            continue
        views[key] = SavedView(
            name=key,
            context=str(spec.get("context") or "all"),
            mailbox=str(spec.get("mailbox") or "Inbox"),
            filter=str(spec.get("filter") or ""),
            search=str(spec.get("search") or ""),
            sort=str(spec.get("sort") or "date"),
            threaded=spec.get("threaded") if isinstance(spec.get("threaded"), bool) else None,
            unread_only=bool(spec.get("unread_only", False)),
            description=str(spec.get("description") or f"Saved view :{key}"),
        )
    return views


@dataclass
class UserConfig:
    skin: str = "k9s"
    threaded: bool = False
    preview_mode: str = "off"  # "off" | "bottom" | "right"
    collapse_quotes: bool = False
    page_size: int = 60
    refresh_seconds: int = 90
    rw_idle_relock_minutes: int = 15
    download_dir: str = str(Path.home() / "Downloads" / "m9s")
    account_order: list[str] = field(default_factory=list)
    account_colors: dict[str, str] = field(default_factory=dict)
    trusted_authserv_ids: list[str] = field(default_factory=list)
    persist: bool = True

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "UserConfig":
        if not path.exists():
            return cls()
        try:
            data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return cls()
            skin = str(data.get("skin") or "k9s").lower()
            if skin not in SKINS:
                skin = "k9s"
            pm = str(data.get("preview_mode") or "off").lower()
            if pm not in ("off", "bottom", "right"):
                pm = "off"
            order = data.get("account_order")
            order_list = [str(x) for x in order] if isinstance(order, list) else []
            colors = data.get("account_colors")
            colors_map = {str(k): str(v) for k, v in colors.items()} if isinstance(colors, dict) else {}
            trusted = data.get("trusted_authserv_ids")
            trusted_list = [str(x).lower() for x in trusted] if isinstance(trusted, list) else []
            return cls(
                skin=skin,
                threaded=_as_bool(data.get("threaded"), False),
                preview_mode=pm,
                collapse_quotes=_as_bool(data.get("collapse_quotes"), False),
                page_size=_as_int(data.get("page_size"), 60, low=10, high=500),
                refresh_seconds=_as_int(data.get("refresh_seconds"), 90, low=0, high=3600),
                rw_idle_relock_minutes=_as_int(data.get("rw_idle_relock_minutes"), 15, low=0, high=1440),
                download_dir=str(data.get("download_dir") or str(Path.home() / "Downloads" / "m9s")),
                account_order=order_list,
                account_colors=colors_map,
                trusted_authserv_ids=trusted_list,
            )
        except Exception:
            return cls()

    def save(self, path: Path = CONFIG_PATH) -> None:
        if not self.persist:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {k: v for k, v in asdict(self).items() if k != "persist"}
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass
