"""Offline staged batch schema migrator across all registered SaaS tenants."""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from ..config import Settings
from ..db import Storage
from .master_db import MasterStorage


def migrate_all_tenants(data_dir: Path, *, backup_before: bool = True) -> dict[str, Any]:
    """Run ``Storage._migrate()`` across every tenant DB with optional pre-migration backup."""
    data_dir = Path(data_dir)
    master = MasterStorage(data_dir / "master.db")
    migrated: list[str] = []
    failed: list[dict[str, str]] = []
    try:
        tenants = master.query("SELECT * FROM tenants ORDER BY is_primary DESC, id ASC")
        for t in tenants:
            db_path = Path(t["db_path"])
            if not db_path.exists():
                continue
            try:
                if backup_before:
                    bak = db_path.with_suffix(".pre_migrate.bak")
                    src_c = sqlite3.connect(str(db_path))
                    dst_c = sqlite3.connect(str(bak))
                    try:
                        src_c.backup(dst_c)
                    finally:
                        dst_c.close()
                        src_c.close()
                s = Storage(Settings(data_dir=db_path.parent, db_filename=db_path.name, saas_mode=True))
                s.set_setting("schema_version", "v2_saas")
                s.close()
                migrated.append(t["slug"])
            except Exception as exc:
                failed.append({"slug": t["slug"], "error": str(exc)})
    finally:
        master.close()
    return {"migrated": migrated, "failed": failed}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Batch-migrate all tenant SQLite databases.")
    parser.add_argument("--data-dir", default=str(Settings().data_dir))
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args()
    print(json.dumps(migrate_all_tenants(Path(args.data_dir), backup_before=not args.no_backup), indent=2))
