"""SQLite local disk cache for instant startup, offline browsing, and body prefetching."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .models import Envelope, MailboxInfo, MessageDetail


CACHE_DIR = Path.home() / ".cache" / "m9s"
DEFAULT_DB_PATH = CACHE_DIR / "cache.sqlite3"
HISTORY_PATH = CACHE_DIR / "history.json"


class DiskCache:
    """Thread-safe SQLite store (owner-only 0600) for folders, envelopes, and message details."""

    def __init__(self, db_path: Path | None = DEFAULT_DB_PATH, enabled: bool = True):
        self.db_path = db_path
        self.enabled = enabled and db_path is not None
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        if self.enabled:
            self._init_db()

    def _init_db(self) -> None:
        assert self.db_path is not None
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(self.db_path.parent, 0o700)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=5.0)
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS folders (
                    account TEXT NOT NULL,
                    mailbox TEXT NOT NULL,
                    total INTEGER,
                    next_page TEXT,
                    loaded_pages INTEGER NOT NULL DEFAULT 1,
                    fetched_at REAL NOT NULL,
                    PRIMARY KEY (account, mailbox)
                );
                CREATE TABLE IF NOT EXISTS envelopes (
                    account TEXT NOT NULL,
                    mailbox TEXT NOT NULL,
                    id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    raw_json TEXT NOT NULL,
                    PRIMARY KEY (account, mailbox, id)
                );
                CREATE INDEX IF NOT EXISTS idx_env_folder_ts
                    ON envelopes (account, mailbox, ts DESC);
                CREATE TABLE IF NOT EXISTS messages (
                    account TEXT NOT NULL,
                    mailbox TEXT NOT NULL,
                    id TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    cached_at REAL NOT NULL,
                    PRIMARY KEY (account, mailbox, id)
                );
                CREATE TABLE IF NOT EXISTS mailboxes (
                    account TEXT NOT NULL PRIMARY KEY,
                    raw_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                );
                """
            )
            conn.commit()
            self._conn = conn
        except Exception:
            self.enabled = False
            self._conn = None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def load_folder(self, account: str, mailbox: str) -> tuple[list[Envelope], int | None, str | None, int, float] | None:
        if not self.enabled or self._conn is None:
            return None
        with self._lock:
            try:
                meta = self._conn.execute(
                    "SELECT total, next_page, loaded_pages, fetched_at FROM folders WHERE account=? AND mailbox=?",
                    (account, mailbox),
                ).fetchone()
                if meta is None:
                    return None
                rows = self._conn.execute(
                    "SELECT raw_json FROM envelopes WHERE account=? AND mailbox=? ORDER BY ts DESC, id DESC",
                    (account, mailbox),
                ).fetchall()
                envs = [Envelope.from_raw(account, mailbox, json.loads(r[0])) for r in rows]
                return envs, meta[0], meta[1], int(meta[2]), float(meta[3])
            except Exception:
                return None

    def save_folder(
        self,
        account: str,
        mailbox: str,
        envelopes: list[Envelope],
        total: int | None,
        next_page: str | None,
        loaded_pages: int,
        fetched_at: float,
    ) -> None:
        if not self.enabled or self._conn is None:
            return
        with self._lock:
            try:
                cur = self._conn
                cur.execute("BEGIN")
                cur.execute(
                    """
                    INSERT OR REPLACE INTO folders (account, mailbox, total, next_page, loaded_pages, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (account, mailbox, total, next_page, loaded_pages, fetched_at),
                )
                cur.execute("DELETE FROM envelopes WHERE account=? AND mailbox=?", (account, mailbox))
                cur.executemany(
                    "INSERT OR REPLACE INTO envelopes (account, mailbox, id, ts, raw_json) VALUES (?, ?, ?, ?, ?)",
                    [
                        (account, mailbox, e.id, e.timestamp, json.dumps(e.raw, separators=(",", ":")))
                        for e in envelopes
                    ],
                )
                cur.execute("COMMIT")
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass

    def update_envelope_flags(self, account: str, mailbox: str, envs: list[Envelope]) -> None:
        if not self.enabled or self._conn is None or not envs:
            return
        with self._lock:
            try:
                self._conn.executemany(
                    "UPDATE envelopes SET raw_json=? WHERE account=? AND mailbox=? AND id=?",
                    [(json.dumps(e.raw, separators=(",", ":")), account, mailbox, e.id) for e in envs],
                )
                self._conn.commit()
            except Exception:
                pass

    def delete_envelopes(self, account: str, mailbox: str, msg_ids: list[str]) -> None:
        if not self.enabled or self._conn is None or not msg_ids:
            return
        with self._lock:
            try:
                self._conn.executemany(
                    "DELETE FROM envelopes WHERE account=? AND mailbox=? AND id=?",
                    [(account, mailbox, str(i)) for i in msg_ids],
                )
                self._conn.executemany(
                    "DELETE FROM messages WHERE account=? AND mailbox=? AND id=?",
                    [(account, mailbox, str(i)) for i in msg_ids],
                )
                self._conn.commit()
            except Exception:
                pass

    def load_message(self, account: str, mailbox: str, msg_id: str) -> MessageDetail | None:
        if not self.enabled or self._conn is None:
            return None
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT raw_json FROM messages WHERE account=? AND mailbox=? AND id=?",
                    (account, mailbox, str(msg_id)),
                ).fetchone()
                if row is None:
                    return None
                return MessageDetail.from_raw(account, mailbox, json.loads(row[0]))
            except Exception:
                return None

    def save_message(self, detail: MessageDetail) -> None:
        if not self.enabled or self._conn is None:
            return
        env = detail.envelope
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO messages (account, mailbox, id, raw_json, cached_at) VALUES (?, ?, ?, ?, ?)",
                    (env.account, env.mailbox, env.id, json.dumps(detail.raw_json, separators=(",", ":")), time.time()),
                )
                self._conn.execute(
                    """
                    DELETE FROM messages WHERE rowid IN (
                        SELECT rowid FROM messages ORDER BY cached_at DESC LIMIT -1 OFFSET 500
                    )
                    """
                )
                self._conn.commit()
            except Exception:
                pass

    def load_mailboxes(self, account: str) -> list[MailboxInfo] | None:
        if not self.enabled or self._conn is None:
            return None
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT raw_json FROM mailboxes WHERE account=?", (account,)
                ).fetchone()
                if row is None:
                    return None
                return [MailboxInfo.from_raw(m) for m in json.loads(row[0])]
            except Exception:
                return None

    def save_mailboxes(self, account: str, mailboxes: list[MailboxInfo]) -> None:
        if not self.enabled or self._conn is None:
            return
        payload = [
            {"id": m.id, "name": m.name, "role": m.role, "total": m.total, "unread": m.unread}
            for m in mailboxes
        ]
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO mailboxes (account, raw_json, fetched_at) VALUES (?, ?, ?)",
                    (account, json.dumps(payload, separators=(",", ":")), time.time()),
                )
                self._conn.commit()
            except Exception:
                pass


def load_command_history(path: Path = HISTORY_PATH) -> dict[str, list[str]]:
    default: dict[str, list[str]] = {":": [], "/": [], "S": []}
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k in default:
                vals = data.get(k)
                if isinstance(vals, list):
                    default[k] = [str(v) for v in vals[-50:]]
    except Exception:
        pass
    return default


def save_command_history(history: dict[str, list[str]], path: Path = HISTORY_PATH) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        trimmed = {k: [str(v) for v in history.get(k, [])[-50:]] for k in (":", "/", "S")}
        path.write_text(json.dumps(trimmed, indent=2) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
    except Exception:
        pass
