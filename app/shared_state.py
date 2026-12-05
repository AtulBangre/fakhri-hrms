"""Process-shared security state: rate limits, lockouts, single-use tokens and short-lived values.

Everything here used to live in Python dictionaries, which meant that with
``uvicorn --workers N`` every limit was multiplied by N, a single-use token could be
replayed once per worker, and a restart wiped every lockout. The store is a small
SQLite file (``<data_dir>/shared_state.db``) opened by every worker, so all of them
see the same counters. It is deliberately separate from ``master.db`` and the tenant
databases so the frequent small writes never contend with business data.

Call :func:`configure` once at start-up. Until then (unit tests, scripts) an in-memory
database is used, which behaves exactly the same inside one process.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hits (
    key TEXT NOT NULL,
    at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hits_key_at ON hits(key, at);
CREATE TABLE IF NOT EXISTS once (
    key TEXT PRIMARY KEY,
    exp REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    exp   REAL NOT NULL
);
"""

#: Rows older than this are purged regardless of their own window.
_MAX_WINDOW_SECONDS = 86400


class SharedState:
    """Tiny SQLite-backed store shared by every worker process."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path) if path else ":memory:"
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=10, isolation_level=None)
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=10000;")
        self._conn.executescript(_SCHEMA)
        self._ops = 0
        self.closed = False

    # ------------------------------------------------------------ internals
    def _maybe_purge(self, now: float) -> None:
        self._ops += 1
        if self._ops % 200:
            return
        self._conn.execute("DELETE FROM hits WHERE at < ?", (now - _MAX_WINDOW_SECONDS,))
        self._conn.execute("DELETE FROM once WHERE exp < ?", (now,))
        self._conn.execute("DELETE FROM kv WHERE exp < ?", (now,))

    # ------------------------------------------------------- sliding windows
    def count(self, key: str, window_seconds: float) -> int:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM hits WHERE key = ? AND at > ?", (key, now - window_seconds)
            ).fetchone()
        return int(row[0] if row else 0)

    def hit(self, key: str, window_seconds: float) -> int:
        """Record one event for ``key`` and return how many fall inside the window (including it)."""
        now = time.time()
        with self._lock:
            self._conn.execute("INSERT INTO hits (key, at) VALUES (?, ?)", (key, now))
            row = self._conn.execute(
                "SELECT COUNT(*) FROM hits WHERE key = ? AND at > ?", (key, now - window_seconds)
            ).fetchone()
            self._maybe_purge(now)
        return int(row[0] if row else 0)

    def allow(self, key: str, *, limit: int, window_seconds: float) -> bool:
        """Count this attempt and say whether it is within ``limit`` per window."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM hits WHERE key = ? AND at > ?", (key, now - window_seconds)
            ).fetchone()
            current = int(row[0] if row else 0)
            if current >= limit:
                return False
            self._conn.execute("INSERT INTO hits (key, at) VALUES (?, ?)", (key, now))
            self._maybe_purge(now)
        return True

    def clear(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM hits WHERE key = ?", (key,))

    # ---------------------------------------------------- single-use tokens
    def consume_once(self, key: str, expires_at: float) -> bool:
        """Mark ``key`` used. ``True`` the first time, ``False`` on every replay (any worker)."""
        now = time.time()
        with self._lock:
            self._conn.execute("DELETE FROM once WHERE key = ? AND exp < ?", (key, now))
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO once (key, exp) VALUES (?, ?)", (key, max(float(expires_at), now + 60))
            )
            self._maybe_purge(now)
        return cur.rowcount == 1

    # ----------------------------------------------------- short-lived values
    def put(self, key: str, value: Any, ttl_seconds: float) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv (key, value, exp) VALUES (?, ?, ?)",
                (key, json.dumps(value), now + ttl_seconds),
            )
            self._maybe_purge(now)

    def get(self, key: str) -> Any | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT value, exp FROM kv WHERE key = ?", (key,)).fetchone()
        if row is None or float(row[1]) < now:
            return None
        return json.loads(row[0])

    def pop(self, key: str) -> Any | None:
        now = time.time()
        with self._lock:
            row = self._conn.execute("SELECT value, exp FROM kv WHERE key = ?", (key,)).fetchone()
            self._conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        if row is None or float(row[1]) < now:
            return None
        return json.loads(row[0])

    def close(self) -> None:
        with self._lock:
            self.closed = True
            try:
                self._conn.close()
            except sqlite3.Error:
                pass


_STORE_LOCK = threading.Lock()
_STORE: SharedState | None = None


def configure(path: str | Path | None) -> SharedState:
    """Point the process-wide store at ``path`` (``None`` = private in-memory store)."""
    global _STORE
    with _STORE_LOCK:
        if _STORE is not None and not _STORE.closed and _STORE.path == (str(path) if path else ":memory:"):
            return _STORE
        old = _STORE
        _STORE = SharedState(path)
        if old is not None:
            old.close()
        return _STORE


def store() -> SharedState:
    global _STORE
    if _STORE is None or _STORE.closed:
        with _STORE_LOCK:
            if _STORE is None or _STORE.closed:
                # Re-open the same file after a shutdown/restart inside one process (tests, reloads).
                _STORE = SharedState(None if _STORE is None or _STORE.path == ":memory:" else _STORE.path)
    return _STORE
