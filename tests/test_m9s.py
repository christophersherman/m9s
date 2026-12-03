"""Automated unit and Textual Pilot integration tests for m9s."""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from m9s.app import M9sApp
from m9s.backend import FolderCacheEntry, HimalayaBackend, ReadOnlyError
from m9s.cache import DiskCache
from m9s.models import (
    AccountInfo,
    Envelope,
    MailboxInfo,
    MessageDetail,
    build_threads,
    format_age,
    format_size,
    normalize_subject,
    sanitize_terminal_text,
)
from m9s.query import match_envelope, suggest_commands
from m9s.rendering import (
    analyze_auth,
    render_describe,
    render_message_document,
    render_raw_source,
    safe_markup,
)
from m9s.screens import (
    ConfirmModal,
    DescribeScreen,
    RawSourceScreen,
    ReaderScreen,
)
from m9s.themes import SKINS, SavedView, UserConfig


def _iso_ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def _make_mock_backend() -> HimalayaBackend:
    """In-memory mock backend with generic test data."""

    class MockBackend(HimalayaBackend):
        def __init__(self) -> None:
            super().__init__(read_only=True, page_size=60, disk_cache=DiskCache(db_path=None, enabled=False))
            self.calls: list[tuple[str, Any]] = []
            self._mock_accounts = [
                AccountInfo("personal", default=True, backends=["imap"], color="#5fafff"),
                AccountInfo("billing", default=False, backends=["imap"], color="#d7af5f"),
                AccountInfo("support", default=False, backends=["imap"], color="#87d787"),
            ]
            self._mock_mailboxes = [
                MailboxInfo("Inbox", "Inbox", role="inbox"),
                MailboxInfo("Sent", "Sent", role="sent"),
                MailboxInfo("Drafts", "Drafts", role="drafts"),
                MailboxInfo("Archive", "Archive", role="archive"),
                MailboxInfo("Junk", "Junk", role="junk"),
                MailboxInfo("Trash", "Trash", role="trash"),
            ]
            for a in self._mock_accounts:
                self._mailboxes_cache[a.name] = list(self._mock_mailboxes)
            self._mock_envs: dict[tuple[str, str], list[Envelope]] = {
                ("personal", "Inbox"): [
                    Envelope.from_raw("personal", "Inbox", {
                        "id": "101",
                        "messageId": "<m101@acme.example>",
                        "inReplyTo": [],
                        "flags": [{"raw": "$HasAttachment", "iana": None}],
                        "subject": "[Alert] Cluster Quota Approved",
                        "from": [{"name": "Acme [Cloud]", "email": "cloud@acme.example"}],
                        "to": [{"name": "Alex", "email": "alex@example.com"}],
                        "date": _iso_ago(hours=2),
                        "size": 84500,
                        "hasAttachment": True,
                    }),
                    Envelope.from_raw("personal", "Inbox", {
                        "id": "102",
                        "messageId": "<m102@acme.example>",
                        "inReplyTo": ["<m101@acme.example>"],
                        "flags": [{"raw": "\\Seen", "iana": "seen"}, {"raw": "\\Flagged", "iana": "flagged"}],
                        "subject": "Re: [Alert] Cluster Quota Approved",
                        "from": [{"name": "Jamie Ops", "email": "jamie@acme.example"}],
                        "to": [{"name": "Alex", "email": "alex@example.com"}],
                        "date": _iso_ago(hours=1),
                        "size": 12400,
                        "hasAttachment": False,
                    }),
                ],
                ("billing", "Inbox"): [
                    Envelope.from_raw("billing", "Inbox", {
                        "id": "201",
                        "messageId": "<m201@vendor.example>",
                        "inReplyTo": [],
                        "flags": [],
                        "subject": "Your Monthly Invoice #9921 <paid>",
                        "from": [{"name": "Vendor Billing", "email": "invoices@vendor.example"}],
                        "to": [{"name": None, "email": "billing@example.com"}],
                        "date": _iso_ago(days=2),
                        "size": 5200,
                        "hasAttachment": False,
                    }),
                ],
                ("support", "Inbox"): [
                    Envelope.from_raw("support", "Inbox", {
                        "id": "301",
                        "messageId": "<m301@partner.example>",
                        "inReplyTo": [],
                        "flags": [{"raw": "\\Seen", "iana": "seen"}],
                        "subject": "Onboarding Checklist",
                        "from": [{"name": "Partner Team", "email": "team@partner.example"}],
                        "to": [{"name": None, "email": "support@example.com"}],
                        "date": _iso_ago(days=5),
                        "size": 21000,
                        "hasAttachment": False,
                    }),
                ],
                ("personal", "Sent"): [
                    Envelope.from_raw("personal", "Sent", {
                        "id": "401",
                        "messageId": "<m401@example.com>",
                        "inReplyTo": [],
                        "flags": [{"raw": "\\Seen", "iana": "seen"}],
                        "subject": "Follow-up on release notes",
                        "from": [{"name": "Alex", "email": "alex@example.com"}],
                        "to": [{"name": "Partner Team", "email": "team@partner.example"}],
                        "date": _iso_ago(hours=6),
                        "size": 3100,
                        "hasAttachment": False,
                    }),
                ],
            }
            self._mock_raw = (
                b"Authentication-Results: mx.example.com; spf=pass; dkim=pass; dmarc=pass\r\n"
                b"Authentication-Results: forged.attacker.example; spf=fail\r\n"
                b"From: Acme Cloud <cloud@acme.example>\r\n"
                b"To: alex@example.com\r\n"
                b"Reply-To: support@other-domain.example\r\n"
                b"Subject: [Alert] Cluster Quota Approved\r\n"
                b"Received: from mail.acme.example by mx.example.com; Thu, 3 Dec 2026 18:00:00 +0000\r\n"
                b"\r\n"
                b"Hello Alex, your quota is ready!\r\n"
            )

        def list_accounts(self, force: bool = False) -> list[AccountInfo]:
            return list(self._mock_accounts)

        def list_mailboxes(self, account: str, force: bool = False) -> list[MailboxInfo]:
            return list(self._mock_mailboxes)

        def list_envelopes(
            self,
            account: str,
            mailbox: str,
            page: int = 1,
            page_size: int | None = None,
            append: bool = False,
            preserve_pages: bool = False,
        ) -> FolderCacheEntry:
            envs = [Envelope.from_raw(account, mailbox, e.raw) for e in self._mock_envs.get((account, mailbox), [])]
            entry = FolderCacheEntry(envelopes=envs, total=len(envs), next_page=None, loaded_pages=1, fetched_at=1.0)
            self._folder_cache[(account, mailbox)] = entry
            return entry

        def search_envelopes(
            self, accounts: list[str], mailbox: str, query: str, page: int = 1, page_size: int | None = None
        ) -> tuple[list[Envelope], dict[str, str]]:
            self.calls.append(("search", (accounts, mailbox, query)))
            out: list[Envelope] = []
            for a in accounts:
                for e in self._mock_envs.get((a, mailbox), []):
                    if query.lower() in (e.subject + " " + e.primary_from.email + " " + e.message_id).lower():
                        out.append(e)
            return out, {}

        def read_message(self, account: str, mailbox: str, msg_id: str, force: bool = False) -> MessageDetail:
            key = (account, mailbox, str(msg_id))
            cached = self._msg_cache.get(key)
            if cached and not force:
                return cached
            env = next(
                (e for e in self._mock_envs.get((account, mailbox), []) if e.id == str(msg_id)),
                self._mock_envs[("personal", "Inbox")][0],
            )
            detail = MessageDetail.from_raw(account, mailbox, {
                **env.raw,
                "headers": {
                    "from": env.raw["from"],
                    "to": env.raw["to"],
                    "cc": [{"name": "Ops", "email": "ops@example.com"}],
                    "replyTo": [{"name": None, "email": "support@other-domain.example"}],
                    "listUnsubscribe": "<https://acme.example/unsubscribe>",
                },
                "text": "Hello Alex,\n\nYour quota is approved!\nVisit https://portal.acme.example/quota\n\nOn Wed, Dec 2 wrote:\n> Previous line 1\n> Previous line 2\n> Previous line 3\n> Previous line 4",
                "html": "<html><head><style>.x{color:red}</style></head><body><div style='display:none'>hidden preheader</div><h1>Welcome</h1><p>Click <a href='https://portal.acme.example/quota'>Acme Portal</a> now.</p><blockquote>Older quoted reply</blockquote><a href='https://acme.example/unsubscribe'>Unsubscribe</a></body></html>",
                "parts": [
                    {"id": "1", "role": "body", "mime": "text/plain", "filename": None, "size": 120},
                    {"id": "2", "role": "attachment", "mime": "application/pdf", "filename": "summary.pdf", "size": 42000},
                ],
            })
            self._msg_cache.put(key, detail)
            return detail

        def read_raw(self, account: str, mailbox: str, msg_id: str, force: bool = False) -> bytes:
            return self._mock_raw

        def set_flag(self, account: str, mailbox: str, msg_ids: list[str], flag: str, enable: bool) -> dict[str, Any]:
            self._require_writable()
            self.calls.append(("set_flag", (account, mailbox, msg_ids, flag, enable)))
            return {"ok": True}

        def move_messages(self, account: str, from_mailbox: str, to_mailbox: str, msg_ids: list[str]) -> dict[str, Any]:
            self._require_writable()
            self.calls.append(("move", (account, from_mailbox, to_mailbox, msg_ids)))
            src = self._mock_envs.setdefault((account, from_mailbox), [])
            dst = self._mock_envs.setdefault((account, to_mailbox), [])
            id_set = {str(i) for i in msg_ids}
            moving = [e for e in src if e.id in id_set]
            self._mock_envs[(account, from_mailbox)] = [e for e in src if e.id not in id_set]
            for e in moving:
                dst.append(Envelope.from_raw(account, to_mailbox, e.raw))
            return {"ok": True}

        def delete_messages(self, account: str, mailbox: str, msg_ids: list[str]) -> dict[str, Any]:
            self._require_writable()
            self.calls.append(("delete", (account, mailbox, msg_ids)))
            src = self._mock_envs.setdefault((account, mailbox), [])
            dst = self._mock_envs.setdefault((account, "Trash"), [])
            id_set = {str(i) for i in msg_ids}
            moving = [e for e in src if e.id in id_set]
            self._mock_envs[(account, mailbox)] = [e for e in src if e.id not in id_set]
            for e in moving:
                dst.append(Envelope.from_raw(account, "Trash", e.raw))
            return {"ok": True}

    return MockBackend()


def test_sanitizer_models_and_threading() -> None:
    dirty = "ok\x1b]52;c;QUJD\x07\x1b[2J\x9b31m\u202ehi\x00end"
    cleaned = sanitize_terminal_text(dirty, keep_newlines=False)
    assert "\x1b" not in cleaned
    assert "\u202e" not in cleaned
    assert "\x00" not in cleaned
    assert "ok" in cleaned and "hi" in cleaned and "end" in cleaned

    assert normalize_subject("Re: Fwd[2]:  Hello   World ") == "hello world"
    assert format_size(512) == "512B"
    assert format_size(4200) == "4.1K"
    assert format_size(124259) == "121K"
    assert format_size(2 * 1024 * 1024) == "2.0M"
    assert format_age(_iso_ago(hours=3)).endswith("h")

    backend = _make_mock_backend()
    envs = backend.list_envelopes("personal", "Inbox").envelopes
    assert envs[0].is_unread and envs[0].has_attachment
    assert not envs[1].is_unread and envs[1].is_flagged

    threads = build_threads(envs)
    assert len(threads) == 1
    assert threads[0].count == 2
    assert threads[0].latest.id == "102"

    r1 = Envelope.from_raw("billing", "Inbox", {"id": "1", "subject": "Your receipt", "date": _iso_ago(days=3), "from": [{"email": "a@alpha.example"}]})
    r2 = Envelope.from_raw("billing", "Inbox", {"id": "2", "subject": "Your receipt", "date": _iso_ago(days=1), "from": [{"email": "b@beta.example"}]})
    r3 = Envelope.from_raw("billing", "Inbox", {"id": "3", "subject": "Re: Your receipt", "date": _iso_ago(hours=2), "from": [{"email": "b@beta.example"}]})
    t_receipts = build_threads([r1, r2, r3])
    assert len(t_receipts) == 2
    assert sorted(g.count for g in t_receipts) == [1, 2]


def test_rendering_security_and_auth() -> None:
    html = (
        "<!--[if mso]><table><tr><td>MSO ONLY</td></tr></table><![endif]-->"
        "<script>window.alert('js');</script>"
        "<div style='display:none'>secret preheader</div>"
        "<div style='font-size:0px'><div style='font-size:100%'>"
        "<p>Normal 100% text &#27;[2J</p>"
        "<h2>Update\u200b</h2>"
        "<p>See <a href='https://evil.example/phish'>paypal.com</a> and "
        "<a href='https://example.com/unsubscribe'>Unsubscribe</a>.</p>"
        "<a style='background-color:#ff8700;padding:10px' href='https://example.com/go'>Launch App</a>"
        "<table><tr><th>Item</th><th>Cost</th></tr><tr><td><a href='https://docs.example/node'>Node</a></td><td>$0</td></tr></table>"
        "<blockquote>Quoted reply line</blockquote>"
        "</div></div>"
    )
    msg = MessageDetail.from_raw("personal", "Inbox", {
        "id": "99",
        "subject": "[URGENT] Promo",
        "from": [{"name": "Vendor", "email": "hi@vendor.example"}],
        "to": [{"name": None, "email": "alex@example.com"}],
        "date": _iso_ago(hours=1),
        "text": "Read more <https://track.vendor.example/" + ("a" * 140) + ">",
        "html": html,
        "parts": [],
    })
    doc = render_message_document(msg, prefer="rich", collapse_quotes=True)
    assert "secret preheader" not in doc.plain_text
    assert "MSO ONLY" not in doc.plain_text
    assert "alert" not in doc.plain_text
    assert "\x1b" not in doc.plain_text
    assert "▸ Normal 100%" not in doc.plain_text
    assert "▸ Update" in doc.plain_text
    assert "Item | Cost" in doc.plain_text
    assert "Node | $0" in doc.plain_text
    assert "quoted line(s) hidden" in doc.plain_text
    assert any(l.spoof_host == "evil.example" for l in doc.links)
    assert any(l.url == "https://docs.example/node" for l in doc.links)

    doc_clean = render_message_document(msg, prefer="clean-text", search_query="Read")
    assert ("a" * 80) not in doc_clean.plain_text
    assert len(doc_clean.match_lines) == 1

    escaped = safe_markup("[URGENT] [red]Alert[/] \x1b[2J <alex@example.com>")
    assert "\\[URGENT]" in escaped
    assert "\\[red]" in escaped
    assert "\x1b" not in escaped
    assert "<alex@example.com>" in escaped

    big_b64 = b"Header: ok\r\n\r\n" + (b"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5QUJDREVGR0hJSktMTU5PUA==\r\n" * 60)
    raw_doc, _ = render_raw_source(big_b64)
    assert "base64 payload collapsed" in raw_doc.plain
    assert len(raw_doc.plain.splitlines()) < 15

    backend = _make_mock_backend()
    detail = backend.read_message("personal", "Inbox", "101")
    raw = backend.read_raw("personal", "Inbox", "101")
    auth_untrusted = analyze_auth(detail, raw, trusted_authserv_ids=[])
    assert auth_untrusted.authserv_id == "mx.example.com"
    assert auth_untrusted.spf == "pass"
    assert auth_untrusted.trusted_auth is False
    auth_trusted = analyze_auth(detail, raw, trusted_authserv_ids=["mx.example.com"])
    assert auth_trusted.trusted_auth is True

    desc = render_describe(detail, auth=auth_trusted, raw_bytes=raw)
    assert "PASS (trusted)" in desc.plain
    assert "summary.pdf" in desc.plain
    assert "Delivery Hops" in desc.plain


def test_disk_cache_and_query() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "cache.sqlite3"
        dc = DiskCache(db_path=db, enabled=True)
        backend = _make_mock_backend()
        envs = backend.list_envelopes("personal", "Inbox").envelopes
        dc.save_folder("personal", "Inbox", envs, total=2, next_page=None, loaded_pages=1, fetched_at=1234.5)
        rec = dc.load_folder("personal", "Inbox")
        assert rec is not None and len(rec[0]) == 2 and rec[1] == 2
        detail = backend.read_message("personal", "Inbox", "101")
        dc.save_message(detail)
        loaded_m = dc.load_message("personal", "Inbox", "101")
        assert loaded_m is not None and loaded_m.envelope.id == "101"
        dc.close()

    inv_env = backend.list_envelopes("billing", "Inbox").envelopes[0]
    assert match_envelope(inv_env, 'acct:billing "Monthly Invoice" ~#99\\d+')
    sugg = suggest_commands("inv", ["personal"], ["Inbox"], list(SKINS.keys()), saved_views={"invoices": "Vendor bills"})
    assert sugg[0][0] == "invoices"


def test_readonly_backend_guard() -> None:
    backend = _make_mock_backend()
    try:
        backend.set_flag("personal", "Inbox", ["101"], "seen", True)
        raise AssertionError("Expected ReadOnlyError")
    except ReadOnlyError:
        pass


def test_pilot_integration() -> None:
    asyncio.run(_run_pilot_integration())


async def _run_pilot_integration() -> None:
    backend = _make_mock_backend()
    cfg = UserConfig(skin="k9s", threaded=False, preview_mode="off", persist=False)
    views = {"invoices": SavedView(name="invoices", context="billing", mailbox="Inbox", filter="from:vendor")}
    app = M9sApp(backend=backend, config=cfg, read_only=True, auto_refresh=False, saved_views=views)

    async with app.run_test(size=(132, 38)) as pilot:
        await pilot.pause(0.25)
        assert len(app.shown_items) == 4
        assert app.ctx == "all"

        # Sub-screen key isolation
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, ReaderScreen)
        await pilot.press("1", "u")
        await pilot.pause(0.05)
        assert app.ctx == "all"
        assert app.unread_only is False

        # Reader link # copy + inspectors
        await pilot.press("f")
        await pilot.pause(0.05)
        await pilot.press("1", "enter")
        await pilot.pause(0.05)
        await pilot.press("T", "W", "Q", "H")
        await pilot.press("d")
        await pilot.pause(0.15)
        assert isinstance(app.screen, DescribeScreen)
        await pilot.press("y")
        await pilot.pause(0.15)
        assert isinstance(app.screen, RawSourceScreen)
        await pilot.press("escape", "escape")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ReaderScreen)

        await pilot.press("h")
        await pilot.pause(0.1)
        assert len(app.screen_stack) == 1

        # Cursor pivot =f
        await pilot.press("equals_sign", "f")
        await pilot.pause(0.1)
        assert app.filt.startswith("from:")
        assert len(app.shown_items) == 1
        await pilot.press("escape")
        await pilot.pause(0.1)
        assert len(app.shown_items) == 4

        # Saved view + last view (-)
        app.execute_command("invoices")
        await pilot.pause(0.15)
        assert app.ctx == "billing" and app.filt == "from:vendor"
        assert len(app.shown_items) == 1
        await pilot.press("minus")
        await pilot.pause(0.1)
        assert app.ctx == "all"
        app.execute_command("clear")
        await pilot.pause(0.1)
        assert len(app.shown_items) == 4

        # Preview pane + Ctrl-j/k + Tab
        await pilot.press("p")
        await pilot.pause(0.25)
        await pilot.press("ctrl+j", "ctrl+k", "tab", "tab")
        await pilot.pause(0.05)
        await pilot.press("p")

        # Stale fetch generation dropped
        old_gen = app._fetch_gen - 1
        app._apply_loaded(old_gen, "all", "Inbox", "", [], "stale", False)
        assert len(app.raw_envelopes) == 4

        # Esc clears filter without dropping marks
        await pilot.press("space")
        await pilot.pause(0.05)
        assert len(app.marked_keys) == 1
        app.filt = "vendor"
        app.redraw()
        await pilot.press("escape")
        await pilot.pause(0.05)
        assert app.filt == ""
        assert len(app.marked_keys) == 1
        await pilot.press("ctrl+backslash")
        await pilot.pause(0.05)
        assert len(app.marked_keys) == 0

        # Root q does not quit
        await pilot.press("q")
        await pilot.pause(0.05)
        assert app.is_running

        # Visual Line mode + chaining M -> X (y only) -> U undo
        await pilot.press("g", "V", "2", "j")
        await pilot.pause(0.05)
        assert app._visual_range() == (0, 2)
        assert len(app._target_envelopes()) == 3

        app.execute_command("rw")
        await pilot.pause(0.05)
        assert app._visual_range() == (0, 2)

        await pilot.press("M")
        await pilot.pause(0.15)
        assert app._visual_range() == (0, 2)

        await pilot.press("X")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("enter")
        await pilot.pause(0.05)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await pilot.pause(0.15)
        assert len(app.shown_items) == 1
        assert len(app._undo_stack) >= 1

        await pilot.press("U")
        await pilot.pause(0.25)
        assert any(c[0] == "move" and c[1][1] == "Trash" and c[1][2] == "Inbox" for c in backend.calls)

        # Complete triage inside ReaderScreen
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, ReaderScreen)
        before_dels = len([c for c in backend.calls if c[0] == "delete"])
        await pilot.press("X")
        await pilot.pause(0.1)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("y")
        await pilot.pause(0.15)
        after_dels = len([c for c in backend.calls if c[0] == "delete"])
        assert after_dels == before_dels + 1

        app.execute_command("ro")
        assert app.backend.read_only is True
