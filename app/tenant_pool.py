"""Thread-safe LRU pool of per-tenant ``Storage`` instances.

Rules that keep this safe under load:

* **Never close a database someone is using.** Requests ``acquire()`` an entry and
  ``release()`` it when the response is done. An entry that is evicted (LRU) or
  invalidated (plan/settings change) is *retired*: it leaves the pool at once, so new
  requests get a fresh one, but it is closed only after its last user releases it and a
  short grace period has passed (covers background users that call ``get()``).
* **One slow tenant never blocks the others.** Opening a database (schema checks and
  migrations) happens under a per-tenant lock, not the pool-wide lock.
* **Host lookups are cached briefly** so a request does not query ``master.db`` every
  time; any invalidation clears the cache, so suspensions and plan changes apply at once.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Storage

#: Retired databases stay open at least this long for background users of ``get()``.
RETIRE_GRACE_SECONDS = 30.0
#: Host -> tenant lookups are reused for this long (cleared on every invalidation).
HOST_CACHE_SECONDS = 15.0


class _Entry:
    __slots__ = ("storage", "settings", "refs", "retired_at")

    def __init__(self, storage: Storage, settings: Settings) -> None:
        self.storage = storage
        self.settings = settings
        self.refs = 0
        self.retired_at: float | None = None


class TenantStoragePool:
    """LRU cache of open tenant ``Storage`` objects bounded by ``max_open_dbs``."""

    def __init__(self, base_settings: Settings, max_open_dbs: int = 32) -> None:
        self._base_settings = base_settings
        self._max_open_dbs = max(1, int(max_open_dbs))
        self._lock = threading.RLock()
        self._pool: OrderedDict[str, _Entry] = OrderedDict()
        self._retired: list[_Entry] = []
        self._slug_locks: dict[str, threading.Lock] = {}
        self._host_cache: dict[str, tuple[float, str, dict[str, Any] | None]] = {}

    # ------------------------------------------------------------- settings
    def build_tenant_settings(self, tenant: dict[str, Any]) -> Settings:
        """Clone base settings with tenant-isolated DB, uploads, and FaceAPI collection."""
        db_path = Path(tenant["db_path"])
        tenant_data_dir = db_path.parent
        host = tenant.get("custom_domain") or f"{tenant['slug']}.{self._base_settings.base_domain}"
        return replace(
            self._base_settings,
            saas_mode=True,
            org_name=tenant["org_name"],
            data_dir=tenant_data_dir,
            db_filename=db_path.name,
            face_collection=tenant["face_collection"],
            waha_session=tenant["slug"],
            public_base_url=f"https://{host}",
        )

    # ------------------------------------------------------------- lifecycle
    def _retire(self, entry: _Entry) -> None:
        """Take ``entry`` out of service; it is closed once idle (caller holds ``_lock``)."""
        entry.retired_at = time.monotonic()
        self._retired.append(entry)

    def _sweep(self) -> None:
        """Close retired entries nobody uses any more (caller holds ``_lock``)."""
        if not self._retired:
            return
        now = time.monotonic()
        keep: list[_Entry] = []
        for entry in self._retired:
            if entry.refs <= 0 and now - (entry.retired_at or now) >= RETIRE_GRACE_SECONDS:
                try:
                    entry.storage.close()
                except Exception:
                    pass
            else:
                keep.append(entry)
        self._retired = keep

    def _entry(self, tenant: dict[str, Any]) -> _Entry:
        slug = tenant["slug"]
        with self._lock:
            entry = self._pool.get(slug)
            if entry is not None:
                self._pool.move_to_end(slug)
                return entry
            slug_lock = self._slug_locks.setdefault(slug, threading.Lock())
        with slug_lock:
            with self._lock:
                entry = self._pool.get(slug)
                if entry is not None:
                    self._pool.move_to_end(slug)
                    return entry
            # Opening (schema + migrations) runs outside the pool-wide lock.
            tenant_settings = self.build_tenant_settings(tenant)
            entry = _Entry(Storage(tenant_settings), tenant_settings)
            with self._lock:
                self._pool[slug] = entry
                while len(self._pool) > self._max_open_dbs:
                    _, evicted = self._pool.popitem(last=False)
                    self._retire(evicted)
                self._sweep()
            return entry

    def get(self, tenant: dict[str, Any]) -> tuple[Storage, Settings]:
        """Short-lived use (background jobs, platform pages). Not reference counted."""
        entry = self._entry(tenant)
        return entry.storage, entry.settings

    def acquire(self, tenant: dict[str, Any]) -> _Entry:
        """Reference-counted use for the length of one request; pair with :meth:`release`."""
        while True:
            entry = self._entry(tenant)
            with self._lock:
                if entry.retired_at is None:
                    entry.refs += 1
                    return entry

    def release(self, entry: _Entry) -> None:
        with self._lock:
            entry.refs = max(0, entry.refs - 1)
            if entry.retired_at is not None:
                self._sweep()

    def invalidate(self, slug: str) -> None:
        """Drop cached settings/storage for ``slug`` so metadata or plan changes take effect immediately."""
        with self._lock:
            entry = self._pool.pop(slug, None)
            if entry is not None:
                self._retire(entry)
            self._host_cache.clear()
            self._sweep()

    def close_all(self) -> None:
        with self._lock:
            for entry in list(self._pool.values()) + self._retired:
                try:
                    entry.storage.close()
                except Exception:
                    pass
            self._pool.clear()
            self._retired.clear()
            self._host_cache.clear()

    # ------------------------------------------------------------ host cache
    def cached_host(self, host: str) -> tuple[str, dict[str, Any] | None] | None:
        with self._lock:
            hit = self._host_cache.get(host)
            if hit is None or time.monotonic() - hit[0] > HOST_CACHE_SECONDS:
                return None
            return hit[1], hit[2]

    def remember_host(self, host: str, kind: str, tenant: dict[str, Any] | None) -> None:
        with self._lock:
            if len(self._host_cache) > 5000:
                self._host_cache.clear()
            self._host_cache[host] = (time.monotonic(), kind, tenant)

    def clear_host_cache(self) -> None:
        with self._lock:
            self._host_cache.clear()

    @property
    def open_count(self) -> int:
        with self._lock:
            return len(self._pool)
