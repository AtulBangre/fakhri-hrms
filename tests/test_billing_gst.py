"""Billing rebuild: stored Razorpay orders, captured-amount checks, FY invoice series and GST split."""

from __future__ import annotations

import hashlib
import hmac
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.config import Settings
from app.platform import billing
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from tests.conftest import flash_of


def _master(tmp_path: Path) -> MasterStorage:
    bootstrap_saas(tmp_path, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    return MasterStorage(tmp_path / "master.db")


def _set(master: MasterStorage, **values: str) -> None:
    for k, v in values.items():
        master.execute(
            "INSERT INTO platform_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (k, v),
        )


def test_financial_year_and_gap_free_invoice_series(tmp_path):
    master = _master(tmp_path)
    try:
        assert billing.financial_year(datetime(2026, 3, 31, tzinfo=timezone.utc)) == "2025-26"
        assert billing.financial_year(datetime(2026, 4, 1, tzinfo=timezone.utc)) == "2026-27"

        numbers: list[str] = []
        lock = threading.Lock()

        def take():
            n = billing.next_invoice_number(master)
            with lock:
                numbers.append(n)

        threads = [threading.Thread(target=take) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        fy = billing.financial_year()
        assert sorted(numbers) == [f"FHR/{fy}/{i:04d}" for i in range(1, 21)]
    finally:
        master.close()


def test_gst_split_intra_and_inter_state():
    intra = billing.split_gst(1180.0, 18.0, "27", "27")
    assert intra == {"taxable": 1000.0, "cgst": 90.0, "sgst": 90.0, "igst": 0.0}
    inter = billing.split_gst(1180.0, 18.0, "27", "29")
    assert inter == {"taxable": 1000.0, "cgst": 0.0, "sgst": 0.0, "igst": 180.0}


def test_subscription_freezes_gst_and_invoice_renders(tmp_path):
    master = _master(tmp_path)
    try:
        _set(master, supplier_gstin="27ABCDE1234F1Z5", supplier_legal_name="Fakhri IT Services",
             supplier_address="Pune, Maharashtra")
        fakhri = master.get_tenant_by_slug("fakhri")
        master.execute("UPDATE tenants SET gstin = '27AAAAA0000A1Z5', billing_state_code = '27' WHERE id = ?",
                       (fakhri["id"],))
        sub = billing.record_subscription(master, tenant_id=fakhri["id"], plan_id=fakhri["plan_id"],
                                          amount_paid_inr=1180.0, admin_email="t")
        assert sub["invoice_number"].startswith("FHR/")
        assert (sub["taxable_amount_inr"], sub["cgst_inr"], sub["sgst_inr"], sub["igst_inr"]) == (1000.0, 90.0, 90.0, 0.0)
        assert sub["customer_gstin"] == "27AAAAA0000A1Z5"
        page = billing.render_invoice_html(master, master.get_tenant_by_slug("fakhri"), {**sub, "plan_name": "Growth"})
        assert "Tax Invoice" in page and "27ABCDE1234F1Z5" in page and "CGST @ 9%" in page
        assert "Rupees One Thousand One Hundred Eighty only" in page
    finally:
        master.close()


def test_mrr_uses_actual_subscriptions(tmp_path):
    master = _master(tmp_path)
    try:
        assert billing.monthly_recurring_revenue(master) == 0.0  # primary tenant is not revenue
    finally:
        master.close()


def _order(master: MasterStorage, tenant: dict, amount_paise: int, order_id: str = "order_A") -> None:
    master.execute(
        "INSERT INTO razorpay_orders (order_id, tenant_id, plan_id, billing_cycle, amount_paise, status, created_by) "
        "VALUES (?, ?, ?, 'monthly', ?, 'created', 'test')",
        (order_id, tenant["id"], tenant["plan_id"], amount_paise),
    )


def test_settle_checks_captured_amount_against_stored_order(tmp_path, monkeypatch):
    master = _master(tmp_path)
    settings = Settings(data_dir=tmp_path, razorpay_key_id="k", razorpay_key_secret="s")
    try:
        t = master.get_tenant_by_slug("fakhri")
        _order(master, t, 299900)

        # Browser callback: Razorpay says only Rs 1 was captured -> rejected, nothing recorded.
        monkeypatch.setattr(billing, "fetch_razorpay_payment", lambda **kw: {
            "id": kw["payment_id"], "order_id": "order_A", "amount": 100, "currency": "INR", "status": "captured"})
        with pytest.raises(billing.PaymentRejected):
            billing.settle_razorpay_payment(master, settings, order_id="order_A", payment_id="pay_1", actor="t")
        assert master.query_one("SELECT COUNT(*) AS n FROM tenant_subscriptions")["n"] == 0

        # Authorised but not yet captured -> not applied, order not marked as a mismatch.
        master.execute("UPDATE razorpay_orders SET status = 'created', payment_id = NULL")
        monkeypatch.setattr(billing, "fetch_razorpay_payment", lambda **kw: {
            "id": kw["payment_id"], "order_id": "order_A", "amount": 299900, "currency": "INR", "status": "authorized"})
        with pytest.raises(billing.PaymentRejected):
            billing.settle_razorpay_payment(master, settings, order_id="order_A", payment_id="pay_2", actor="t")
        assert master.query_one("SELECT status FROM razorpay_orders WHERE order_id='order_A'")["status"] == "created"

        # The stored order amount wins, whatever the headcount is now (no rejection of a real payment).
        monkeypatch.setattr(billing, "fetch_razorpay_payment", lambda **kw: {
            "id": kw["payment_id"], "order_id": "order_A", "amount": 299900, "currency": "INR", "status": "captured"})
        sub = billing.settle_razorpay_payment(master, settings, order_id="order_A", payment_id="pay_3", actor="t")
        assert sub["amount_paid_inr"] == 2999.0 and sub["razorpay_order_id"] == "order_A"
        again = billing.settle_razorpay_payment(master, settings, order_id="order_A", payment_id="pay_3", actor="t")
        assert again["id"] == sub["id"]
        assert master.query_one("SELECT status FROM razorpay_orders WHERE order_id='order_A'")["status"] == "paid"
    finally:
        master.close()


def test_platform_verify_route_uses_stored_order(tmp_path, monkeypatch):
    import re

    from fastapi.testclient import TestClient

    from app.platform.routes import create_platform_app

    settings = Settings(data_dir=tmp_path, saas_mode=True, secret_key="billing-route-secret",
                        razorpay_key_id="rzp_test", razorpay_key_secret="rzp_secret")
    master = _master(tmp_path)
    try:
        t = master.get_tenant_by_slug("fakhri")
        _order(master, t, 499900, "order_B")
        monkeypatch.setattr(billing, "fetch_razorpay_payment", lambda **kw: {
            "id": kw["payment_id"], "order_id": "order_B", "amount": 499900, "currency": "INR", "status": "captured"})
        client = TestClient(create_platform_app(settings, master))
        client.post("/login", data={"email": "owner@fakhri.test", "password": "OwnerPassword123!"})
        csrf = re.search(r'name="_csrf"\s+value="([^"]+)"', client.get("/tenants").text).group(1)
        sig = hmac.new(b"rzp_secret", b"order_B|pay_B", hashlib.sha256).hexdigest()
        ok = client.post("/tenants/fakhri/razorpay-verify", data={
            "_csrf": csrf, "razorpay_order_id": "order_B", "razorpay_payment_id": "pay_B",
            "razorpay_signature": sig, "amount_inr": "1.00", "plan_id": "999"})
        assert ok.status_code == 200, ok.text
        row = master.query_one("SELECT * FROM tenant_subscriptions WHERE gateway_payment_id = 'pay_B'")
        assert row["amount_paid_inr"] == 4999.0 and row["plan_id"] == t["plan_id"]
    finally:
        master.close()


def test_lifecycle_past_due_then_expired(tmp_path):
    from app.tenant_resolver import path_allowed, tenant_access

    master = _master(tmp_path)
    try:
        master.execute(
            "INSERT INTO tenants (slug, org_name, db_path, uploads_dir, face_collection, plan_id, status, trial_ends_at, is_primary) "
            "SELECT 'late', 'Late Ltd', 'x.db', 'up', 'tenant_late', plan_id, 'trial', datetime('now', '-10 days'), 0 "
            "FROM tenants WHERE is_primary = 1"
        )
        res = billing.evaluate_expiry_and_reminders(master)
        assert res["past_due"] == ["late"]
        late = master.get_tenant_by_slug("late")
        level, code, _ = tenant_access(late)
        assert (level, code) == ("read_only", 402)
        assert path_allowed(level, "GET", "/employees")
        assert path_allowed(level, "POST", "/api/kiosk/scan")
        assert path_allowed(level, "POST", "/login")
        assert not path_allowed(level, "POST", "/employees")

        master.execute("UPDATE tenants SET trial_ends_at = datetime('now', '-40 days') WHERE slug = 'late'")
        assert billing.evaluate_expiry_and_reminders(master)["expired"] == ["late"]
        level, _, _ = tenant_access(master.get_tenant_by_slug("late"))
        assert level == "billing_only"
        assert path_allowed(level, "GET", "/billing") and not path_allowed(level, "GET", "/employees")

        # Daily guard: the worker runs the check once a day.
        assert billing.run_daily_billing_checks(master, force=False).get("skipped") is None
        assert billing.run_daily_billing_checks(master, force=False).get("skipped")
    finally:
        master.close()


def test_tenant_billing_page_details_and_read_only_mode(tmp_path):
    import re

    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.platform.provisioning import provision_tenant

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, platform_host="platform.localhost", base_domain="localhost",
                        secret_key="tenant-billing-secret", secure_cookies=False)
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    provision_tenant(master, settings, slug="acme", org_name="Acme", plan_id=starter["id"], status="trial",
                     admin_name="Acme HR", admin_email="hr@acme.test", admin_password="AcmeHrPassword1!")
    master.close()

    app = create_app(settings)
    with TestClient(app, base_url="http://acme.localhost") as c:
        assert c.get("/billing", follow_redirects=False).status_code in (303, 401)  # signed out
        assert c.post("/login", data={"username": "hr@acme.test", "password": "AcmeHrPassword1!"},
                      follow_redirects=False).status_code == 303
        page = c.get("/billing")
        assert page.status_code == 200 and "Plan &amp; billing" in page.text
        assert "checkout.razorpay.com" in page.headers["content-security-policy"]
        csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)

        bad = c.post("/billing/details", data={"_csrf": csrf, "gstin": "NOTAGSTIN"}, follow_redirects=False)
        assert "err" in flash_of(bad)
        good = c.post("/billing/details", data={"_csrf": csrf, "gstin": "27AAPFU0939F1ZV", "legal_name": "Acme Pvt Ltd",
                                                "billing_email": "accounts@acme.test"}, follow_redirects=False)
        assert "ok" in flash_of(good)
        m = app.state.master_db.get_tenant_by_slug("acme")
        assert (m["gstin"], m["billing_state_code"], m["billing_legal_name"]) == ("27AAPFU0939F1ZV", "27", "Acme Pvt Ltd")

        # Online payment off: a clear message, not a crash.
        order = c.post("/billing/order", data={"_csrf": csrf, "plan_id": starter["id"], "billing_cycle": "monthly"})
        assert order.status_code == 503 and "not set up" in order.json()["error"]

        # Trial over beyond grace: read-only. Pages and billing work, changes are refused.
        app.state.master_db.execute("UPDATE tenants SET trial_ends_at = datetime('now', '-5 days') WHERE slug = 'acme'")
        app.state.tenant_pool.invalidate("acme")
        assert c.get("/employees").status_code == 200
        assert c.get("/billing").status_code == 200
        blocked = c.post("/employees", data={"_csrf": csrf, "name": "X"}, follow_redirects=False)
        assert blocked.status_code == 402 and "read-only" in blocked.text
        assert "read-only" in c.get("/dashboard").text  # banner

        # Long overdue: only billing, sign-out and export remain.
        app.state.master_db.execute("UPDATE tenants SET trial_ends_at = datetime('now', '-60 days') WHERE slug = 'acme'")
        app.state.tenant_pool.invalidate("acme")
        assert c.get("/employees", follow_redirects=False).status_code == 402
        assert c.get("/billing").status_code == 200


def test_data_export_and_closure_request(tmp_path):
    import io
    import re
    import zipfile

    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.platform.provisioning import provision_tenant

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    bootstrap_saas(data_dir, admin_email="owner@fakhri.test", admin_password="OwnerPassword123!")
    settings = Settings(data_dir=data_dir, saas_mode=True, platform_host="platform.localhost", base_domain="localhost",
                        secret_key="export-secret", secure_cookies=False)
    master = MasterStorage(data_dir / "master.db")
    starter = master.query_one("SELECT id FROM plans WHERE slug = 'starter'")
    provision_tenant(master, settings, slug="exp", org_name="Exp", plan_id=starter["id"], status="active",
                     admin_name="Exp HR", admin_email="hr@exp.test", admin_password="ExpHrPassword1!")
    master.close()
    app = create_app(settings)
    with TestClient(app, base_url="http://exp.localhost") as c:
        c.post("/login", data={"username": "hr@exp.test", "password": "ExpHrPassword1!"})
        csrf = re.search(r'name="_csrf" value="([^"]+)"', c.get("/billing").text).group(1)
        z = c.post("/billing/export.zip", data={"_csrf": csrf, "password": "ExpHrPassword1!"})
        assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
        names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
        assert "employees.csv" in names and "users.csv" in names
        users_csv = zipfile.ZipFile(io.BytesIO(z.content)).read("users.csv").decode()
        assert "password_hash" not in users_csv and "salt" not in users_csv.split("\n")[0]

        csrf = re.search(r'name="_csrf" value="([^"]+)"', c.get("/billing").text).group(1)
        wrong = c.post("/billing/close-account", data={"_csrf": csrf, "confirm_slug": "nope"}, follow_redirects=False)
        assert "err" in flash_of(wrong)
        ok = c.post("/billing/close-account", data={"_csrf": csrf, "confirm_slug": "exp"}, follow_redirects=False)
        assert "ok" in flash_of(ok)
        assert app.state.master_db.get_tenant_by_slug("exp")["deletion_requested_at"]
        c.post("/billing/close-account", data={"_csrf": csrf, "cancel": "1"})
        assert app.state.master_db.get_tenant_by_slug("exp")["deletion_requested_at"] is None


def test_unregistered_supplier_charges_no_gst(tmp_path):
    master = _master(tmp_path)
    try:
        _set(master, supplier_gstin="", gst_rate_percent="18")
        plan = master.query_one("SELECT * FROM plans WHERE is_active = 1 AND monthly_base_inr > 0 LIMIT 1")
        quote = billing.quote_plan(master, plan, 0, "monthly")
        assert quote["total"] == quote["price"] and quote["gst_rate"] == 0.0
        fakhri = master.get_tenant_by_slug("fakhri")
        sub = billing.record_subscription(master, tenant_id=fakhri["id"], plan_id=fakhri["plan_id"],
                                          amount_paid_inr=1000.0, admin_email="t")
        assert (sub["taxable_amount_inr"], sub["cgst_inr"], sub["sgst_inr"], sub["igst_inr"]) == (1000.0, 0.0, 0.0, 0.0)
        page = billing.render_invoice_html(master, fakhri, {**sub, "plan_name": "Growth"})
        assert "Tax Invoice" not in page and "IGST" not in page
    finally:
        master.close()


def test_early_renewal_starts_when_current_period_ends(tmp_path):
    master = _master(tmp_path)
    try:
        _set(master, supplier_gstin="27ABCDE1234F1Z5")
        master.execute("INSERT INTO tenants (slug, org_name, plan_id, db_path, uploads_dir, face_collection, status, is_primary) "
                       "SELECT 'acme', 'Acme', plan_id, '/tmp/acme.db', '/tmp/acme-up', 'tenant_acme', 'active', 0 "
                       "FROM tenants WHERE is_primary = 1")
        acme = master.get_tenant_by_slug("acme")
        first = billing.record_subscription(master, tenant_id=acme["id"], plan_id=acme["plan_id"],
                                            amount_paid_inr=1180.0, admin_email="t")
        second = billing.record_subscription(master, tenant_id=acme["id"], plan_id=acme["plan_id"],
                                             amount_paid_inr=1180.0, admin_email="t")
        assert second["starts_at"] == first["expires_at"]
        # Only the period running now counts towards MRR, not the prepaid one as well.
        assert billing.monthly_recurring_revenue(master) == 1000.0
    finally:
        master.close()
