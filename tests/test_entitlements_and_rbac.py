"""Phase 4 tests: 8-Module Entitlements, 16-Permission RBAC, Dept Scope, OTP Fail-Safe & Ask HR Guard."""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.db import Storage
from app.entitlements import effective_modules
from app.main import create_app
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.rbac import filter_by_dept_scope, resolve_login_otp_recipient


def test_8_module_entitlements_and_ask_hr_guard(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="ent-test-secret", saas_mode=True)
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    master = MasterStorage(tmp_path / "master.db")
    try:
        starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
        res = provision_tenant(
            master,
            settings,
            slug="starter-co",
            org_name="Starter Co",
            plan_id=starter["id"],
            status="active",
            admin_name="Starter Admin",
            admin_email="admin@starter.in",
            admin_password="StarterPassword1!",
        )
        tenant = res["tenant"]
        # Starter plan does NOT include ai_cloud
        assert "ai_cloud" not in effective_modules(tenant)
        assert "core" in effective_modules(tenant)
    finally:
        master.close()

    app = create_app(settings)
    with TestClient(app) as client:
        client.post(
            "/login",
            headers={"Host": "starter-co.hrms.fakhriitservices.com"},
            data={"username": "admin@starter.in", "password": "StarterPassword1!"},
        )
        # Direct POST to Ask HR AI must return 403 on Starter plan!
        ai_resp = client.post(
            "/api/ai-hr/query",
            headers={"Host": "starter-co.hrms.fakhriitservices.com"},
            json={"query": "Show today attendance"},
        )
        assert ai_resp.status_code == 403

        # On Fakhri Enterprise plan, test Ask HR intent RBAC for a restricted staff user
        t_row = app.state.master_db.get_tenant_by_slug("fakhri")
        t_storage, _ = app.state.tenant_pool.get(t_row)
        pw_hash, pw_salt = hash_password("StaffPass123!")
        t_storage.execute(
            """
            INSERT INTO users (
                username, password_hash, salt, role, display_name, active,
                created_at, permissions_json, dept_scope_json, login_otp_mode
            ) VALUES ('att_staff', ?, ?, 'staff', 'Attendance Officer', 1,
                      '2026-01-01T00:00:00', '["attendance.view"]', '["Sales"]', 'off')
            """,
            (pw_hash, pw_salt),
        )
        client.cookies.clear()
        client.post(
            "/login",
            headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"username": "att_staff", "password": "StaffPass123!"},
        )
        import re
        dash_html = client.get("/dashboard", headers={"Host": "fakhri.hrms.fakhriitservices.com"}).text
        m_csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', dash_html) or re.search(r'name="_csrf"\s+value="([^"]+)"', dash_html)
        csrf_tok = m_csrf.group(1) if m_csrf else ""
        # Attendance query allowed
        ok_q = client.post(
            "/api/ai-hr/query",
            headers={"Host": "fakhri.hrms.fakhriitservices.com", "x-csrf-token": csrf_tok},
            json={"query": "Show today attendance"},
        )
        assert ok_q.status_code == 200

        # Salary query blocked by intent RBAC!
        bad_q = client.post(
            "/api/ai-hr/query",
            headers={"Host": "fakhri.hrms.fakhriitservices.com", "x-csrf-token": csrf_tok},
            json={"query": "What is Aarav salary and payroll?"},
        )
        assert bad_q.status_code == 403


def test_dept_scope_and_approver_otp_failsafe(tmp_path):
    s = Storage(Settings(data_dir=tmp_path, db_filename="rbac.db"))
    try:
        rows = [
            {"name": "Aarav", "department": "Sales"},
            {"name": "Isha", "department": "Engineering"},
        ]
        assert len(filter_by_dept_scope(rows, [])) == 2
        assert [r["name"] for r in filter_by_dept_scope(rows, ["Sales"])] == ["Aarav"]

        pw_h, pw_s = hash_password("Pass123!")
        s.execute(
            "INSERT INTO users (username, password_hash, salt, role, active, created_at) "
            "VALUES ('owner', ?, ?, 'admin', 1, '2026-01-01T00:00:00')",
            (pw_h, pw_s),
        )
        s.execute(
            "INSERT INTO users (username, password_hash, salt, role, active, created_at) "
            "VALUES ('inactive_mgr', ?, ?, 'staff', 0, '2026-01-01T00:00:00')",
            (pw_h, pw_s),
        )
        s.execute(
            "INSERT INTO users (username, password_hash, salt, role, active, created_at, login_otp_mode, login_otp_approver_id) "
            "VALUES ('payroll_officer', ?, ?, 'staff', 1, '2026-01-01T00:00:00', 'approver', 2)",
            (pw_h, pw_s),
        )
        staff = s.query_one("SELECT * FROM users WHERE username = 'payroll_officer'")
        # Designated approver (id=2) is inactive -> fail-safe routes OTP to active admin ('owner')!
        recipient = resolve_login_otp_recipient(s, staff)
        assert recipient is not None and recipient["username"] == "owner"
    finally:
        s.close()


def test_router_level_module_and_staff_rbac_enforcement(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="router-rbac-secret", saas_mode=True)
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    master = MasterStorage(tmp_path / "master.db")
    try:
        starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
        provision_tenant(
            master,
            settings,
            slug="starter2",
            org_name="Starter Two",
            plan_id=starter["id"],
            status="active",
            admin_name="Starter Admin",
            admin_email="admin@starter2.in",
            admin_password="StarterPassword1!",
        )
    finally:
        master.close()

    from app.platform.migrate_tenants import migrate_all_tenants

    mig = migrate_all_tenants(tmp_path)
    assert "fakhri" in mig["migrated"] and "starter2" in mig["migrated"] and mig["failed"] == []

    app = create_app(settings)
    with TestClient(app) as client:
        # Starter plan blocks /payroll via Level-1 require_module("payroll")
        client.post(
            "/login",
            headers={"Host": "starter2.hrms.fakhriitservices.com"},
            data={"username": "admin@starter2.in", "password": "StarterPassword1!"},
        )
        assert client.get("/payroll", headers={"Host": "starter2.hrms.fakhriitservices.com"}).status_code == 403

        # Scoped staff on Fakhri with only attendance.view cannot access /payroll or /settings
        t_row = app.state.master_db.get_tenant_by_slug("fakhri")
        t_storage, _ = app.state.tenant_pool.get(t_row)
        pw_h, pw_s = hash_password("StaffPass123!")
        t_storage.execute(
            """
            INSERT INTO users (
                username, password_hash, salt, role, display_name, active,
                created_at, permissions_json, dept_scope_json, login_otp_mode
            ) VALUES ('att_only', ?, ?, 'staff', 'Att Staff', 1,
                      '2026-01-01T00:00:00', '["attendance.view"]', '[]', 'off')
            """,
            (pw_h, pw_s),
        )
        client.cookies.clear()
        client.post(
            "/login",
            headers={"Host": "fakhri.hrms.fakhriitservices.com"},
            data={"username": "att_only", "password": "StaffPass123!"},
        )
        assert client.get("/attendance", headers={"Host": "fakhri.hrms.fakhriitservices.com"}).status_code == 200
        assert client.get("/payroll", headers={"Host": "fakhri.hrms.fakhriitservices.com"}).status_code == 403
        assert client.get("/settings", headers={"Host": "fakhri.hrms.fakhriitservices.com"}).status_code == 403
