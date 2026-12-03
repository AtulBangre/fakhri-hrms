"""Thread-safe LRU pool of per-tenant ``Storage`` instances."""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Storage


class TenantStoragePool:
    """LRU cache of open tenant ``Storage`` objects bounded by ``max_open_dbs``."""

    def __init__(self, base_settings: Settings, max_open_dbs: int = 32) -> None:
        self._base_settings = base_settings
        self._max_open_dbs = max(1, int(max_open_dbs))
        self._lock = threading.RLock()
        self._pool: OrderedDict[str, tuple[Storage, Settings]] = OrderedDict()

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

    def get(self, tenant: dict[str, Any]) -> tuple[Storage, Settings]:
        slug = tenant["slug"]
        with self._lock:
            entry = self._pool.get(slug)
            if entry is not None:
                self._pool.move_to_end(slug)
                return entry

            tenant_settings = self.build_tenant_settings(tenant)
            storage = Storage(tenant_settings)
            self._pool[slug] = (storage, tenant_settings)

            while len(self._pool) > self._max_open_dbs:
                self._pool.popitem(last=False)

            return storage, tenant_settings

    def invalidate(self, slug: str) -> None:
        """Drop cached settings/storage for ``slug`` so metadata or plan changes take effect immediately."""
        with self._lock:
            self._pool.pop(slug, None)

    def close_all(self) -> None:
        with self._lock:
            for storage, _ in self._pool.values():
                try:
                    storage.close()
                except Exception:
                    pass
            self._pool.clear()
