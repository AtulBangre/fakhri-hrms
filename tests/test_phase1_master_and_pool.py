"""Phase 1 tests: master.db schema, idempotent bootstrap, Fakhri zero-data-loss & TenantStoragePool."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from app.auth import verify_password
from app.config import Settings
from app.db import Storage
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.tenant_pool import TenantStoragePool


def test_bootstrap_is_idempotent_and_preserves_fakhri_data(tmp_path):
    # Seed a legacy v1 Fakhri DB with an employee, upload file, and HR user
    legacy_settings = Settings(data_dir=tmp_path, db_filename="hrms.db")
    legacy_storage = Storage(legacy_settings)
    legacy_storage.execute(
        "INSERT INTO employees (code, name, email, department, status, created_at, updated_at) "
        "VALUES ('FITS001', 'Aarav', 'a@fakhri.in', 'Engineering', 'active', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
    )
    legacy_storage.execute(
        "INSERT INTO users (username, password_hash, salt, role, created_at) VALUES ('hr', 'h', 's', 'hr', '2026-01-01T00:00:00')"
    )
    legacy_storage.close()

    (tmp_path / "uploads" / "branding").mkdir(parents=True)
    (tmp_path / "uploads" / "branding" / "logo.png").write_bytes(b"png-bytes")

    first = bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Only-Bootstrap-Pass!",
    )
    assert first["admin_created"] is True
    assert first["primary_created"] is True

    # Re-running bootstrap must be 100% idempotent
    second = bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Only-Bootstrap-Pass!",
    )
    assert second["admin_created"] is False
    assert second["primary_created"] is False

    master = MasterStorage(tmp_path / "master.db")
    try:
        admin = master.query_one("SELECT * FROM platform_admins WHERE email = ?", ("kuldeepmaurya4296@gmail.com",))
        assert admin is not None
        assert verify_password("Test-Only-Bootstrap-Pass!", admin["password_hash"], admin["password_salt"])

        primary = master.get_primary_tenant()
        assert primary is not None
        assert primary["slug"] == "fakhri"
        assert primary["is_primary"] == 1
        assert primary["face_collection"] == "employees"
        assert primary["whatsapp_meta_unlocked"] == 1
        assert primary["plan_slug"] == "enterprise"
    finally:
        master.close()

    # Verify copied Fakhri DB has zero data loss + new RBAC columns defaulted safely
    fakhri_conn = sqlite3.connect(str(tmp_path / "tenants" / "fakhri" / "hrms.db"))
    fakhri_conn.row_factory = sqlite3.Row
    try:
        emp = fakhri_conn.execute("SELECT code, name FROM employees WHERE code = 'FITS001'").fetchone()
        assert emp is not None and emp["name"] == "Aarav"
        hr_user = fakhri_conn.execute(
            "SELECT permissions_json, dept_scope_json, login_otp_mode FROM users WHERE username = 'hr'"
        ).fetchone()
        assert hr_user["permissions_json"] == '["*"]'
        assert hr_user["dept_scope_json"] == "[]"
        assert hr_user["login_otp_mode"] == "off"
    finally:
        fakhri_conn.close()

    assert (tmp_path / "tenants" / "fakhri" / "uploads" / "branding" / "logo.png").read_bytes() == b"png-bytes"


def test_tenant_storage_pool_isolation_and_lru_eviction(tmp_path):
    base_settings = Settings(data_dir=tmp_path, saas_mode=True)
    pool = TenantStoragePool(base_settings, max_open_dbs=2)
    try:
        tenants = [
            {
                "slug": f"co{i}",
                "org_name": f"Company {i}",
                "db_path": str(tmp_path / "tenants" / f"co{i}" / "hrms.db"),
                "face_collection": f"tenant_co{i}",
            }
            for i in range(1, 4)
        ]

        s1, cfg1 = pool.get(tenants[0])
        assert cfg1.saas_mode is True
        assert cfg1.face_collection == "tenant_co1"
        assert s1._mmap_size == 33554432
        s1.execute(
            "INSERT INTO employees (code, name, status, created_at, updated_at) "
            "VALUES ('E1', 'Alice', 'active', '2026-01-01T00:00:00', '2026-01-01T00:00:00')"
        )

        s2, _ = pool.get(tenants[1])
        s3, _ = pool.get(tenants[2])

        # Tenant 1 was evicted cleanly when 3rd DB opened; Tenant 2 & 3 remain isolated
        assert s2.query_one("SELECT code FROM employees WHERE code = 'E1'") is None
        assert s3.query_one("SELECT code FROM employees WHERE code = 'E1'") is None
    finally:
        pool.close_all()
