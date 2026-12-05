"""S9: AES-GCM backups, one archive per tenant, tamper and truncation detection."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.config import Settings
from app.platform.backup_offsite import restore_tenant_snapshot, run_tenant_backups
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def test_per_tenant_backup_restores_alone_and_detects_tampering(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("HRMS_BACKUP_KEY", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    master = MasterStorage(data_dir / "master.db")
    master.execute("INSERT INTO plans (slug, name, max_employees) VALUES ('p', 'P', 50)")
    plan_id = master.query_one("SELECT id FROM plans WHERE slug = 'p'")["id"]
    base = Settings(data_dir=data_dir, secret_key="backup-secret")
    for slug in ("one", "two"):
        provision_tenant(master, base, slug=slug, org_name=slug.title(), plan_id=plan_id,
                         admin_name="A", admin_email=f"a@{slug}.test", admin_password="Password123!")
    master.close()

    res = run_tenant_backups(data_dir, "backup-secret")
    assert res["tenants"] == 2 and not res["failed"]
    archive = Path(res["path"]) / "tenants" / "one.fkhr"
    assert archive.read_bytes()[:5] == b"FKHR2"

    out = tmp_path / "restored-one"
    restore_tenant_snapshot(archive, out, "backup-secret")
    users = sqlite3.connect(out / "hrms.db").execute("SELECT username FROM users").fetchall()
    assert ("a@one.test",) in users

    with pytest.raises(Exception):
        restore_tenant_snapshot(archive, tmp_path / "wrong-key", "another-secret")

    data = bytearray(archive.read_bytes())
    data[40] ^= 0xFF
    bad = tmp_path / "tampered.fkhr"
    bad.write_bytes(bytes(data))
    with pytest.raises(ValueError):
        restore_tenant_snapshot(bad, tmp_path / "t1", "backup-secret")

    truncated = tmp_path / "truncated.fkhr"
    truncated.write_bytes(archive.read_bytes()[:13])
    with pytest.raises(ValueError):
        restore_tenant_snapshot(truncated, tmp_path / "t2", "backup-secret")

    # A dedicated backup key is independent of the session secret.
    monkeypatch.setenv("HRMS_BACKUP_KEY", "a-separate-offline-key")
    res2 = run_tenant_backups(data_dir, "backup-secret")
    restore_tenant_snapshot(Path(res2["path"]) / "tenants" / "two.fkhr", tmp_path / "two", "anything")

    # Archives made before HRMS_BACKUP_KEY was set still restore after it is introduced.
    restore_tenant_snapshot(archive, tmp_path / "old-after-key", "backup-secret")
    assert (tmp_path / "old-after-key" / "hrms.db").is_file()
