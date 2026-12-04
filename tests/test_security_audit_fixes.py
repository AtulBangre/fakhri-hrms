"""Regression tests for validated SaaS security audit fixes (S1, S2, S3, S4, S6, S7, S8)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.db import Storage, utcnow_iso
from app.main import create_app
from app.platform import auth as plat_auth
from app.platform.billing import record_subscription
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def _csrf_from(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


def test_security_audit_fixes_s1_s2_s3_s4_s6_s7_s8(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")

    settings = Settings(
        data_dir=data_dir,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
        secret_key="security-audit-fixes-secret-key",
        secure_cookies=False,
        razorpay_key_id="rzp_test_123",
        razorpay_key_secret="rzp_secret_123",
    )
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT * FROM plans WHERE slug = 'starter'")
    assert starter is not None

    prov = provision_tenant(
        master,
        settings,
        slug="xss-org",
        org_name='Acme <script>alert("xss")</script> Pvt Ltd',
        plan_id=starter["id"],
        status="active",
        admin_name="Owner HR",
        admin_email="hr@acme.test",
        admin_password="OwnerHrPassword1!",
    )
    tenant = prov["tenant"]
    sub = record_subscription(
        master,
        tenant_id=tenant["id"],
        plan_id=starter["id"],
        billing_cycle="monthly",
        amount_paid_inr=float(starter["monthly_base_inr"]),
        payment_method="manual",
        admin_email="owner@fakhri.test",
    )
    master.close()

    # Seed two staff users in xss-org: one with settings.manage, one with attendance.view only
    t_storage = Storage(Settings(data_dir=Path(tenant["db_path"]).parent, secret_key=settings.secret_key, saas_mode=True))
    try:
        owner_row = t_storage.query_one("SELECT id FROM users WHERE role = 'hr' LIMIT 1")
        assert owner_row is not None
        owner_id = int(owner_row["id"])

        pw_h, pw_s = hash_password("StaffPass123!")
        cur1 = t_storage.execute(
            """
            INSERT INTO users (username, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
            VALUES ('staff_mgr', ?, ?, 'staff', 'Staff Manager', ?, '[]', 'off', 1, ?)
            """,
            (pw_h, pw_s, json.dumps(["settings.manage"]), utcnow_iso()),
        )
        staff_mgr_id = cur1.lastrowid

        cur2 = t_storage.execute(
            """
            INSERT INTO users (username, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
            VALUES ('staff_view', ?, ?, 'staff', 'View Only', ?, '[]', 'off', 1, ?)
            """,
            (pw_h, pw_s, json.dumps(["attendance.view"]), utcnow_iso()),
        )
        staff_view_id = cur2.lastrowid

        t_storage.execute(
            "INSERT INTO employees (code, name, status, created_at, updated_at) VALUES ('E1', 'Emp One', 'active', ?, ?)",
            (utcnow_iso(), utcnow_iso()),
        )
    finally:
        t_storage.close()

    app = create_app(settings)
    with TestClient(app) as client:
        # S2: Expired nonce cleanup must not raise NameError (_USED_NONCES)
        plat_auth._USED_SUPPORT_NONCES["expired-test-nonce"] = int(time.time()) - 60
        tok = plat_auth.create_support_token(settings, "xss-org", "owner@fakhri.test")
        assert plat_auth.verify_support_token(settings, tok, "xss-org") is not None
        assert "expired-test-nonce" not in plat_auth._USED_SUPPORT_NONCES

        # S6: Caddy domain check rejects unregistered subdomains, allows registered tenant
        r_bad_dom = client.get("http://localhost/internal/caddy-allow-domain?domain=random999.localhost")
        assert r_bad_dom.status_code == 404
        r_good_dom = client.get("http://localhost/internal/caddy-allow-domain?domain=xss-org.localhost")
        assert r_good_dom.status_code == 200

        # S3 & S8: Platform admin login -> invoice HTML escaped + tampered Razorpay amount rejected
        client.post(
            "http://platform.localhost/login",
            data={"email": "owner@fakhri.test", "password": "OwnerPassword123!"},
            follow_redirects=False,
        )
        inv = client.get(f"http://platform.localhost/tenants/xss-org/invoices/{sub['id']}")
        assert inv.status_code == 200
        assert '<script>alert("xss")</script>' not in inv.text
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in inv.text

        td_page = client.get("http://platform.localhost/tenants/xss-org")
        plat_csrf = _csrf_from(td_page.text)
        sig = hmac.new(b"rzp_secret_123", b"order_1|pay_1", hashlib.sha256).hexdigest()
        tampered = client.post(
            "http://platform.localhost/tenants/xss-org/razorpay-verify",
            data={
                "_csrf": plat_csrf,
                "plan_id": str(starter["id"]),
                "billing_cycle": "monthly",
                "razorpay_order_id": "order_1",
                "razorpay_payment_id": "pay_1",
                "razorpay_signature": sig,
                "amount_inr": "1.0",
            },
        )
        assert tampered.status_code == 400

    # S1 & S7: Staff with settings.manage cannot demote hr owner, promote self to hr, or modify self;
    # and owner updating staff_view's RBAC bumps session_version immediately!
    with TestClient(app, base_url="http://xss-org.localhost") as staff_client:
        r_l = staff_client.post("/login", data={"username": "staff_mgr", "password": "StaffPass123!"}, follow_redirects=False)
        assert r_l.status_code == 303
        s_csrf = _csrf_from(staff_client.get("/settings").text)

        # Cannot demote hr owner
        r1 = staff_client.post(f"/settings/users/{owner_id}/rbac", data={"_csrf": s_csrf, "role": "staff"})
        assert r1.status_code == 403
        # Cannot modify self
        r2 = staff_client.post(f"/settings/users/{staff_mgr_id}/rbac", data={"_csrf": s_csrf, "role": "hr"})
        assert r2.status_code == 403
        # Cannot promote another staff user to hr
        r3 = staff_client.post(f"/settings/users/{staff_view_id}/rbac", data={"_csrf": s_csrf, "role": "hr"})
        assert r3.status_code == 403

    # S4 & S7: View-only staff blocked from attendance mutations, and RBAC update invalidates existing session
    with TestClient(app, base_url="http://xss-org.localhost") as view_client:
        r_v = view_client.post("/login", data={"username": "staff_view", "password": "StaffPass123!"}, follow_redirects=False)
        assert r_v.status_code == 303
        v_csrf = _csrf_from(view_client.get("/attendance").text)

        r_hol = view_client.post("/attendance/holidays", data={"_csrf": v_csrf, "day": "2026-12-25", "name": "Xmas"})
        assert r_hol.status_code == 403
        r_mark = view_client.post("/attendance/mark", data={"_csrf": v_csrf, "employee_id": "1", "work_date": "2026-12-04", "status": "present"})
        assert r_mark.status_code == 403
        r_waive = view_client.post("/attendance/waive-fine", data={"_csrf": v_csrf, "employee_id": "1", "work_date": "2026-12-04"})
        assert r_waive.status_code == 403

        # Owner updates staff_view's RBAC -> view_client's existing session is immediately invalidated (S7)
        hr_client = TestClient(app, base_url="http://xss-org.localhost")
        hr_client.post("/login", data={"username": "hr@acme.test", "password": "OwnerHrPassword1!"}, follow_redirects=False)
        hr_csrf = _csrf_from(hr_client.get("/settings").text)
        upd = hr_client.post(
            f"/settings/users/{staff_view_id}/rbac",
            data={"_csrf": hr_csrf, "role": "staff", "permissions": ["attendance.view", "employees.view"]},
        )
        assert upd.status_code == 200

        stale_check = view_client.get("/attendance", follow_redirects=False)
        assert stale_check.status_code == 303
        assert "/login" in stale_check.headers["location"]
