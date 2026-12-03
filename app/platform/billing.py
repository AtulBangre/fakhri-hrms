"""SaaS billing, invoice generation, idempotency, and grace/expiry transitions."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from .master_db import MasterStorage


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_invoice_number(master: MasterStorage) -> str:
    year = datetime.now(timezone.utc).year
    row = master.query_one("SELECT COUNT(*) AS n FROM tenant_subscriptions")
    seq = int(row["n"] if row else 0) + 1
    suffix = secrets.token_hex(2).upper()
    return f"INV-{year}-{seq:04d}-{suffix}"


def record_subscription(
    master: MasterStorage,
    *,
    tenant_id: int,
    plan_id: int,
    billing_cycle: str = "monthly",
    amount_paid_inr: float = 0.0,
    payment_method: str = "manual",
    gateway_payment_id: str | None = None,
    admin_email: str = "system",
) -> dict[str, Any]:
    """Record a payment idempotently and activate/extend the tenant subscription."""
    if gateway_payment_id:
        existing = master.query_one(
            "SELECT * FROM tenant_subscriptions WHERE gateway_payment_id = ?",
            (gateway_payment_id,),
        )
        if existing is not None:
            return existing

    now = datetime.now(timezone.utc)
    base_dt = now
    prev = master.query_one(
        "SELECT expires_at FROM tenant_subscriptions WHERE tenant_id = ? AND status = 'paid' ORDER BY id DESC LIMIT 1",
        (tenant_id,),
    )
    if prev and prev.get("expires_at"):
        try:
            prev_exp = datetime.fromisoformat(str(prev["expires_at"]).replace("Z", "+00:00"))
            if prev_exp.tzinfo is None:
                prev_exp = prev_exp.replace(tzinfo=timezone.utc)
            if prev_exp > now:
                base_dt = prev_exp
        except ValueError:
            pass
    days = 365 if billing_cycle == "yearly" else 30
    expires = base_dt + timedelta(days=days)
    invoice_no = generate_invoice_number(master)

    sub_id = master.execute(
        """
        INSERT INTO tenant_subscriptions (
            tenant_id, plan_id, invoice_number, gateway_payment_id,
            billing_cycle, amount_paid_inr, payment_method,
            starts_at, expires_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'paid')
        """,
        (
            tenant_id,
            plan_id,
            invoice_no,
            gateway_payment_id,
            billing_cycle,
            float(amount_paid_inr),
            payment_method,
            _iso(now),
            _iso(expires),
        ),
    )
    master.execute(
        "UPDATE tenants SET plan_id = ?, status = 'active' WHERE id = ?",
        (plan_id, tenant_id),
    )
    tenant = master.query_one("SELECT slug FROM tenants WHERE id = ?", (tenant_id,))
    master.log_audit(
        admin_email,
        "RECORD_PAYMENT",
        target_tenant_slug=tenant["slug"] if tenant else None,
        details={"invoice_number": invoice_no, "amount_inr": amount_paid_inr, "cycle": billing_cycle},
    )
    return master.query_one("SELECT * FROM tenant_subscriptions WHERE id = ?", (sub_id,)) or {}


def verify_razorpay_signature(payload_bytes: bytes, signature: str, secret: str) -> bool:
    import hashlib, hmac

    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def verify_razorpay_payment_signature(order_id: str, payment_id: str, signature: str, key_secret: str) -> bool:
    import hashlib, hmac

    if not key_secret or not order_id or not payment_id or not signature:
        return False
    msg = f"{order_id.strip()}|{payment_id.strip()}".encode("utf-8")
    expected = hmac.new(key_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def create_razorpay_order(
    *,
    key_id: str,
    key_secret: str,
    amount_inr: float,
    receipt: str,
    notes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a Razorpay Checkout Order (amount in paise)."""
    import httpx

    if not key_id or not key_secret:
        raise ValueError("Razorpay credentials are not configured.")
    if amount_inr <= 0:
        raise ValueError("Order amount must be greater than zero.")
    res = httpx.post(
        "https://api.razorpay.com/v1/orders",
        auth=(key_id, key_secret),
        json={
            "amount": max(100, int(round(amount_inr * 100))),
            "currency": "INR",
            "receipt": receipt[:40],
            "notes": notes or {},
        },
        timeout=15.0,
    )
    res.raise_for_status()
    return res.json()


def evaluate_expiry_and_reminders(master: MasterStorage, *, grace_days: int = 3) -> dict[str, list[str]]:
    """Transition past-grace tenants to ``expired`` (excluding primary) and list reminder candidates."""
    now = datetime.now(timezone.utc)
    expired_slugs: list[str] = []
    reminder_slugs: list[str] = []

    tenants = master.query(
        """
        SELECT t.id, t.slug, t.status, t.is_primary, t.trial_ends_at,
               (SELECT MAX(expires_at) FROM tenant_subscriptions s WHERE s.tenant_id = t.id) AS sub_expires_at
        FROM tenants t
        WHERE t.is_primary = 0 AND t.status IN ('active', 'trial')
        """
    )
    for t in tenants:
        raw_exp = t["sub_expires_at"] or t["trial_ends_at"]
        if not raw_exp:
            continue
        try:
            exp_dt = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        days_left = (exp_dt - now).total_seconds() / 86400.0
        if days_left < -grace_days:
            master.execute("UPDATE tenants SET status = 'expired' WHERE id = ?", (t["id"],))
            expired_slugs.append(t["slug"])
        elif 0 <= days_left <= 7.0:
            reminder_slugs.append(t["slug"])

    return {"expired": expired_slugs, "reminders": reminder_slugs}


def run_daily_billing_checks(master: MasterStorage, tenant_pool: Any = None) -> dict[str, list[str]]:
    """Transition expired tenants and queue 7d/3d/1d renewal reminders to Company Admins."""
    result = evaluate_expiry_and_reminders(master)
    if tenant_pool is None:
        return result
    for slug in result["reminders"]:
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            continue
        try:
            t_storage, _ = tenant_pool.get(tenant)
            admins = t_storage.query(
                "SELECT id, email FROM users WHERE role IN ('admin', 'hr') AND active = 1"
            )
            for adm in admins:
                email = adm.get("email")
                if email:
                    already = t_storage.query_one(
                        """
                        SELECT 1 AS ok FROM notifications
                        WHERE category = 'billing_reminder' AND recipient = ? AND date(created_at) = date('now')
                        LIMIT 1
                        """,
                        (email,),
                    )
                    if already is not None:
                        continue
                    t_storage.execute(
                        """
                        INSERT INTO notifications (channel, recipient, subject, body, category, status, created_at)
                        VALUES ('email', ?, 'Subscription Renewal Reminder',
                                ?,
                                'billing_reminder', 'pending', datetime('now'))
                        """,
                        (
                            email,
                            f"Your {tenant['org_name']} HRMS subscription is expiring soon. Please renew to avoid interruption.",
                        ),
                    )
        except Exception:
            pass
    return result
