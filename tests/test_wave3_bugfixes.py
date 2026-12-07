"""Regression tests for final_wave_bugfix_plan.md (Wave 3)."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import auth, main as main_mod
from app.config import Settings
from app.db import Storage
from app.deps import flash_url
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.services import leave as leave_service
from app.services import letters as letters_service
from app.services import payroll as payroll_service


def test_flash_url_preserves_query_before_fragment():
    # Messages no longer travel in the URL (signed one-time cookie); other params still merge.
    assert flash_url("/settings#whatsapp", ok="Saved") == "/settings#whatsapp"
    assert flash_url("/employees/5?tab=docs#documents", err="Oops", period="2026-01") == \
        "/employees/5?tab=docs&period=2026-01#documents"
    assert flash_url("/settings#whatsapp") == "/settings#whatsapp"


def test_letters_bank_columns_and_retention_exit_status(tmp_path: Path):
    s = Storage(Settings(data_dir=tmp_path, secret_key="wave3-secret"))
    s.execute(
        """
        INSERT INTO employees (code, name, department, status, monthly_gross, retention_enabled, account_number, ifsc, bank_name, created_at, updated_at)
        VALUES ('E01', 'Aarav', 'Sales', 'active', 30000, 1, '1234567890', 'HDFC0001234', 'HDFC Bank', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
        """
    )
    emp = s.query_one("SELECT * FROM employees WHERE code = 'E01'")
    ctx = letters_service.build_employee_context(s, emp["id"])
    assert ctx["bank_account"] == "1234567890"
    assert ctx["ifsc"] == "HDFC0001234"

    # Requested exit must flag is_exiting=True in retention analytics
    s.execute(
        """
        INSERT INTO employee_exits (employee_id, exit_type, resignation_date, last_working_day, status, created_at, updated_at)
        VALUES (?, 'resignation', '2026-12-01', '2026-12-31', 'requested', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
        """,
        (emp["id"],),
    )
    analytics = payroll_service.retention_fund_analytics(s)
    assert analytics["exiting_plans_count"] == 1
    assert analytics["records"][0]["is_exiting"] is True


def test_leave_import_nan_rejected_and_accrual_default_used(tmp_path: Path):
    s = Storage(Settings(data_dir=tmp_path, secret_key="wave3-secret"))
    s.set_setting("pl_policy_mode", "accrual")
    s.set_setting("pl_accrual_per_month", "1.25")
    s.execute(
        "INSERT INTO employees (code, name, department, status, created_at, updated_at) VALUES ('E02', 'Neha', 'HR', 'active', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    res_nan = leave_service.import_balances_data(
        s,
        [["Employee Code", "PL", "SL", "CL"], ["E02", "nan", "6", "6"]],
        actor="tester",
    )
    assert any("finite" in e.lower() for e in res_nan["errors"])

    # Exporting balances in accrual mode should use pl_accrual_per_month (1.25), not pl_annual_quota (6.0)
    csv_out = leave_service.export_balances_csv(s, s.settings)
    assert "1.25" in csv_out


def test_rbac_and_dept_scope_on_celebrations_tax_deductions_profile_requests(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="wave3-saas-secret",
        secure_cookies=False,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
    )
    bootstrap_saas(tmp_path, admin_email="owner@fakhri.test", admin_password="OwnerPass123!")
    master = MasterStorage(tmp_path / "master.db")
    ent = master.query_one("SELECT id FROM plans WHERE slug = 'enterprise'")
    provision_tenant(
        master,
        base_settings=settings,
        slug="acme",
        org_name="Acme Corp",
        plan_id=int(ent["id"]),
        admin_name="Acme Admin",
        admin_email="admin@acme.test",
        admin_password="AcmePassword123!",
        status="active",
    )
    acme = master.get_tenant_by_slug("acme")
    ts = Storage(Settings(data_dir=Path(acme["db_path"]).parent, secret_key=settings.secret_key))
    ts.execute(
        "INSERT INTO employees (code, name, department, status, monthly_gross, created_at, updated_at) VALUES ('E10', 'Sam Sales', 'Sales', 'active', 50000, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    ts.execute(
        "INSERT INTO employees (code, name, department, status, monthly_gross, created_at, updated_at) VALUES ('E20', 'Eva Eng', 'Engineering', 'active', 50000, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
    )
    eng_emp = ts.query_one("SELECT id FROM employees WHERE code = 'E20'")

    pw_hash, pw_salt = auth.hash_password("StaffPass123!")
    # Staff user with Sales scope + tax_exits.manage + payroll.manage (NO announcements.manage, NO employees.manage)
    ts.execute(
        """
        INSERT INTO users (username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES ('sales_lead', 'lead@acme.test', ?, ?, 'staff', 'Sales Lead', '["tax_exits.manage","payroll.manage"]', '["Sales"]', 'off', 1, '2026-12-01T00:00:00Z')
        """,
        (pw_hash, pw_salt),
    )

    app = main_mod.create_app(settings)
    with TestClient(app) as client:
        assert client.post(
            "http://acme.localhost/login",
            data={"username": "sales_lead", "password": "StaffPass123!"},
            follow_redirects=False,
        ).status_code == 303

        # Missing announcements.manage / employees.manage -> 403
        assert client.get("http://acme.localhost/celebrations").status_code == 403
        assert client.get("http://acme.localhost/profile-requests").status_code == 403

        # Tax register scoped to Sales (Eva Eng hidden) & cross-dept /tax/employee/{eng} -> 403
        r_tax = client.get("http://acme.localhost/tax")
        assert r_tax.status_code == 200
        assert "Sam Sales" in r_tax.text
        assert "Eva Eng" not in r_tax.text
        assert client.get(f"http://acme.localhost/tax/employee/{eng_emp['id']}").status_code == 403

        # Deductions scoped to Sales & sync-fines blocked for scoped staff
        r_ded = client.get("http://acme.localhost/deductions")
        assert r_ded.status_code == 200
        csrf = re.search(r'name="_csrf" value="([^"]+)"', r_ded.text).group(1)
        assert client.post(
            "http://acme.localhost/deductions/sync-fines",
            data={"_csrf": csrf, "period": "2026-12"},
        ).status_code == 403
