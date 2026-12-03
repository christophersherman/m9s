"""k9s-grade local filter engine and :command registry with autocomplete."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone

from .models import Envelope, ThreadGroup, parse_iso_date


_SIZE_RE = re.compile(r"^([<>]=?|=)?(\d+(?:\.\d+)?)([kmg]?b?)?$", re.IGNORECASE)
_AGE_RE = re.compile(r"^([<>]=?|=)?(\d+(?:\.\d+)?)([smhdwy])$", re.IGNORECASE)


def _parse_size_bytes(expr: str) -> tuple[str, float] | None:
    m = _SIZE_RE.match(expr.strip())
    if not m:
        return None
    op = m.group(1) or ">="
    val = float(m.group(2))
    unit = (m.group(3) or "b").lower().rstrip("b")
    mult = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}.get(unit, 1)
    return op, val * mult


def _parse_age_seconds(expr: str) -> tuple[str, float] | None:
    m = _AGE_RE.match(expr.strip())
    if not m:
        return None
    op = m.group(1) or "<="
    val = float(m.group(2))
    unit = m.group(3).lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}[unit]
    return op, val * mult


def _compare(actual: float, op: str, target: float) -> bool:
    if op == ">":
        return actual > target
    if op == ">=":
        return actual >= target
    if op == "<":
        return actual < target
    if op == "<=":
        return actual <= target
    return abs(actual - target) < 1e-6


_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|\S+')


def _tokenize(query: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(query):
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'"):
            tokens.append(raw[1:-1])
        else:
            tokens.append(raw)
    return tokens


def match_envelope(env: Envelope, query: str, now: datetime | None = None) -> bool:
    """Evaluate a rich k9s local filter query against an Envelope.

    Supported syntax:
      - bare words / "quoted phrases" (match account, from, to, subject)
      - -term or !term (negation, including -from:foo, -is:read)
      - from:<val>, to:<val>, acct:<val> (or a:), subj:<val> (or s:)
      - is:unread | is:read | is:flagged | is:star | is:answered | is:draft
      - has:att | has:attachment
      - size:>50k | size:<10k
      - age:<24h | age:>7d
      - ~regex (regex against from + to + subject)
    """
    q = (query or "").strip()
    if not q:
        return True

    ref = now or datetime.now(timezone.utc)
    from_hay = " ".join(f"{a.name or ''} {a.email}" for a in env.from_addrs).lower()
    to_hay = " ".join(f"{a.name or ''} {a.email}" for a in env.to_addrs).lower()
    subj_hay = (env.subject or "").lower()
    acct_hay = env.account.lower()
    full_hay = f"{acct_hay} {from_hay} {to_hay} {subj_hay}"

    for raw_tok in _tokenize(q):
        neg = False
        tok = raw_tok
        if len(tok) > 1 and tok[0] in ("-", "!"):
            neg = True
            tok = tok[1:]

        matched = True
        low = tok.lower()

        if tok.startswith("~") and len(tok) > 1:
            try:
                matched = bool(re.search(tok[1:], full_hay, re.IGNORECASE))
            except re.error:
                matched = tok[1:].lower() in full_hay
        elif ":" in low:
            field, val = low.split(":", 1)
            if field in ("from", "f"):
                matched = val in from_hay
            elif field in ("to", "t"):
                matched = val in to_hay
            elif field in ("acct", "account", "a"):
                matched = val in acct_hay
            elif field in ("subj", "subject", "s"):
                matched = val in subj_hay
            elif field == "is":
                if val in ("unread", "unseen", "u"):
                    matched = env.is_unread
                elif val in ("read", "seen"):
                    matched = env.is_seen
                elif val in ("flagged", "star", "starred"):
                    matched = env.is_flagged
                elif val in ("answered", "replied"):
                    matched = env.is_answered
                elif val == "draft":
                    matched = env.is_draft
                else:
                    matched = val in full_hay
            elif field == "has":
                if val in ("att", "attachment", "attachments"):
                    matched = env.has_attachment
                else:
                    matched = val in full_hay
            elif field == "size":
                parsed = _parse_size_bytes(val)
                if parsed and env.size is not None:
                    matched = _compare(float(env.size), parsed[0], parsed[1])
                elif parsed:
                    matched = False
                else:
                    matched = low in full_hay
            elif field == "age":
                parsed = _parse_age_seconds(val)
                d = parse_iso_date(env.date)
                if parsed and d is not None:
                    age_s = max(0.0, (ref - d).total_seconds())
                    matched = _compare(age_s, parsed[0], parsed[1])
                elif parsed:
                    matched = False
                else:
                    matched = low in full_hay
            else:
                matched = low in full_hay
        else:
            matched = low in full_hay

        if neg:
            matched = not matched
        if not matched:
            return False

    return True


def match_thread(thread: ThreadGroup, query: str, now: datetime | None = None) -> bool:
    if not (query or "").strip():
        return True
    return any(match_envelope(m, query, now=now) for m in thread.messages)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    aliases: tuple[str, ...]
    description: str
    usage: str = ""


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("inbox", ("in",), "Switch to Inbox mailbox"),
    CommandSpec("sent", ("st",), "Switch to Sent mailbox"),
    CommandSpec("drafts", ("dr",), "Switch to Drafts mailbox"),
    CommandSpec("junk", ("jk",), "Switch to Junk mailbox"),
    CommandSpec("trash", ("tr",), "Switch to Trash mailbox"),
    CommandSpec("spam", ("sp",), "Switch to Spam/Junk mailbox"),
    CommandSpec("mailboxes", ("mb", "folders"), "Open Mailboxes resource view", ":mb [name]"),
    CommandSpec("accounts", ("ac", "ctx"), "Open Accounts resource view"),
    CommandSpec("pulse", ("pu", "pulses", "stats"), "Open Mail Telemetry Pulse dashboard"),
    CommandSpec("search", ("sr", "find"), "Server-side IMAP search (pimdir query)", ":search <query>"),
    CommandSpec("threads", ("th", "thread"), "Switch to threaded conversation mode"),
    CommandSpec("flat", ("fl",), "Switch to flat envelope list mode"),
    CommandSpec("preview", ("pv",), "Toggle split preview pane", ":preview [off|bottom|right]"),
    CommandSpec("unread", ("u",), "Toggle unread-only filter"),
    CommandSpec("flagged", ("star", "starred"), "Toggle flagged/starred-only filter"),
    CommandSpec("attachments", ("att",), "Toggle has-attachment filter"),
    CommandSpec("clear", ("cl",), "Clear active filter and server search"),
    CommandSpec("more", ("next",), "Load next page of envelopes from server"),
    CommandSpec("refresh", ("r", "reload"), "Refresh current mailbox from server"),
    CommandSpec("skin", ("theme",), "Switch k9s color skin", ":skin <k9s|dracula|catppuccin|nord|tokyo-night|gruvbox>"),
    CommandSpec("rw", ("write",), "Unlock write/triage actions (flag, move, delete)"),
    CommandSpec("ro", ("readonly",), "Lock read-only mode (no IMAP mutations)"),
    CommandSpec("sort", ("so",), "Sort table", ":sort <date|from|subject|size|account|unread>"),
    CommandSpec("undo", ("u!",), "Undo last move or delete in RW mode"),
    CommandSpec("archive", ("ar",), "Switch to Archive mailbox"),
    CommandSpec("all", ("0",), "Switch context to all accounts"),
    CommandSpec("help", ("?",), "Open full keybinding & command help"),
    CommandSpec("quit", ("q", "exit"), "Quit m9s"),
)


def build_command_lookup(
    account_names: list[str],
    mailbox_names: list[str],
    saved_view_names: list[str] | None = None,
) -> dict[str, str]:
    """Map every command name, alias, saved view, account, and mailbox to a canonical target."""
    lookup: dict[str, str] = {}
    for spec in COMMANDS:
        lookup[spec.name] = spec.name
        for alias in spec.aliases:
            lookup[alias] = spec.name
    for vname in saved_view_names or []:
        lookup.setdefault(vname.lower(), f"view:{vname.lower()}")
    for acct in account_names:
        lookup.setdefault(acct.lower(), f"ctx:{acct}")
    for mb in mailbox_names:
        lookup.setdefault(mb.lower(), f"mb:{mb}")
    return lookup


def suggest_commands(
    prefix: str,
    account_names: list[str],
    mailbox_names: list[str],
    skin_names: list[str],
    saved_views: dict[str, str] | None = None,
    limit: int = 8,
) -> list[tuple[str, str]]:
    """Return [(completion_text, description), ...] matching the user's :command prefix."""
    text = prefix.lstrip(":").strip()
    low = text.lower()

    # Sub-argument autocomplete for :skin / :theme / :mb / :sort / :preview
    if " " in low:
        head, tail = low.split(" ", 1)
        tail = tail.strip()
        if head in ("skin", "theme"):
            return [
                (f"{head} {s}", f"Switch skin to {s}")
                for s in skin_names
                if s.startswith(tail)
            ][:limit]
        if head in ("mb", "mailboxes", "folders"):
            return [
                (f"mb {m}", f"Open mailbox {m}")
                for m in mailbox_names
                if m.lower().startswith(tail)
            ][:limit]
        if head in ("sort", "so"):
            keys = ["date", "from", "subject", "size", "account", "unread"]
            return [(f"sort {k}", f"Sort by {k}") for k in keys if k.startswith(tail)][:limit]
        if head in ("preview", "pv"):
            modes = ["off", "bottom", "right"]
            return [(f"preview {m}", f"Preview layout: {m}") for m in modes if m.startswith(tail)][:limit]
        if head in ("search", "sr", "find"):
            hints = [
                ("from:", "Filter by sender"),
                ("to:", "Filter by recipient"),
                ("subject:", "Search subject"),
                ("body:", "Search body text"),
                ("is:unread", "Unread messages"),
                ("is:flagged", "Flagged messages"),
                ("has:attachment", "Messages with attachments"),
                ("date:7d", "Last 7 days"),
            ]
            last_word = tail.split()[-1] if tail else ""
            base = text[: len(text) - len(last_word)] if last_word else (text + (" " if not text.endswith(" ") else ""))
            return [
                (f"{base}{h}", desc)
                for h, desc in hints
                if not last_word or h.startswith(last_word)
            ][:limit]
        return []

    candidates: list[tuple[int, str, str]] = []
    seen: set[str] = set()

    for spec in COMMANDS:
        if not low or spec.name.startswith(low):
            score = 0 if spec.name.startswith(low) else 2
            candidates.append((score, spec.name, spec.description))
            seen.add(spec.name)
        elif any(a.startswith(low) for a in spec.aliases):
            candidates.append((1, spec.name, f"{spec.description} (alias: {', '.join(spec.aliases)})"))
            seen.add(spec.name)
        elif low in spec.name or low in spec.description.lower():
            candidates.append((3, spec.name, spec.description))
            seen.add(spec.name)

    for vname, vdesc in (saved_views or {}).items():
        if vname.lower() not in seen and (not low or vname.lower().startswith(low)):
            candidates.append((1, vname, vdesc or f"Saved view :{vname}"))
            seen.add(vname.lower())

    for acct in account_names:
        if acct.lower() not in seen and (not low or acct.lower().startswith(low)):
            candidates.append((1, acct, f"Switch context to {acct}@"))
            seen.add(acct.lower())

    for mb in mailbox_names:
        if mb.lower() not in seen and (not low or mb.lower().startswith(low)):
            candidates.append((2, mb, f"Open mailbox {mb}"))
            seen.add(mb.lower())

    candidates.sort(key=lambda x: (x[0], x[1]))
    return [(name, desc) for _, name, desc in candidates[:limit]]
