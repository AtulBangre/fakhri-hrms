"""Regression tests for multi-tenant SaaS hardening (saas_resolution_plan.md)."""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path

from fastapi.testclient import TestClient

from app import auth, main as main_mod
from app.config import Settings
from app.db import Storage
from app.platform.billing import run_daily_billing_checks
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.platform.routes import create_platform_app
from app.tenant_pool import TenantStoragePool


def _setup_saas(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        secret_key="saas-hardening-secret-key",
        secure_cookies=False,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
    )
    bootstrap_saas(tmp_path, admin_email="owner@fakhri.test", admin_password="OwnerPass123!")
    master = MasterStorage(tmp_path / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    enterprise = master.query_one("SELECT id FROM plans WHERE slug = 'enterprise'")
    provision_tenant(
        master,
        base_settings=settings,
        slug="alpha",
        org_name="Alpha Logistics",
        plan_id=int(starter["id"]),
        admin_name="Alpha Admin",
        admin_email="admin@alpha.test",
        admin_password="AlphaPassword123!",
        status="active",
    )
    provision_tenant(
        master,
        base_settings=settings,
        slug="beta",
        org_name="Beta Corp",
        plan_id=int(enterprise["id"]),
        admin_name="Beta Admin",
        admin_email="admin@beta.test",
        admin_password="BetaPassword123!",
        status="active",
    )
    app = main_mod.create_app(settings)
    return app, master, settings


def test_waha_session_isolation_and_cross_tenant_cookie_rejection(tmp_path: Path):
    app, master, settings = _setup_saas(tmp_path)
    pool = TenantStoragePool(settings)
    alpha = master.get_tenant_by_slug("alpha")
    beta = master.get_tenant_by_slug("beta")

    # WAHA session must be tenant-scoped, never shared "default"
    _, alpha_settings = pool.get(alpha)
    _, beta_settings = pool.get(beta)
    assert alpha_settings.waha_session == "alpha"
    assert beta_settings.waha_session == "beta"

    # A session token with tenant_slug=None must be rejected on SaaS tenant subdomains
    alpha_storage = Storage(Settings(data_dir=Path(alpha["db_path"]).parent, secret_key=settings.secret_key))
    adm = alpha_storage.query_one("SELECT * FROM users WHERE username = 'admin@alpha.test'")
    token_without_ts, _ = auth.create_session_token(dict(adm), alpha_settings, lifetime_seconds=3600)

    with TestClient(app) as client:
        client.cookies.set(settings.session_cookie, token_without_ts)
        r = client.get("http://alpha.localhost/dashboard", follow_redirects=False)
        assert r.status_code == 303
        assert "/login" in r.headers["location"]

        # Starter plan lacks omnichannel_apk -> /settings/whatsapp/status must return 403
        r_login = client.post(
            "http://alpha.localhost/login",
            data={"username": "admin@alpha.test", "password": "AlphaPassword123!"},
            follow_redirects=False,
        )
        assert r_login.status_code == 303
        assert client.get("http://alpha.localhost/settings/whatsapp/status").status_code == 403


def test_staff_privilege_escalation_and_records_module_split(tmp_path: Path):
    app, master, settings = _setup_saas(tmp_path)
    alpha = master.get_tenant_by_slug("alpha")
    alpha_storage = Storage(Settings(data_dir=Path(alpha["db_path"]).parent, secret_key=settings.secret_key))

    pw_hash, pw_salt = auth.hash_password("StaffPass123!")
    alpha_storage.execute(
        """
        INSERT INTO users (username, email, password_hash, salt, role, display_name, permissions_json, dept_scope_json, login_otp_mode, active, created_at)
        VALUES ('sec_staff', 'sec@alpha.test', ?, ?, 'staff', 'Sec Staff', '["settings.manage","employees.view"]', '[]', 'off', 1, '2026-12-03T00:00:00Z')
        """,
        (pw_hash, pw_salt),
    )
    sec_row = alpha_storage.query_one("SELECT id FROM users WHERE username = 'sec_staff'")
    alpha_storage.execute("UPDATE users SET role = 'admin' WHERE username = 'admin@alpha.test'")
    adm_row = alpha_storage.query_one("SELECT id FROM users WHERE role = 'admin' LIMIT 1")

    with TestClient(app) as client:
        r_in = client.post(
            "http://alpha.localhost/login",
            data={"username": "sec_staff", "password": "StaffPass123!"},
            follow_redirects=False,
        )
        assert r_in.status_code == 303

        r_set = client.get("http://alpha.localhost/settings")
        assert r_set.status_code == 200
        csrf = re.search(r'name="_csrf" value="([^"]+)"', r_set.text).group(1)

        # Staff user CANNOT promote themselves to admin
        r_esc = client.post(
            f"http://alpha.localhost/settings/users/{sec_row['id']}/rbac",
            data={"_csrf": csrf, "role": "admin"},
        )
        assert r_esc.status_code == 403

        # Staff user CANNOT disable an admin account
        r_dis = client.post(
            f"http://alpha.localhost/settings/users/{adm_row['id']}/status",
            data={"_csrf": csrf, "active": "0"},
        )
        assert r_dis.status_code == 403

        # Staff user without employees.manage gets 403 (NOT 500 NameError) on POST /employees
        r_emp = client.post(
            "http://alpha.localhost/employees",
            data={"_csrf": csrf, "name": "Test Emp"},
        )
        assert r_emp.status_code == 403

        # Alpha (starter) lacks loans_expenses -> /expenses returns 403 even if performance_docs is checked
        assert client.get("http://alpha.localhost/expenses").status_code == 403


def test_billing_reminder_deduplication_and_platform_actions(tmp_path: Path):
    _, master, settings = _setup_saas(tmp_path)
    pool = TenantStoragePool(settings)
    alpha = master.get_tenant_by_slug("alpha")
    master.execute("UPDATE tenants SET status = 'trial', trial_ends_at = datetime('now', '+3 days') WHERE id = ?", (alpha["id"],))

    # Run twice -> must only insert 1 reminder per admin per day
    run_daily_billing_checks(master, pool)
    run_daily_billing_checks(master, pool)

    alpha_storage, _ = pool.get(alpha)
    cnt = alpha_storage.query_one("SELECT COUNT(*) AS n FROM notifications WHERE category = 'billing_reminder'")["n"]
    assert cnt == 1

    # Platform Plan Change, Razorpay Verify & Archive
    plat = TestClient(create_platform_app(settings, master))
    assert plat.post("/login", data={"email": "owner@fakhri.test", "password": "OwnerPass123!"}, follow_redirects=False).status_code == 303
    page = plat.get("/tenants/alpha")
    csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)

    ent = master.query_one("SELECT id FROM plans WHERE slug = 'enterprise'")
    r_plan = plat.post("/tenants/alpha/plan", data={"_csrf": csrf, "plan_id": ent["id"]}, follow_redirects=False)
    assert r_plan.status_code == 303
    assert master.get_tenant_by_slug("alpha")["plan_id"] == ent["id"]

    # Razorpay signature verification
    order_id, pay_id = "order_test_123", "pay_test_456"
    sig = hmac.new(settings.razorpay_key_secret.encode("utf-8") if settings.razorpay_key_secret else b"sec", f"{order_id}|{pay_id}".encode("utf-8"), hashlib.sha256).hexdigest()
    # Even if key_secret is empty in default Settings, test invalid signature returns 403
    r_bad_sig = plat.post(
        "/tenants/alpha/razorpay-verify",
        data={
            "_csrf": csrf,
            "plan_id": ent["id"],
            "billing_cycle": "monthly",
            "razorpay_order_id": order_id,
            "razorpay_payment_id": pay_id,
            "razorpay_signature": sig,
            "amount_inr": "2499",
        },
    )
    assert r_bad_sig.status_code == 403

    # Archive tenant
    r_arch = plat.post("/tenants/alpha/archive", data={"_csrf": csrf}, follow_redirects=False)
    assert r_arch.status_code == 303
    alpha_after = master.get_tenant_by_slug("alpha")
    assert alpha_after["status"] == "suspended"
    assert alpha_after["archived_at"] is not None
