"""Data models, terminal sanitization, flag helpers, formatting utilities, and conversation threading."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


ACCOUNT_PALETTE = ["#5fafff", "#d7af5f", "#87d787", "#af87ff", "#5fd7d7", "#ff87af"]
DEFAULT_MAILBOXES = ["Inbox", "Sent", "Drafts", "Junk", "Trash"]

_RE_PREFIX = re.compile(r"^(?:\s*(?:re|fwd|fw|aw|sv|vs)\s*(?:\[\d+\])?\s*:\s*)+", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")

# Strip full ANSI/OSC/DCS/CSI terminal escape sequences, C0/C1 controls, and Unicode bidi overrides.
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DCS_RE = re.compile(r"\x1b[PX^_][^\x1b]*(?:\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")
_CTRL_KEEP_NL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_CTRL_ALL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")


def sanitize_terminal_text(text: str | None, *, keep_newlines: bool = True) -> str:
    """Strip terminal escape sequences, control characters, and bidi overrides."""
    if not text:
        return ""
    s = str(text)
    if "\x1b" in s:
        s = _OSC_RE.sub("", s)
        s = _DCS_RE.sub("", s)
        s = _CSI_RE.sub("", s)
        s = _ESC_OTHER_RE.sub("", s)
        s = s.replace("\x1b", "")
    s = _BIDI_RE.sub("", s)
    if keep_newlines:
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        s = _CTRL_KEEP_NL_RE.sub("", s)
    else:
        s = _CTRL_ALL_RE.sub(" ", s)
    return s


def has_control_chars(text: str) -> bool:
    return bool(_CTRL_ALL_RE.search(text or "") or _BIDI_RE.search(text or ""))


def account_color(name: str, index: int = 0, overrides: dict[str, str] | None = None) -> str:
    if overrides and name in overrides:
        return overrides[name]
    return ACCOUNT_PALETTE[index % len(ACCOUNT_PALETTE)]


def account_label(name: str) -> str:
    return f"{name}@"


def has_reply_prefix(subject: str) -> bool:
    return bool(_RE_PREFIX.match((subject or "").strip()))


def normalize_subject(subject: str) -> str:
    s = _RE_PREFIX.sub("", (subject or "").strip())
    s = _SPACE_RE.sub(" ", s).strip().lower()
    return s


def parse_iso_date(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def format_age(iso: str | None, now: datetime | None = None) -> str:
    d = parse_iso_date(iso)
    if d is None:
        return "?"
    ref = now or datetime.now(timezone.utc)
    s = (ref - d).total_seconds()
    if s < 0:
        return "now"
    for unit, n in (("y", 31536000), ("mo", 2592000), ("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit}"
    return f"{int(max(s, 0))}s"


def format_date_short(iso: str | None) -> str:
    d = parse_iso_date(iso)
    if d is None:
        return "?"
    local = d.astimezone()
    now = datetime.now().astimezone()
    if local.date() == now.date():
        return local.strftime("%H:%M")
    if local.year == now.year:
        return local.strftime("%b %d %H:%M")
    return local.strftime("%Y-%m-%d")


def format_date_full(iso: str | None) -> str:
    d = parse_iso_date(iso)
    if d is None:
        return sanitize_terminal_text(iso or "?", keep_newlines=False)
    return d.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def format_size(size: int | None) -> str:
    if size is None or size < 0:
        return "-"
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        v = size / 1024.0
        return f"{v:.0f}K" if v >= 10 else f"{v:.1f}K"
    v = size / (1024.0 * 1024.0)
    return f"{v:.0f}M" if v >= 10 else f"{v:.1f}M"


@dataclass(frozen=True)
class Address:
    name: str | None = None
    email: str = ""

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None) -> "Address":
        if not isinstance(raw, dict):
            return cls()
        nm = sanitize_terminal_text(raw.get("name") or "", keep_newlines=False).strip() or None
        em = sanitize_terminal_text(raw.get("email") or "", keep_newlines=False).strip()
        return cls(name=nm, email=em)

    @property
    def display(self) -> str:
        return self.name or self.email or ""

    @property
    def full(self) -> str:
        if self.name and self.email:
            return f"{self.name} <{self.email}>"
        return self.email or self.name or ""

    @property
    def domain(self) -> str:
        if "@" in self.email:
            return self.email.rsplit("@", 1)[1].lower()
        return ""


@dataclass
class AccountInfo:
    name: str
    default: bool = False
    backends: list[str] = field(default_factory=list)
    color: str = "#5fafff"


@dataclass
class MailboxInfo:
    id: str
    name: str
    role: str | None = None
    total: int | None = None
    unread: int | None = None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "MailboxInfo":
        mid = sanitize_terminal_text(raw.get("id") or raw.get("name") or "", keep_newlines=False)
        mname = sanitize_terminal_text(raw.get("name") or raw.get("id") or "", keep_newlines=False)
        role = sanitize_terminal_text(raw.get("role") or "", keep_newlines=False).lower() or None
        return cls(
            id=mid,
            name=mname,
            role=role,
            total=raw.get("total") if isinstance(raw.get("total"), int) else None,
            unread=raw.get("unread") if isinstance(raw.get("unread"), int) else None,
        )


@dataclass
class Envelope:
    account: str
    mailbox: str
    id: str
    message_id: str
    in_reply_to: list[str]
    flags: list[dict[str, Any]]
    subject: str
    from_addrs: list[Address]
    to_addrs: list[Address]
    date: str
    size: int | None
    has_attachment_hint: bool | None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_raw(cls, account: str, mailbox: str, raw: dict[str, Any]) -> "Envelope":
        return cls(
            account=sanitize_terminal_text(account, keep_newlines=False),
            mailbox=sanitize_terminal_text(mailbox, keep_newlines=False),
            id=sanitize_terminal_text(str(raw.get("id", "")), keep_newlines=False),
            message_id=sanitize_terminal_text(str(raw.get("messageId") or ""), keep_newlines=False),
            in_reply_to=[
                sanitize_terminal_text(str(x), keep_newlines=False)
                for x in (raw.get("inReplyTo") or [])
                if x
            ],
            flags=list(raw.get("flags") or []),
            subject=sanitize_terminal_text(str(raw.get("subject") or ""), keep_newlines=False),
            from_addrs=[Address.from_raw(a) for a in (raw.get("from") or [])],
            to_addrs=[Address.from_raw(a) for a in (raw.get("to") or [])],
            date=sanitize_terminal_text(str(raw.get("date") or ""), keep_newlines=False),
            size=raw.get("size") if isinstance(raw.get("size"), int) else None,
            has_attachment_hint=raw.get("hasAttachment"),
            raw=raw,
        )

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.account, self.mailbox, self.id)

    def _has_iana(self, name: str) -> bool:
        return any((f.get("iana") or "").lower() == name for f in self.flags)

    def _has_raw_flag(self, name: str) -> bool:
        low = name.lower()
        return any((f.get("raw") or "").lower() == low for f in self.flags)

    @property
    def is_seen(self) -> bool:
        return self._has_iana("seen") or self._has_raw_flag("\\seen")

    @property
    def is_unread(self) -> bool:
        return not self.is_seen

    @property
    def is_flagged(self) -> bool:
        return self._has_iana("flagged") or self._has_raw_flag("\\flagged")

    @property
    def is_answered(self) -> bool:
        return self._has_iana("answered") or self._has_raw_flag("\\answered")

    @property
    def is_draft(self) -> bool:
        return self._has_iana("draft") or self._has_raw_flag("\\draft")

    @property
    def is_junk(self) -> bool:
        return self._has_iana("junk") or self._has_raw_flag("$junk") or self._has_raw_flag("junk")

    @property
    def has_attachment(self) -> bool:
        if self.has_attachment_hint is True:
            return True
        if self._has_raw_flag("$hasattachment"):
            return True
        return False

    @property
    def primary_from(self) -> Address:
        return self.from_addrs[0] if self.from_addrs else Address()

    @property
    def primary_to(self) -> Address:
        return self.to_addrs[0] if self.to_addrs else Address()

    @property
    def timestamp(self) -> float:
        d = parse_iso_date(self.date)
        return d.timestamp() if d else 0.0

    @property
    def normalized_subject(self) -> str:
        return normalize_subject(self.subject)

    def set_flag_local(self, flag: str, enabled: bool) -> None:
        """Update local flag state after confirmed backend write."""
        flag_low = flag.lower()
        raw_map = {
            "seen": "\\Seen",
            "flagged": "\\Flagged",
            "answered": "\\Answered",
            "draft": "\\Draft",
            "junk": "$Junk",
            "important": "$Important",
        }
        raw_name = raw_map.get(flag_low, flag)
        filtered = [
            f for f in self.flags
            if (f.get("iana") or "").lower() != flag_low
            and (f.get("raw") or "").lower() != raw_name.lower()
        ]
        if enabled:
            filtered.append({"raw": raw_name, "iana": flag_low})
        self.flags = filtered
        if isinstance(self.raw, dict):
            self.raw = {**self.raw, "flags": list(filtered)}


@dataclass
class ThreadGroup:
    thread_id: str
    messages: list[Envelope]  # sorted oldest -> newest

    @property
    def latest(self) -> Envelope:
        return self.messages[-1]

    @property
    def count(self) -> int:
        return len(self.messages)

    @property
    def unread_count(self) -> int:
        return sum(1 for m in self.messages if m.is_unread)

    @property
    def is_unread(self) -> bool:
        return any(m.is_unread for m in self.messages)

    @property
    def is_flagged(self) -> bool:
        return any(m.is_flagged for m in self.messages)

    @property
    def is_answered(self) -> bool:
        return any(m.is_answered for m in self.messages)

    @property
    def has_attachment(self) -> bool:
        return any(m.has_attachment for m in self.messages)

    @property
    def total_size(self) -> int:
        return sum(m.size or 0 for m in self.messages)

    @property
    def participants(self) -> list[str]:
        seen: list[str] = []
        for m in self.messages:
            who = m.primary_from.display
            if who and who not in seen:
                seen.append(who)
        return seen


def build_threads(envelopes: list[Envelope]) -> list[ThreadGroup]:
    """Group envelopes into conversation threads via Message-ID/In-Reply-To + strict reply subject fallback.

    To avoid merging unrelated transactional mail ("Your receipt", daily alerts),
    subject-based fallback only merges when the newer message has an explicit reply/forward
    prefix (Re:/Fwd:) or an unresolved In-Reply-To header, within 30 days of the root.
    """
    if not envelopes:
        return []

    n = len(envelopes)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    mid_to_idx: dict[str, int] = {}
    for i, env in enumerate(envelopes):
        mid = env.message_id.strip("<> ").lower()
        if mid:
            mid_to_idx[mid] = i

    resolved_reply: set[int] = set()
    for i, env in enumerate(envelopes):
        for ref in env.in_reply_to:
            clean = ref.strip("<> ").lower()
            if clean in mid_to_idx:
                union(i, mid_to_idx[clean])
                resolved_reply.add(i)

    subj_groups: dict[tuple[str, str], list[int]] = {}
    for i, env in enumerate(envelopes):
        ns = env.normalized_subject
        if ns and len(ns) >= 3:
            subj_groups.setdefault((env.account, ns), []).append(i)

    window_secs = 30 * 86400
    for indices in subj_groups.values():
        if len(indices) < 2:
            continue
        indices.sort(key=lambda idx: envelopes[idx].timestamp)
        anchor_idx = indices[0]
        anchor_ts = envelopes[anchor_idx].timestamp
        for curr_i in indices[1:]:
            curr_env = envelopes[curr_i]
            is_reply_candidate = has_reply_prefix(curr_env.subject) or (
                bool(curr_env.in_reply_to) and curr_i not in resolved_reply
            )
            if is_reply_candidate and abs(curr_env.timestamp - anchor_ts) <= window_secs:
                union(anchor_idx, curr_i)
            elif not is_reply_candidate:
                anchor_idx = curr_i
                anchor_ts = curr_env.timestamp

    buckets: dict[int, list[Envelope]] = {}
    for i, env in enumerate(envelopes):
        buckets.setdefault(find(i), []).append(env)

    groups: list[ThreadGroup] = []
    for msgs in buckets.values():
        msgs.sort(key=lambda m: (m.timestamp, m.id))
        tid = msgs[-1].message_id or f"{msgs[-1].account}:{msgs[-1].mailbox}:{msgs[-1].id}"
        groups.append(ThreadGroup(thread_id=tid, messages=msgs))

    groups.sort(key=lambda g: g.latest.timestamp, reverse=True)
    return groups


@dataclass
class MessagePart:
    id: str
    role: str
    mime: str
    filename: str | None
    size: int | None
    content_id: str | None = None
    charset: str | None = None

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "MessagePart":
        fname = raw.get("filename") or raw.get("fileName")
        return cls(
            id=sanitize_terminal_text(str(raw.get("id") or ""), keep_newlines=False),
            role=sanitize_terminal_text(str(raw.get("role") or ""), keep_newlines=False),
            mime=sanitize_terminal_text(str(raw.get("mime") or raw.get("type") or "application/octet-stream"), keep_newlines=False),
            filename=sanitize_terminal_text(str(fname), keep_newlines=False) if fname else None,
            size=raw.get("size") if isinstance(raw.get("size"), int) else None,
            content_id=sanitize_terminal_text(str(raw.get("contentId")), keep_newlines=False) if raw.get("contentId") else None,
            charset=sanitize_terminal_text(str(raw.get("charset")), keep_newlines=False) if raw.get("charset") else None,
        )


@dataclass
class LinkItem:
    url: str
    label: str = ""
    is_unsubscribe: bool = False
    spoof_host: str = ""


@dataclass
class AuthResult:
    spf: str | None = None
    dkim: str | None = None
    dmarc: str | None = None
    authserv_id: str = ""
    trusted_auth: bool = False
    reply_to_mismatch: bool = False
    reply_to_addr: str = ""
    from_addr: str = ""
    raw_auth_headers: list[str] = field(default_factory=list)


@dataclass
class MessageDetail:
    envelope: Envelope
    headers: dict[str, Any]
    text: str
    html: str
    parts: list[MessagePart]
    raw_json: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def from_raw(cls, account: str, mailbox: str, raw: dict[str, Any]) -> "MessageDetail":
        env = Envelope.from_raw(account, mailbox, raw)
        parts = [MessagePart.from_raw(p) for p in (raw.get("parts") or [])]
        return cls(
            envelope=env,
            headers=raw.get("headers") if isinstance(raw.get("headers"), dict) else {},
            text=sanitize_terminal_text(str(raw.get("text") or ""), keep_newlines=True),
            html=str(raw.get("html") or ""),
            parts=parts,
            raw_json=raw,
        )

    @property
    def attachments(self) -> list[MessagePart]:
        return [p for p in self.parts if p.role == "attachment"]

    @property
    def inline_parts(self) -> list[MessagePart]:
        return [p for p in self.parts if p.role == "inline"]

    @property
    def cc_addrs(self) -> list[Address]:
        return [Address.from_raw(a) for a in (self.headers.get("cc") or [])]

    @property
    def reply_to_addrs(self) -> list[Address]:
        return [Address.from_raw(a) for a in (self.headers.get("replyTo") or [])]
