"""Phase 5 tests: 32-tenant pool scale/memory check and encrypted DR backup-restore drill."""

from __future__ import annotations

import sqlite3

from app.config import Settings
from app.platform.backup_offsite import create_encrypted_snapshot, restore_encrypted_snapshot
from app.platform.bootstrap import bootstrap_saas
from app.tenant_pool import TenantStoragePool


def test_32_tenant_pool_scale_and_encrypted_backup_restore_drill(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="scale-dr-secret", saas_mode=True)
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )

    pool = TenantStoragePool(settings, max_open_dbs=32)
    try:
        for i in range(1, 33):
            t = {
                "slug": f"t{i:02d}",
                "org_name": f"Tenant {i}",
                "db_path": str(tmp_path / "tenants" / f"t{i:02d}" / "hrms.db"),
                "face_collection": f"tenant_t{i:02d}",
            }
            s, _ = pool.get(t)
            assert s._mmap_size == 33554432
            assert s.query_one("SELECT 1 AS ok")["ok"] == 1
    finally:
        pool.close_all()

    # Encrypted DR backup + restore drill
    enc_path = tmp_path / "backups" / "daily.fkhr"
    stats = create_encrypted_snapshot(tmp_path, enc_path, settings.secret_key)
    assert stats["databases_backed_up"] >= 1
    assert stats["encrypted_bytes"] > 100

    restored_dir = tmp_path / "restored"
    restore_encrypted_snapshot(enc_path, restored_dir, settings.secret_key)
    conn = sqlite3.connect(str(restored_dir / "master.db"))
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        row = conn.execute("SELECT slug FROM tenants WHERE is_primary = 1").fetchone()
        assert row is not None and row[0] == "fakhri"
    finally:
        conn.close()
