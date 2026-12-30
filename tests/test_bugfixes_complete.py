"""Regression tests for all bugfixes in complete_bugfix_plan.md."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import auth, main as main_mod, pdf as pdf_mod, uploads
from app.config import Settings
from app.platform.auth import generate_totp_secret
from app.platform.billing import create_razorpay_order
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.platform.routes import create_platform_app
from app.db import Storage


def _totp_now(secret: str) -> str:
    import base64, hmac, struct, time
    key = base64.b32decode(secret.upper() + "=" * ((8 - len(secret) % 8) % 8))
    counter = int(time.time()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


def _make_saas_client(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="test-secret-key-for-bugfixes",
        secure_cookies=False,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
    )
    bootstrap_saas(
        tmp_path,
        admin_email="owner@fakhri.test",
        admin_password="OwnerPass123!",
    )
    master = MasterStorage(tmp_path / "master.db")
    plan = master.query_one("SELECT id FROM plans WHERE slug = 'enterprise'")
    provision_tenant(
        master,
        base_settings=settings,
        slug="acme",
        org_name="Acme Corp",
        plan_id=int(plan["id"]),
        admin_name="Acme Admin",
        admin_email="admin@acme.test",
        admin_password="AcmePassword123!",
        status="active",
    )
    app = main_mod.create_app(settings)
    return app, master, settings


def test_login_otp_flow_and_fail_closed_without_email(tmp_path: Path):
    app, master, settings = _make_saas_client(tmp_path)
    tenant = master.get_tenant_by_slug("acme")
    ts = Storage(Settings(data_dir=Path(tenant["db_path"]).parent, secret_key=settings.secret_key))

    # 1. Create staff user with login_otp_mode='self' and NO email -> must fail closed (403)
    pw_hash, pw_salt = auth.hash_password("StaffPass123!")
    ts.execute(
        """
        INSERT INTO users (username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES ('staff_noemail', NULL, ?, ?, 'staff', 'No Email Staff', '["*"]', '[]', 'self', 1, '2026-12-03T00:00:00Z')
        """,
        (pw_hash, pw_salt),
    )
    with TestClient(app) as client:
        r_fail = client.post(
            "http://acme.localhost/login",
            data={"username": "staff_noemail", "password": "StaffPass123!"},
            follow_redirects=False,
        )
        assert r_fail.status_code == 403
        assert "no email is configured" in r_fail.text.lower()

        # 2. Staff user WITH email -> redirects to /login/otp and renders standalone page (no 500)
        ts.execute("UPDATE users SET email = 'staff@acme.test' WHERE username = 'staff_noemail'")
        r_login = client.post(
            "http://acme.localhost/login",
            data={"username": "staff_noemail", "password": "StaffPass123!"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        assert r_login.headers["location"] == "/login/otp"

        r_otp_page = client.get("http://acme.localhost/login/otp")
        assert r_otp_page.status_code == 200
        assert "Two-Step Login Verification" in r_otp_page.text

        # Read OTP from notification outbox and verify
        notif = ts.query_one("SELECT body FROM notifications WHERE category = 'login_otp' ORDER BY id DESC LIMIT 1")
        assert notif is not None
        m = re.search(r">(\d{6})<", notif["body"]) or re.search(r"(\d{6})", notif["body"])
        assert m is not None
        r_verify = client.post(
            "http://acme.localhost/login/otp",
            data={"code": m.group(1)},
            follow_redirects=False,
        )
        assert r_verify.status_code == 303
        assert r_verify.headers["location"] == "/dashboard"


def test_staff_rbac_empty_approver_and_supabase_saas_block(tmp_path: Path):
    app, master, settings = _make_saas_client(tmp_path)
    tenant = master.get_tenant_by_slug("acme")
    ts = Storage(Settings(data_dir=Path(tenant["db_path"]).parent, secret_key=settings.secret_key))
    pw_hash, pw_salt = auth.hash_password("StaffPass123!")
    ts.execute(
        """
        INSERT INTO users (username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES ('hr_staff', 'hrstaff@acme.test', ?, ?, 'staff', 'HR Staff', '["employees.view"]', '["Sales"]', 'off', 1, '2026-12-03T00:00:00Z')
        """,
        (pw_hash, pw_salt),
    )
    staff_row = ts.query_one("SELECT id FROM users WHERE username = 'hr_staff'")

    with TestClient(app) as client:
        # Sign in as tenant admin
        r_adm = client.post(
            "http://acme.localhost/login",
            data={"username": "admin@acme.test", "password": "AcmePassword123!"},
            follow_redirects=False,
        )
        assert r_adm.status_code == 303
        r_set = client.get("http://acme.localhost/settings")
        assert r_set.status_code == 200
        assert 'id="supabase"' not in r_set.text
        csrf_match = re.search(r'name="_csrf" value="([^"]+)"', r_set.text)
        assert csrf_match is not None
        csrf = csrf_match.group(1)

        # Save RBAC with empty login_otp_approver_id="" (Auto) -> must return 200 JSON, not 422
        r_rbac = client.post(
            f"http://acme.localhost/settings/users/{staff_row['id']}/rbac",
            data={
                "_csrf": csrf,
                "role": "staff",
                "permissions": ["employees.view"],
                "dept_scope": ["Sales"],
                "login_otp_mode": "approver",
                "login_otp_approver_id": "",
            },
        )
        assert r_rbac.status_code == 200
        assert r_rbac.json()["ok"] is True
        assert r_rbac.json()["login_otp_approver_id"] is None

        # Supabase test/sync routes must be blocked (403) in SaaS mode
        assert client.post("http://acme.localhost/settings/supabase/test", data={"_csrf": csrf}).status_code == 403
        assert client.post("http://acme.localhost/settings/supabase/sync", data={"_csrf": csrf}).status_code == 403


def test_dept_scope_enforcement_across_routes(tmp_path: Path):
    app, master, settings = _make_saas_client(tmp_path)
    tenant = master.get_tenant_by_slug("acme")
    ts = Storage(Settings(data_dir=Path(tenant["db_path"]).parent, secret_key=settings.secret_key))

    # Create two employees in different departments
    ts.execute(
        "INSERT INTO employees (code, name, department, status, monthly_gross, created_at, updated_at) VALUES ('E001', 'Alice Sales', 'Sales', 'active', 30000, '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')"
    )
    ts.execute(
        "INSERT INTO employees (code, name, department, status, monthly_gross, created_at, updated_at) VALUES ('E002', 'Bob Eng', 'Engineering', 'active', 40000, '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')"
    )
    emp_eng = ts.query_one("SELECT id FROM employees WHERE code = 'E002'")

    pw_hash, pw_salt = auth.hash_password("StaffPass123!")
    ts.execute(
        """
        INSERT INTO users (username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES ('sales_mgr', 'sales@acme.test', ?, ?, 'staff', 'Sales Mgr', '["*"]', '["Sales"]', 'off', 1, '2026-12-03T00:00:00Z')
        """,
        (pw_hash, pw_salt),
    )

    with TestClient(app) as client:
        r_login = client.post(
            "http://acme.localhost/login",
            data={"username": "sales_mgr", "password": "StaffPass123!"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303

        # Quick search must only return Alice Sales, never Bob Eng
        r_qs = client.get("http://acme.localhost/api/quick-search?q=E00")
        assert r_qs.status_code == 200
        codes = [e["code"] for e in r_qs.json()["employees"]]
        assert "E001" in codes
        assert "E002" not in codes

        # Attendance register must filter out Bob Eng
        r_reg = client.get("http://acme.localhost/attendance/register")
        assert r_reg.status_code == 200
        assert "Alice Sales" in r_reg.text
        assert "Bob Eng" not in r_reg.text

        # Disbursing loan for Engineering employee must fail with 403
        r_loans = client.get("http://acme.localhost/loans")
        assert r_loans.status_code == 200
        csrf = re.search(r'name="_csrf" value="([^"]+)"', r_loans.text).group(1)
        r_loan_post = client.post(
            "http://acme.localhost/loans",
            data={
                "_csrf": csrf,
                "employee_id": emp_eng["id"],
                "loan_type": "salary_advance",
                "principal_amount": "5000",
                "monthly_emi": "1000",
                "disbursed_on": "2026-12-01",
            },
        )
        assert r_loan_post.status_code == 403


def test_platform_totp_confirm_and_misc_fixes(tmp_path: Path):
    _, master, settings = _make_saas_client(tmp_path)
    plat_client = TestClient(create_platform_app(settings, master))

    # Login to Platform Portal
    r_in = plat_client.post(
        "/login",
        data={"email": "owner@fakhri.test", "password": "OwnerPass123!"},
        follow_redirects=False,
    )
    assert r_in.status_code == 303

    r_acc = plat_client.get("/account")
    assert r_acc.status_code == 200
    csrf = re.search(r'name="_csrf" value="([^"]+)"', r_acc.text).group(1)

    # Enable TOTP -> must NOT persist totp_secret until confirmed!
    r_en = plat_client.post("/account/totp/enable", data={"_csrf": csrf}, follow_redirects=False)
    assert r_en.status_code == 303
    admin_row = master.query_one("SELECT totp_secret FROM platform_admins WHERE email = 'owner@fakhri.test'")
    assert not admin_row["totp_secret"]

    r_acc2 = plat_client.get("/account")
    sec_match = re.search(r'<code[^>]*>([A-Z2-7]+)</code>', r_acc2.text)
    assert sec_match is not None
    sec = sec_match.group(1)

    # Wrong code fails
    r_bad = plat_client.post(
        "/account/totp/confirm",
        data={"_csrf": csrf, "totp_code": "000000"},
        follow_redirects=False,
    )
    assert r_bad.status_code == 303
    assert "Invalid" in r_bad.headers["location"]

    # Valid code activates TOTP
    r_ok = plat_client.post(
        "/account/totp/confirm",
        data={"_csrf": csrf, "totp_code": _totp_now(sec)},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    admin_row2 = master.query_one("SELECT totp_secret FROM platform_admins WHERE email = 'owner@fakhri.test'")
    assert admin_row2["totp_secret"] == sec

    # Razorpay zero-amount guard
    try:
        create_razorpay_order(key_id="rzp_test", key_secret="secret", amount_inr=0, receipt="r1")
        assert False, "Expected ValueError for zero amount"
    except ValueError as exc:
        assert "greater than zero" in str(exc)

    # upload_dir allows branding & letters
    assert uploads.upload_dir(settings, "branding").exists()
    assert uploads.upload_dir(settings, "letters").exists()

    # verify_url uses ?number=
    doc = pdf_mod.payslip_document(
        {"employee_id": 1, "period": "2026-12", "payslip_number": "FH-2026-001", "net": 10000, "gross": 10000},
        org_name="Acme",
        period_label="December 2026",
        settings=settings,
    )
    assert "?number=FH-2026-001" in doc["verify_url"]


def test_hr_login_otp_resolves_username_email_and_copies_admin(tmp_path: Path):
    """When HR has NULL users.email but an email username, OTP goes to HR's own email AND active admin."""
    from fastapi import FastAPI, Request
    from app.routes.auth_routes import _issue_login_otp_challenge, _resolve_otp_email_target
    from app.db import Storage

    settings = Settings(data_dir=tmp_path, saas_mode=False, secret_key="test-secret-key-0123456789")
    s = Storage(settings)
    s.execute("DELETE FROM users")
    s.execute(
        """
        INSERT INTO users (id, username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES
          (1, 'hr@company.test', NULL, 'h', 's', 'hr', 'HR', '{}', '[]', 'off', 1, '2026-01-01T00:00:00Z'),
          (2, 'admin@company.test', 'admin@company.test', 'h', 's', 'admin', 'Admin', '{}', '[]', 'off', 1, '2026-01-01T00:00:00Z')
        """
    )
    hr_user = s.query_one("SELECT * FROM users WHERE id = 1")
    target, masked = _resolve_otp_email_target(s, hr_user)
    assert target == "hr@company.test"
    assert "h***@company.test" in masked

    app = FastAPI()
    app.state.settings = settings
    app.state.master_db = None

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/login",
        "headers": [],
        "app": app,
        "client": ("127.0.0.1", 12345),
    }
    req = Request(scope)
    resp = _issue_login_otp_challenge(
        req,
        storage=s,
        t_settings=settings,
        base_settings=settings,
        user=hr_user,
        tenant_slug="fakhri",
        org_name="Fakhri",
        next_url="/dashboard",
        centralized=True,
    )
    assert resp.status_code == 303
    rows = s.query("SELECT recipient FROM notifications WHERE category = 'login_otp' ORDER BY id ASC")
    assert [r["recipient"] for r in rows] == ["hr@company.test", "admin@company.test"]


def test_employee_profile_completeness_and_filters(tmp_path: Path):
    """Profile completeness detects missing fields and filters incomplete vs complete employees."""
    from app.db import Storage
    from app.services import employees as emp_svc

    settings = Settings(data_dir=tmp_path, saas_mode=False, secret_key="test-secret-key-0123456789")
    s = Storage(settings)
    now = "2026-12-16T00:00:00Z"
    s.execute(
        """
        INSERT INTO employees (
            code, name, email, phone, face_id, department, designation, joined_on,
            date_of_birth, bank_name, account_number, ifsc, pan, aadhaar_last4,
            address, emergency_contact, status, monthly_gross, created_at, updated_at
        ) VALUES
          ('E01', 'Complete Emp', 'e1@test.com', '9999999991', 'face1', 'IT', 'Dev', '2025-01-01',
           '1995-05-05', 'SBI', '1234567890', 'SBIN0000001', 'ABCDE1234F', '1234',
           'Indore', '9999999992', 'active', 30000, ?, ?),
          ('E02', 'Incomplete Emp', '', '9999999993', NULL, '', 'Teacher', '',
           '', 'SBI', '1234567891', 'SBIN0000001', '', '5678',
           '', '', 'active', 20000, ?, ?)
        """,
        (now, now, now, now),
    )

    complete_emp = emp_svc.get_employee_by_code(s, "E01")
    incomplete_emp = emp_svc.get_employee_by_code(s, "E02")
    c1 = emp_svc.employee_profile_completeness(complete_emp)
    c2 = emp_svc.employee_profile_completeness(incomplete_emp)

    assert c1["is_complete"] is True
    assert c1["percent"] == 100
    assert c1["missing_count"] == 0

    assert c2["is_complete"] is False
    assert c2["missing_count"] == 8
    assert "Email" in c2["missing_labels"]
    assert "Face" in c2["missing_labels"]
    assert "PAN" in c2["missing_labels"]

    st = emp_svc.stats(s)
    assert st["incomplete_profiles"] == 1
    assert emp_svc.count_employees(s, profile="incomplete") == 1
    assert emp_svc.count_employees(s, profile="complete") == 1
    inc_list = emp_svc.list_employees(s, profile="incomplete")
    assert [e["code"] for e in inc_list] == ["E02"]


def test_document_external_link_support_and_validation(tmp_path: Path):
    """Documents support external https URLs, reject unsafe schemes, and delete cleanly."""
    from app.db import Storage
    from app.services import records as rec_svc

    settings = Settings(data_dir=tmp_path, saas_mode=False, secret_key="test-secret-key-0123456789")
    s = Storage(settings)
    now = "2026-12-26T00:00:00Z"
    cur = s.execute(
        "INSERT INTO employees (code, name, status, monthly_gross, created_at, updated_at) VALUES ('D01', 'Doc User', 'active', 15000, ?, ?)",
        (now, now),
    )
    emp_id = cur.lastrowid

    doc = rec_svc.add_document(
        s,
        settings,
        employee_id=emp_id,
        external_url="https://drive.google.com/open?id=abc123",
        category="bank_passbook",
        title="SBI Passbook",
        uploaded_by="hr",
    )
    assert doc["external_url"] == "https://drive.google.com/open?id=abc123"
    assert doc["category"] == "bank_passbook"
    assert doc["size"] == 0

    try:
        rec_svc.add_document(
            s,
            settings,
            employee_id=emp_id,
            external_url="javascript:alert(1)",
            category="pan",
            uploaded_by="hr",
        )
        assert False, "Expected ValueError for javascript: URL"
    except ValueError as exc:
        assert "https://" in str(exc)

    rec_svc.delete_document(s, settings, doc["id"], actor="hr")
    assert rec_svc.list_documents(s, employee_id=emp_id) == []


def test_supabase_saas_sync_schema_validation_and_targets(tmp_path: Path, monkeypatch):
    """sync_database validates target schema names and sync_all_saas targets master + every non-purged tenant."""
    from app.db import Storage
    from app.platform.master_db import MasterStorage
    from app.services import sync_supabase as supa

    settings = Settings(
        data_dir=tmp_path,
        saas_mode=True,
        secret_key="test-secret-key-0123456789",
        supabase_sync_enabled=True,
        supabase_db_url="postgresql://postgres:pw@localhost:5432/postgres",
    )
    ok_bad, msg_bad, _ = supa.sync_database(None, settings, db_path_override=tmp_path / "m.db", schema="bad;drop")
    assert ok_bad is False and "Invalid target schema" in msg_bad

    master = MasterStorage(tmp_path / "master.db")
    plan_row = master.query_one("SELECT id FROM plans ORDER BY id LIMIT 1")
    if not plan_row:
        master.execute(
            "INSERT INTO plans (slug, name, modules_json) VALUES ('starter', 'Starter', '[\"core\"]')"
        )
        plan_row = master.query_one("SELECT id FROM plans ORDER BY id LIMIT 1")
    t_dir = tmp_path / "tenants" / "msb"
    t_settings = Settings(data_dir=t_dir, saas_mode=False, secret_key="test-secret-key-0123456789")
    Storage(t_settings)
    master.execute(
        "INSERT INTO tenants (slug, org_name, status, plan_id, db_path, uploads_dir, face_collection) "
        "VALUES ('msb', 'MSB', 'active', ?, ?, ?, 'tenant_msb')",
        (plan_row["id"], str(t_dir / "hrms.db"), str(t_dir / "uploads")),
    )

    seen_schemas: list[str] = []
    def fake_sync(storage, s, **kwargs):
        seen_schemas.append(kwargs.get("schema", "public"))
        return True, "ok", {"employees": 1}

    monkeypatch.setattr(supa, "sync_database", fake_sync)
    ok, summary, stats = supa.sync_all_saas(master, settings)
    assert ok is True
    assert seen_schemas == ["platform_master", "tenant_msb"]
    assert stats == {"platform_master": 1, "tenant_msb": 1}
