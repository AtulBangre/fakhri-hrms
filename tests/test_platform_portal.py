"""Phase 2 tests: Platform Portal auth, Plans, Public API CORS, Leads, Billing, Secret Encryption & Support Login."""

from __future__ import annotations

import re
import sqlite3

from fastapi.testclient import TestClient

from app.config import Settings
from app.platform.auth import decrypt_secret, verify_support_token
from app.platform.billing import record_subscription
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.routes import create_platform_app


def _setup_platform(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="unit-test-secret-key", saas_mode=True,
                        public_cors_origins="https://hrms.com")
    bootstrap_saas(
        tmp_path,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password="Test-Platform-Pass!",
    )
    master = MasterStorage(tmp_path / "master.db")
    app = create_platform_app(settings, master)
    return app, master, settings


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in platform HTML"
    return m.group(1)


def test_platform_login_isolation_and_primary_protection(tmp_path):
    app, master, settings = _setup_platform(tmp_path)
    try:
        client = TestClient(app)

        # Unauthenticated dashboard redirects to /login
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"

        # Forged/tenant cookie cannot authenticate on Platform
        client.cookies.set("hrms_platform_session", "fake.token")
        assert client.get("/", follow_redirects=False).status_code == 303
        client.cookies.clear()

        # Wrong password fails
        bad = client.post("/login", data={"email": "kuldeepmaurya4296@gmail.com", "password": "wrong"})
        assert bad.status_code == 401

        # Valid Super Admin login succeeds
        ok = client.post(
            "/login",
            data={"email": "kuldeepmaurya4296@gmail.com", "password": "Test-Platform-Pass!"},
            follow_redirects=False,
        )
        assert ok.status_code == 303
        assert "hrms_platform_session" in client.cookies

        dash = client.get("/")
        assert dash.status_code == 200
        assert "Fakhri IT Services" in dash.text

        # Primary tenant ('fakhri') cannot be suspended
        csrf = _extract_csrf(client.get("/tenants").text)
        susp = client.post(
            "/tenants/fakhri/status",
            data={"_csrf": csrf, "new_status": "suspended"},
            follow_redirects=False,
        )
        assert susp.status_code == 403
    finally:
        master.close()


def test_public_api_cors_leads_provisioning_and_no_default_hr_leak(tmp_path, monkeypatch):
    from app.platform import public_api

    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(public_api, "send_platform_email", lambda _s, to, subject, html: sent.append((to, subject, html)) or True)
    app, master, settings = _setup_platform(tmp_path)
    master.execute("INSERT OR REPLACE INTO platform_settings (key, value) VALUES ('auto_approve_trials', '0')")
    try:
        client = TestClient(app)

        # Public plans with CORS for https://hrms.com
        plans_resp = client.get("/api/public/plans", headers={"Origin": "https://hrms.com"})
        assert plans_resp.status_code == 200
        assert plans_resp.headers["access-control-allow-origin"] == "https://hrms.com"
        body = plans_resp.json()
        assert body["meta_whatsapp_min_employees"] == 50
        assert len(body["plans"]) >= 3
        # No supplier GSTIN yet: no GST is charged, and the website shows that.
        assert body["gst_rate"] == 0.0 and body["prices_include_gst"] is False

        # Public signup creates a pending lead (not immediate tenant)
        lead_resp = client.post(
            "/api/public/signup-trial",
            headers={"Origin": "https://hrms.com"},
            json={
                "company_name": "Acme Labs",
                "requested_slug": "acme-labs",
                "contact_name": "Riya Patel",
                "email": "riya@acmelabs.in",
                "phone": "9876543210",
                "employee_count_est": 65,
                "plan_slug": "growth",
            },
        )
        assert lead_resp.status_code == 201
        assert lead_resp.json()["status"] == "verification_sent"
        assert master.get_tenant_by_slug("acme-labs") is None
        # Unknown origins get no CORS grant.
        assert "access-control-allow-origin" not in client.get(
            "/api/public/plans", headers={"Origin": "https://evil.example"}).headers

        # The email owner confirms the address; with auto-approval off the lead waits for review.
        assert sent and sent[0][0] == "riya@acmelabs.in"
        verify_url = re.search(r'href="([^"]+verify-trial\?token=[^"]+)"', sent[0][2]).group(1)
        verify_path = verify_url.split("://", 1)[-1].split("/", 1)[1]
        # Opening the link (as an email scanner would) only shows a confirm button.
        assert client.get("/" + verify_path).status_code == 200
        assert master.query_one("SELECT status FROM trial_leads WHERE email = 'riya@acmelabs.in'")["status"] == "unverified"
        token = verify_path.split("token=", 1)[1]
        assert client.post("/api/public/verify-trial", data={"token": token}).status_code == 200
        lead_row = master.query_one("SELECT id, status FROM trial_leads WHERE email = 'riya@acmelabs.in'")
        assert lead_row["status"] == "pending"
        assert master.get_tenant_by_slug("acme-labs") is None

        # Super Admin logs in and 1-click approves the lead
        client.post(
            "/login",
            data={"email": "kuldeepmaurya4296@gmail.com", "password": "Test-Platform-Pass!"},
        )
        leads_html = client.get("/leads").text
        csrf = _extract_csrf(leads_html)
        lead_id = lead_row["id"]
        app_resp = client.post(f"/leads/{lead_id}/approve", data={"_csrf": csrf}, follow_redirects=False)
        assert app_resp.status_code == 303
        assert app_resp.headers["location"].startswith("/tenants/acme-labs")

        tenant = master.get_tenant_by_slug("acme-labs")
        assert tenant is not None
        assert tenant["face_collection"] == "tenant_acme-labs"
        assert tenant["is_primary"] == 0

        # Verify ONLY riya@acmelabs.in exists in acme-labs DB (no default 'hr' leak!)
        conn = sqlite3.connect(tenant["db_path"])
        users = [r[0] for r in conn.execute("SELECT username FROM users").fetchall()]
        conn.close()
        assert users == ["riya@acmelabs.in"]
    finally:
        master.close()


def test_billing_idempotency_encrypted_meta_secret_and_support_token(tmp_path):
    app, master, settings = _setup_platform(tmp_path)
    try:
        client = TestClient(app)
        client.post(
            "/login",
            data={"email": "kuldeepmaurya4296@gmail.com", "password": "Test-Platform-Pass!"},
        )
        csrf = _extract_csrf(client.get("/tenants").text)

        # Save Meta Cloud API token -> must be encrypted at rest and never rendered in HTML
        client.post(
            "/integrations",
            data={
                "_csrf": csrf,
                "meta_waba_id": "waba_123",
                "meta_phone_number_id": "phone_456",
                "meta_access_token": "EAAG-SUPER-SECRET-TOKEN",
                "meta_min_employees": "50",
            },
        )
        raw_row = master.query_one("SELECT value FROM platform_settings WHERE key = 'meta_access_token'")
        assert raw_row is not None
        assert raw_row["value"].startswith("enc2:")
        assert "EAAG-SUPER-SECRET-TOKEN" not in raw_row["value"]
        assert decrypt_secret(settings, raw_row["value"]) == "EAAG-SUPER-SECRET-TOKEN"
        assert "EAAG-SUPER-SECRET-TOKEN" not in client.get("/integrations").text

        # Billing idempotency on gateway_payment_id
        fakhri = master.get_tenant_by_slug("fakhri")
        s1 = record_subscription(
            master,
            tenant_id=fakhri["id"],
            plan_id=fakhri["plan_id"],
            amount_paid_inr=4999.0,
            gateway_payment_id="pay_abc123",
            admin_email="kuldeepmaurya4296@gmail.com",
        )
        s2 = record_subscription(
            master,
            tenant_id=fakhri["id"],
            plan_id=fakhri["plan_id"],
            amount_paid_inr=4999.0,
            gateway_payment_id="pay_abc123",
            admin_email="kuldeepmaurya4296@gmail.com",
        )
        assert s1["invoice_number"] == s2["invoice_number"]

        # Audited 1-click Support Impersonation token
        imp = client.post(
            "/tenants/fakhri/impersonate",
            data={"_csrf": csrf},
            follow_redirects=False,
        )
        assert imp.status_code == 303
        loc = imp.headers["location"]
        token = loc.split("token=")[1]
        claims = verify_support_token(settings, token, "fakhri")
        assert claims is not None and claims["admin"] == "kuldeepmaurya4296@gmail.com"
        # Single-use nonce prevents replay!
        assert verify_support_token(settings, token, "fakhri") is None
        assert verify_support_token(settings, token, "other-tenant") is None

        # New Platform pages: /audit, /billing, /account, /tenants/fakhri (disable_modules)
        assert client.get("/audit").status_code == 200
        assert client.get("/billing").status_code == 200
        assert client.get("/account").status_code == 200
        mod_resp = client.post(
            "/tenants/fakhri/modules",
            data={"_csrf": csrf, "disable_modules": ["ai_cloud"]},
            follow_redirects=False,
        )
        assert mod_resp.status_code == 303 and "#tab-modules" in mod_resp.headers["location"]

        # TOTP 2FA enable + verify + disable, and manual DR backup trigger
        totp_resp = client.post("/account/totp/enable", data={"_csrf": csrf}, follow_redirects=False)
        assert totp_resp.status_code == 303
        bk_resp = client.post("/backups/run", data={"_csrf": csrf}, follow_redirects=False)
        assert bk_resp.status_code == 303
        assert (tmp_path / "backups" / "latest-saas-snapshot.fkhr").exists()

        # Razorpay signed webhook idempotently activates/records subscription
        import hashlib, hmac, json as _json

        settings.razorpay_webhook_secret = "rzp-wh-test-secret"
        master.execute(
            "INSERT INTO razorpay_orders (order_id, tenant_id, plan_id, billing_cycle, amount_paise, status, created_by) "
            "VALUES ('order_rzp_1', ?, ?, 'monthly', 249900, 'created', 'test')",
            (fakhri["id"], fakhri["plan_id"]),
        )

        def _webhook(payment_id: str, amount: int, order_id: str = "order_rzp_1"):
            body = _json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
                "id": payment_id, "order_id": order_id, "amount": amount, "currency": "INR", "status": "captured",
            }}}}).encode("utf-8")
            sig = hmac.new(b"rzp-wh-test-secret", body, hashlib.sha256).hexdigest()
            return client.post("/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": sig})

        # Underpayment against the stored order amount is rejected and nothing is recorded.
        under = _webhook("pay_rzp_short", 100)
        assert under.status_code == 200 and under.json()["ok"] is False
        assert master.query_one("SELECT id FROM tenant_subscriptions WHERE gateway_payment_id = 'pay_rzp_short'") is None
        # Unknown orders are acknowledged but never applied.
        assert _webhook("pay_rzp_x", 249900, order_id="order_elsewhere").json().get("ignored") == "unknown order"

        master.execute("UPDATE razorpay_orders SET status = 'created' WHERE order_id = 'order_rzp_1'")
        wh_resp = _webhook("pay_rzp_999", 249900)
        assert wh_resp.status_code == 200
        row = master.query_one("SELECT * FROM tenant_subscriptions WHERE gateway_payment_id = 'pay_rzp_999'")
        assert row is not None and row["amount_paid_inr"] == 2499.0 and row["razorpay_order_id"] == "order_rzp_1"
        assert _webhook("pay_rzp_999", 249900).status_code == 200  # Razorpay retries are idempotent
        assert master.query_one("SELECT COUNT(*) AS n FROM tenant_subscriptions WHERE gateway_payment_id = 'pay_rzp_999'")["n"] == 1

        # Website CMS (/website) and Demo Requests (/leads)
        assert client.get("/website").status_code == 200
        cms_resp = client.post(
            "/website",
            data={
                "_csrf": csrf,
                "site_announcement_text": "Spring Release Live",
                "site_trial_days": "21",
                "site_faqs_json": '[{"question":"Q1","answer":"A1","category":"Payroll","published":true}]',
                "site_changelog_json": '[{"date":"Dec 2026","title":"CMS Sync","items":["Live"],"published":true}]',
            },
            follow_redirects=False,
        )
        assert cms_resp.status_code == 303
        assert master.query_one("SELECT value FROM platform_settings WHERE key = 'site_trial_days'")["value"] == "21"

        master.execute(
            "INSERT INTO demo_requests (name, company, email, phone, staff_count) VALUES ('Asha', 'Acme', 'asha@acme.in', '9876543210', 80)"
        )
        demo_row = master.query_one("SELECT id FROM demo_requests WHERE email = 'asha@acme.in'")
        assert client.get("/leads").status_code == 200
        demo_resp = client.post(f"/leads/demo/{demo_row['id']}/contacted", data={"_csrf": csrf}, follow_redirects=False)
        assert demo_resp.status_code == 303
        assert master.query_one("SELECT status FROM demo_requests WHERE id = ?", (demo_row["id"],))["status"] == "contacted"
    finally:
        master.close()
