"""Persistent himalaya v3 backend with REPL session pooling, SQLite disk cache, byte caps, and RO safety."""
from __future__ import annotations

import base64
import json
import shlex
import subprocess
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .cache import DiskCache
from .models import (
    DEFAULT_MAILBOXES,
    AccountInfo,
    Envelope,
    MailboxInfo,
    MessageDetail,
    account_color,
)


class BackendError(RuntimeError):
    """Raised when a himalaya operation fails."""


class ReadOnlyError(BackendError):
    """Raised when a write operation is attempted while read-only mode is active."""


def _sanitize_repl_arg(arg: str) -> str:
    """Prevent newline injection into REPL stdin."""
    return arg.replace("\r", " ").replace("\n", " ")


class _ReplSession:
    """Persistent `himalaya repl -a <account>` connection with safe read-only retries and non-blocking close."""

    def __init__(self, account: str, timeout: float = 45.0):
        self.account = account
        self.timeout = timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._closed = False
        self.last_rtt_ms: float | None = None
        self.last_error: str | None = None

    def _spawn(self) -> subprocess.Popen[str]:
        self._kill_proc(self._proc)
        proc = subprocess.Popen(
            ["himalaya", "repl", "-a", self.account],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._proc = proc
        return proc

    @staticmethod
    def _kill_proc(proc: subprocess.Popen[str] | None) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                if proc.stdin:
                    try:
                        proc.stdin.write("quit\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=0.4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=0.5)
                    except Exception:
                        pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def close(self) -> None:
        """Terminate immediately without blocking on an in-flight IMAP call."""
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass

    def _read_line_with_timeout(self, proc: subprocess.Popen[str]) -> str:
        result: list[str] = []
        err: list[BaseException] = []

        def reader() -> None:
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline()
                result.append(line)
            except BaseException as exc:  # pragma: no cover
                err.append(exc)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        t.join(self.timeout)
        if t.is_alive():
            self._kill_proc(proc)
            self._proc = None
            raise BackendError(f"himalaya timeout ({self.timeout:.0f}s) for {self.account}")
        if err:
            raise BackendError(f"himalaya read error for {self.account}: {err[0]}")
        return result[0] if result else ""

    def run(
        self,
        args: list[str],
        *,
        positional: list[str] | None = None,
        retryable: bool = True,
    ) -> dict[str, Any]:
        """Execute a REPL command. Only retries transport drops when `retryable=True`."""
        parts = [_sanitize_repl_arg(a) for a in args] + ["--json"]
        if positional:
            parts.append("--")
            parts.extend(_sanitize_repl_arg(p) for p in positional)
        cmd = shlex.join(parts)
        attempts = 2 if retryable else 1

        with self._lock:
            if self._closed:
                raise BackendError(f"session closed for {self.account}")
            for attempt in range(attempts):
                proc = self._proc
                if proc is None or proc.poll() is not None:
                    proc = self._spawn()
                t0 = time.monotonic()
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(cmd + "\n")
                    proc.stdin.flush()
                    line = self._read_line_with_timeout(proc)
                except Exception as exc:
                    self._kill_proc(proc)
                    self._proc = None
                    if retryable and attempt == 0 and not self._closed:
                        continue
                    self.last_error = str(exc)
                    raise BackendError(str(exc)) from exc

                if not line:
                    self._kill_proc(proc)
                    self._proc = None
                    if retryable and attempt == 0 and not self._closed:
                        continue
                    self.last_error = f"himalaya repl closed for {self.account}"
                    raise BackendError(self.last_error)

                self.last_rtt_ms = (time.monotonic() - t0) * 1000.0
                try:
                    data = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._kill_proc(proc)
                    self._proc = None
                    if retryable and attempt == 0 and not self._closed:
                        continue
                    self.last_error = f"invalid JSON from himalaya: {line[:120]}"
                    raise BackendError(self.last_error) from exc

                if isinstance(data, dict) and "error" in data and "code" in data:
                    code = str(data.get("code") or "")
                    err_msg = str(data.get("error") or "himalaya error")
                    is_transport = any(
                        k in err_msg.lower()
                        for k in ("broken pipe", "connection reset", "unexpected eof", "timed out", "closed")
                    )
                    if retryable and attempt == 0 and is_transport and not self._closed:
                        self._kill_proc(proc)
                        self._proc = None
                        continue
                    self.last_error = f"{code}: {err_msg}" if code else err_msg
                    raise BackendError(err_msg)

                self.last_error = None
                return data
            raise BackendError(f"himalaya failed for {self.account}")


@dataclass
class FolderCacheEntry:
    envelopes: list[Envelope] = field(default_factory=list)
    total: int | None = None
    next_page: str | None = None
    loaded_pages: int = 0
    fetched_at: float = 0.0
    from_disk: bool = False


class _LRUCache:
    def __init__(self, maxsize: int = 128, max_bytes: int | None = None):
        self._maxsize = maxsize
        self._max_bytes = max_bytes
        self._total_bytes = 0
        self._data: OrderedDict[Any, tuple[Any, int]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is not None:
                self._data.move_to_end(key)
                return entry[0]
            return None

    def put(self, key: Any, value: Any, nbytes: int = 0) -> None:
        with self._lock:
            if key in self._data:
                _, old_b = self._data.pop(key)
                self._total_bytes -= old_b
            self._data[key] = (value, nbytes)
            self._total_bytes += nbytes
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize or (
                self._max_bytes is not None and self._total_bytes > self._max_bytes and len(self._data) > 1
            ):
                _, (_, ev_b) = self._data.popitem(last=False)
                self._total_bytes -= ev_b

    def pop(self, key: Any) -> None:
        with self._lock:
            entry = self._data.pop(key, None)
            if entry is not None:
                self._total_bytes -= entry[1]

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._total_bytes = 0


class HimalayaBackend:
    """High-level interface to himalaya v3 with pooling, SQLite cache, byte caps, and RO enforcement."""

    def __init__(
        self,
        read_only: bool = True,
        page_size: int = 60,
        timeout: float = 45.0,
        disk_cache: DiskCache | None = None,
        account_order: list[str] | None = None,
        account_colors: dict[str, str] | None = None,
    ):
        self.read_only = read_only
        self.page_size = page_size
        self.timeout = timeout
        self.disk = disk_cache if disk_cache is not None else DiskCache()
        self.account_order = list(account_order or [])
        self.account_colors = dict(account_colors or {})
        self._sessions: dict[str, _ReplSession] = {}
        self._sessions_lock = threading.Lock()
        self._folder_cache: dict[tuple[str, str], FolderCacheEntry] = {}
        self._folder_lock = threading.Lock()
        self._msg_cache = _LRUCache(maxsize=160)
        self._raw_cache = _LRUCache(maxsize=32, max_bytes=16 * 1024 * 1024)
        self._accounts_cache: list[AccountInfo] | None = None
        self._mailboxes_cache: dict[str, list[MailboxInfo]] = {}

    def _session(self, account: str) -> _ReplSession:
        with self._sessions_lock:
            sess = self._sessions.get(account)
            if sess is None:
                sess = _ReplSession(account, timeout=self.timeout)
                self._sessions[account] = sess
            return sess

    def get_rtt_ms(self, account: str) -> float | None:
        with self._sessions_lock:
            sess = self._sessions.get(account)
            return sess.last_rtt_ms if sess else None

    def get_last_error(self, account: str) -> str | None:
        with self._sessions_lock:
            sess = self._sessions.get(account)
            return sess.last_error if sess else None

    def close(self) -> None:
        with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            s.close()
        self.disk.close()

    def _run_oneshot(self, args: list[str]) -> dict[str, Any]:
        p = subprocess.run(
            ["himalaya", *args, "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout,
        )
        if p.returncode != 0:
            raw_err = (p.stderr or p.stdout or "").strip()
            try:
                err_obj = json.loads(raw_err)
                if isinstance(err_obj, dict) and err_obj.get("error"):
                    raise BackendError(str(err_obj["error"]))
            except json.JSONDecodeError:
                pass
            raise BackendError(raw_err.splitlines()[-1] if raw_err else "himalaya failed")
        return json.loads(p.stdout)

    # --- Discovery & Role Resolution ---

    def list_accounts(self, force: bool = False) -> list[AccountInfo]:
        if self._accounts_cache is not None and not force:
            return list(self._accounts_cache)
        try:
            data = self._run_oneshot(["account", "list"])
            raw_accts = data.get("accounts") or []
        except Exception:
            raw_accts = []

        order_map = {name: idx for idx, name in enumerate(self.account_order)}

        def sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
            name = str(item.get("name") or "")
            if name in order_map:
                return (0, order_map[name], name)
            return (1, 0 if item.get("default") else 1, name.lower())

        raw_accts = sorted(raw_accts, key=sort_key)
        accounts = [
            AccountInfo(
                name=str(item.get("name") or ""),
                default=bool(item.get("default")),
                backends=list(item.get("backends") or []),
                color=account_color(str(item.get("name") or ""), i, overrides=self.account_colors),
            )
            for i, item in enumerate(raw_accts)
            if item.get("name")
        ]
        self._accounts_cache = accounts
        return list(accounts)

    def list_mailboxes(self, account: str, force: bool = False) -> list[MailboxInfo]:
        if not force and account in self._mailboxes_cache:
            return list(self._mailboxes_cache[account])
        if not force:
            disk_mbs = self.disk.load_mailboxes(account)
            if disk_mbs:
                self._mailboxes_cache[account] = disk_mbs
                return list(disk_mbs)
        try:
            data = self._session(account).run(["mailbox", "list"], retryable=True)
            raw = data.get("mailboxes") or []
            mbs = [MailboxInfo.from_raw(m) for m in raw]
            role_order = {"inbox": 0, "sent": 1, "drafts": 2, "archive": 3, "junk": 4, "trash": 5}
            mbs.sort(key=lambda m: (role_order.get((m.role or "").lower(), 50), m.name.lower()))
            if mbs:
                self._mailboxes_cache[account] = mbs
                self.disk.save_mailboxes(account, mbs)
            return list(mbs)
        except Exception:
            return [MailboxInfo(id=name, name=name) for name in DEFAULT_MAILBOXES]

    def get_cached_mailboxes(self, account: str) -> list[MailboxInfo]:
        return list(self._mailboxes_cache.get(account, []))

    def resolve_mailbox_for_role(self, account: str, role_or_name: str) -> str:
        """Resolve canonical roles (inbox/sent/drafts/junk/trash/archive) to the account's actual mailbox."""
        target = role_or_name.lower()
        mbs = self._mailboxes_cache.get(account) or []
        for m in mbs:
            if (m.role or "").lower() == target:
                return m.name
        for m in mbs:
            if m.name.lower() == target:
                return m.name
        fallback = {
            "inbox": "Inbox",
            "sent": "Sent",
            "drafts": "Drafts",
            "junk": "Junk",
            "trash": "Trash",
            "spam": "Junk",
            "archive": "Archive",
        }
        return fallback.get(target, role_or_name)

    def mailbox_has_role(self, account: str, mailbox: str, role: str) -> bool:
        mbs = self._mailboxes_cache.get(account) or []
        low = mailbox.lower()
        for m in mbs:
            if m.name.lower() == low:
                return (m.role or "").lower() == role.lower()
        return low == role.lower()

    # --- Disk Hydration & Envelopes ---

    def hydrate_from_disk(self, accounts: list[str], mailbox: str) -> list[Envelope]:
        """Load last-known envelopes from SQLite immediately at launch (0 network RTT)."""
        loaded: list[Envelope] = []
        for acct in accounts:
            if acct not in self._mailboxes_cache:
                dm = self.disk.load_mailboxes(acct)
                if dm:
                    self._mailboxes_cache[acct] = dm
            rec = self.disk.load_folder(acct, mailbox)
            if rec is None:
                continue
            envs, total, next_page, pages, fetched_at = rec
            with self._folder_lock:
                if (acct, mailbox) not in self._folder_cache:
                    self._folder_cache[(acct, mailbox)] = FolderCacheEntry(
                        envelopes=envs,
                        total=total,
                        next_page=next_page,
                        loaded_pages=pages,
                        fetched_at=fetched_at,
                        from_disk=True,
                    )
            loaded.extend(envs)
        return loaded

    def get_cached_folder(self, account: str, mailbox: str) -> FolderCacheEntry | None:
        with self._folder_lock:
            entry = self._folder_cache.get((account, mailbox))
            if entry is None:
                return None
            return FolderCacheEntry(
                envelopes=list(entry.envelopes),
                total=entry.total,
                next_page=entry.next_page,
                loaded_pages=entry.loaded_pages,
                fetched_at=entry.fetched_at,
                from_disk=entry.from_disk,
            )

    def list_envelopes(
        self,
        account: str,
        mailbox: str,
        page: int = 1,
        page_size: int | None = None,
        append: bool = False,
        preserve_pages: bool = False,
    ) -> FolderCacheEntry:
        ps = page_size or self.page_size
        with self._folder_lock:
            existing = self._folder_cache.get((account, mailbox))
            prev_pages = existing.loaded_pages if existing else 1

        effective_ps = ps
        effective_pages = page
        if preserve_pages and not append and page == 1 and prev_pages > 1:
            effective_ps = min(500, prev_pages * ps)
            effective_pages = prev_pages

        data = self._session(account).run(
            ["envelope", "list", "-m", mailbox, "-p", str(page), "-s", str(effective_ps)],
            retryable=True,
        )
        envs = [Envelope.from_raw(account, mailbox, e) for e in (data.get("envelopes") or [])]
        total = data.get("total") if isinstance(data.get("total"), int) else None
        next_page = str(data["nextPage"]) if data.get("nextPage") is not None else None
        now = time.time()

        with self._folder_lock:
            existing = self._folder_cache.get((account, mailbox))
            if append and existing is not None:
                seen_ids = {e.id for e in existing.envelopes}
                merged = list(existing.envelopes) + [e for e in envs if e.id not in seen_ids]
                entry = FolderCacheEntry(
                    envelopes=merged,
                    total=total if total is not None else existing.total,
                    next_page=next_page,
                    loaded_pages=max(existing.loaded_pages, page),
                    fetched_at=now,
                    from_disk=False,
                )
            else:
                entry = FolderCacheEntry(
                    envelopes=envs,
                    total=total,
                    next_page=next_page,
                    loaded_pages=effective_pages,
                    fetched_at=now,
                    from_disk=False,
                )
            self._folder_cache[(account, mailbox)] = entry

        self.disk.save_folder(
            account, mailbox, entry.envelopes, entry.total, entry.next_page, entry.loaded_pages, entry.fetched_at
        )
        return FolderCacheEntry(
            envelopes=list(entry.envelopes),
            total=entry.total,
            next_page=entry.next_page,
            loaded_pages=entry.loaded_pages,
            fetched_at=entry.fetched_at,
            from_disk=False,
        )

    def fetch_accounts_parallel(
        self,
        accounts: list[str],
        mailbox: str,
        page_size: int | None = None,
        on_account_done: Callable[[str, FolderCacheEntry | None, str | None], None] | None = None,
    ) -> tuple[dict[str, FolderCacheEntry], dict[str, str]]:
        """Fetch mailbox across accounts in parallel, streaming each account as it finishes."""
        results: dict[str, FolderCacheEntry] = {}
        errors: dict[str, str] = {}
        if not accounts:
            return results, errors
        with ThreadPoolExecutor(max_workers=min(6, len(accounts))) as pool:
            futs = {
                pool.submit(self.list_envelopes, acct, mailbox, 1, page_size, False, True): acct
                for acct in accounts
            }
            for fut in as_completed(futs):
                acct = futs[fut]
                try:
                    entry = fut.result()
                    results[acct] = entry
                    if on_account_done:
                        on_account_done(acct, entry, None)
                except Exception as exc:
                    err_s = str(exc)
                    errors[acct] = err_s
                    if on_account_done:
                        on_account_done(acct, None, err_s)
        return results, errors

    def search_envelopes(
        self,
        accounts: list[str],
        mailbox: str,
        query: str,
        page: int = 1,
        page_size: int | None = None,
    ) -> tuple[list[Envelope], dict[str, str]]:
        """Server-side pimdir SEARCH across one or more accounts in parallel."""
        ps = page_size or self.page_size
        envelopes: list[Envelope] = []
        errors: dict[str, str] = {}
        clean_q = _sanitize_repl_arg(query.strip())
        if not clean_q:
            return envelopes, errors

        def one(acct: str) -> list[Envelope]:
            data = self._session(acct).run(
                ["envelope", "search", "-m", mailbox, "-p", str(page), "-s", str(ps)],
                positional=[clean_q],
                retryable=True,
            )
            return [Envelope.from_raw(acct, mailbox, e) for e in (data.get("envelopes") or [])]

        with ThreadPoolExecutor(max_workers=min(6, max(1, len(accounts)))) as pool:
            futs = {acct: pool.submit(one, acct) for acct in accounts}
            for acct, fut in futs.items():
                try:
                    envelopes.extend(fut.result())
                except Exception as exc:
                    errors[acct] = str(exc)

        envelopes.sort(key=lambda e: e.timestamp, reverse=True)
        return envelopes, errors

    # --- Message reading (strictly read-only; never passes --seen) ---

    def get_cached_message(self, account: str, mailbox: str, msg_id: str) -> MessageDetail | None:
        key = (account, mailbox, str(msg_id))
        cached = self._msg_cache.get(key)
        if cached is not None:
            return cached
        disk_msg = self.disk.load_message(account, mailbox, str(msg_id))
        if disk_msg is not None:
            self._msg_cache.put(key, disk_msg)
            return disk_msg
        return None

    def read_message(self, account: str, mailbox: str, msg_id: str, force: bool = False) -> MessageDetail:
        key = (account, mailbox, str(msg_id))
        if not force:
            cached = self.get_cached_message(account, mailbox, msg_id)
            if cached is not None:
                return cached
        data = self._session(account).run(
            ["message", "read", "-m", mailbox],
            positional=[str(msg_id)],
            retryable=True,
        )
        detail = MessageDetail.from_raw(account, mailbox, data)
        self._msg_cache.put(key, detail)
        self.disk.save_message(detail)
        return detail

    def read_raw(self, account: str, mailbox: str, msg_id: str, force: bool = False) -> bytes:
        key = (account, mailbox, str(msg_id))
        if not force:
            cached = self._raw_cache.get(key)
            if cached is not None:
                return cached
        data = self._session(account).run(
            ["message", "read", "-m", mailbox, "--raw"],
            positional=[str(msg_id)],
            retryable=True,
        )
        b64 = data.get("data") or ""
        raw_bytes = base64.b64decode(b64) if b64 else b""
        self._raw_cache.put(key, raw_bytes, nbytes=len(raw_bytes))
        return raw_bytes

    def download_attachments(
        self,
        account: str,
        mailbox: str,
        msg_id: str,
        dest_dir: Path,
        part_ids: list[str] | None = None,
        include_inline: bool = False,
    ) -> dict[str, Any]:
        """Download message attachments to local disk (read-only on server)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        args = ["attachment", "download", "-m", mailbox, "-d", str(dest_dir)]
        if include_inline and not part_ids:
            args.append("--inline")
        pos = [str(msg_id)] + ([str(pid) for pid in part_ids] if part_ids else [])
        return self._session(account).run(args, positional=pos, retryable=True)

    # --- Write / Triage operations (gated strictly by read_only=False; NEVER retried!) ---

    def _require_writable(self) -> None:
        if self.read_only:
            raise ReadOnlyError("Read-only mode active. Run :rw to enable flag/archive/move/delete actions.")

    def set_flag(
        self,
        account: str,
        mailbox: str,
        msg_ids: list[str],
        flag: str,
        enable: bool,
    ) -> dict[str, Any]:
        self._require_writable()
        if not msg_ids:
            return {}
        sub = "add" if enable else "remove"
        res = self._session(account).run(
            ["flag", sub, "-m", mailbox, "-f", flag],
            positional=[str(i) for i in msg_ids],
            retryable=False,
        )
        id_set = {str(i) for i in msg_ids}
        updated_envs: list[Envelope] = []
        with self._folder_lock:
            entry = self._folder_cache.get((account, mailbox))
            if entry:
                for env in entry.envelopes:
                    if env.id in id_set:
                        env.set_flag_local(flag, enable)
                        updated_envs.append(env)
        for mid in id_set:
            cached = self._msg_cache.get((account, mailbox, mid))
            if cached is not None:
                cached.envelope.set_flag_local(flag, enable)
        self.disk.update_envelope_flags(account, mailbox, updated_envs)
        return res

    def move_messages(
        self,
        account: str,
        from_mailbox: str,
        to_mailbox: str,
        msg_ids: list[str],
    ) -> dict[str, Any]:
        self._require_writable()
        if not msg_ids:
            return {}
        res = self._session(account).run(
            ["message", "move", "-f", from_mailbox, "-t", to_mailbox],
            positional=[str(i) for i in msg_ids],
            retryable=False,
        )
        id_set = {str(i) for i in msg_ids}
        with self._folder_lock:
            entry = self._folder_cache.get((account, from_mailbox))
            if entry:
                entry.envelopes = [e for e in entry.envelopes if e.id not in id_set]
                if entry.total is not None:
                    entry.total = max(0, entry.total - len(id_set))
            self._folder_cache.pop((account, to_mailbox), None)
        for mid in id_set:
            self._msg_cache.pop((account, from_mailbox, mid))
            self._raw_cache.pop((account, from_mailbox, mid))
        self.disk.delete_envelopes(account, from_mailbox, list(id_set))
        return res

    def delete_messages(
        self,
        account: str,
        mailbox: str,
        msg_ids: list[str],
    ) -> dict[str, Any]:
        self._require_writable()
        if not msg_ids:
            return {}
        res = self._session(account).run(
            ["message", "delete", "-m", mailbox],
            positional=[str(i) for i in msg_ids],
            retryable=False,
        )
        id_set = {str(i) for i in msg_ids}
        trash_name = self.resolve_mailbox_for_role(account, "trash")
        with self._folder_lock:
            entry = self._folder_cache.get((account, mailbox))
            if entry:
                entry.envelopes = [e for e in entry.envelopes if e.id not in id_set]
                if entry.total is not None:
                    entry.total = max(0, entry.total - len(id_set))
            self._folder_cache.pop((account, trash_name), None)
        for mid in id_set:
            self._msg_cache.pop((account, mailbox, mid))
            self._raw_cache.pop((account, mailbox, mid))
        self.disk.delete_envelopes(account, mailbox, list(id_set))
        return res
