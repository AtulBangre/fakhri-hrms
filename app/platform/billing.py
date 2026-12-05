"""SaaS billing, invoice generation, idempotency, and grace/expiry transitions."""

from __future__ import annotations

import html
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from .master_db import MasterStorage

logger = logging.getLogger("hrms.platform.billing")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------ GST settings
#: SAC 997331: licensing services for the right to use computer software (SaaS).
DEFAULT_SAC = "997331"
DEFAULT_GST_RATE = 18.0


def platform_setting(master: MasterStorage, key: str, default: str = "") -> str:
    row = master.query_one("SELECT value FROM platform_settings WHERE key = ?", (key,))
    return str(row["value"]) if row and row.get("value") is not None else default


def gst_config(master: MasterStorage) -> dict[str, Any]:
    """Supplier (your company) details used on every tax invoice."""
    try:
        rate = float(platform_setting(master, "gst_rate_percent", str(DEFAULT_GST_RATE)) or DEFAULT_GST_RATE)
    except ValueError:
        rate = DEFAULT_GST_RATE
    gstin = platform_setting(master, "supplier_gstin").strip().upper()
    # A supplier without a GSTIN may not collect GST: charge none and issue a bill of supply.
    return {
        "rate": max(0.0, rate) if gstin else 0.0,
        "sac": platform_setting(master, "supplier_sac", DEFAULT_SAC) or DEFAULT_SAC,
        "gstin": gstin,
        "legal_name": platform_setting(master, "supplier_legal_name", "Fakhri IT Services"),
        "address": platform_setting(master, "supplier_address"),
        "state_code": (platform_setting(master, "supplier_state_code") or gstin[:2]).strip(),
        "prices_include_gst": platform_setting(master, "prices_include_gst", "0") in ("1", "yes", "true"),
    }


def split_gst(total_inr: float, rate: float, supplier_state: str, customer_state: str) -> dict[str, float]:
    """Split a GST-inclusive ``total`` into taxable value and CGST+SGST (same state) or IGST."""
    total = round(float(total_inr), 2)
    taxable = round(total / (1 + rate / 100.0), 2) if rate > 0 else total
    tax = round(total - taxable, 2)
    if supplier_state and customer_state and supplier_state == customer_state:
        cgst = round(tax / 2, 2)
        return {"taxable": taxable, "cgst": cgst, "sgst": round(tax - cgst, 2), "igst": 0.0}
    return {"taxable": taxable, "cgst": 0.0, "sgst": 0.0, "igst": tax}


def quote_plan(master: MasterStorage, plan: dict[str, Any], active_employees: int, billing_cycle: str) -> dict[str, float]:
    """Price for one billing period. Plan prices are GST-exclusive unless ``prices_include_gst``."""
    base = float(plan["yearly_base_inr"] if billing_cycle == "yearly" else plan["monthly_base_inr"])
    per_emp = float(plan.get("per_employee_inr") or 0.0)
    mult = 12 if billing_cycle == "yearly" else 1
    price = round(base + per_emp * max(0, int(active_employees)) * mult, 2)
    cfg = gst_config(master)
    if cfg["prices_include_gst"] or cfg["rate"] <= 0:
        total = price
    else:
        total = round(price * (1 + cfg["rate"] / 100.0), 2)
    return {"price": price, "total": total, "gst_rate": cfg["rate"]}


# ------------------------------------------------------------ invoice numbers
def financial_year(now: datetime | None = None) -> str:
    """Indian financial year label, April to March: ``2026-27``."""
    now = now or datetime.now(timezone.utc)
    start = now.year if now.month >= 4 else now.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def next_invoice_number(master: MasterStorage, now: datetime | None = None) -> str:
    """``FHR/2026-27/0001``: one gap-free series per financial year (call inside a transaction)."""
    fy = financial_year(now)
    prefix = platform_setting(master, "invoice_prefix", "FHR") or "FHR"
    with master.transaction():
        master.execute(
            "INSERT INTO invoice_counters (fy, last_seq) VALUES (?, 1) "
            "ON CONFLICT(fy) DO UPDATE SET last_seq = last_seq + 1",
            (fy,),
        )
        row = master.query_one("SELECT last_seq FROM invoice_counters WHERE fy = ?", (fy,))
    return f"{prefix}/{fy}/{int(row['last_seq']):04d}"


def generate_invoice_number(master: MasterStorage) -> str:  # kept for older callers
    return next_invoice_number(master)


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
    razorpay_order_id: str | None = None,
) -> dict[str, Any]:
    """Record a payment idempotently and activate/extend the tenant subscription.

    ``amount_paid_inr`` is what was actually received, GST included. The taxable value
    and CGST/SGST/IGST split are derived from it and frozen on the invoice row.
    """
    with master.transaction():
        if gateway_payment_id:
            existing = master.query_one(
                "SELECT * FROM tenant_subscriptions WHERE gateway_payment_id = ?",
                (gateway_payment_id,),
            )
            if existing is not None:
                return existing

        tenant = master.query_one("SELECT * FROM tenants WHERE id = ?", (tenant_id,))
        now = datetime.now(timezone.utc)
        base_dt = now
        prev = master.query_one(
            "SELECT expires_at FROM tenant_subscriptions WHERE tenant_id = ? AND status = 'paid' ORDER BY expires_at DESC LIMIT 1",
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
        invoice_no = next_invoice_number(master, now)

        cfg = gst_config(master)
        customer_gstin = str((tenant or {}).get("gstin") or "").strip().upper()
        customer_state = str((tenant or {}).get("billing_state_code") or customer_gstin[:2] or "").strip()
        parts = split_gst(float(amount_paid_inr), cfg["rate"], cfg["state_code"], customer_state)

        sub_id = master.execute(
            """
            INSERT INTO tenant_subscriptions (
                tenant_id, plan_id, invoice_number, gateway_payment_id,
                billing_cycle, amount_paid_inr, payment_method,
                starts_at, expires_at, status,
                taxable_amount_inr, cgst_inr, sgst_inr, igst_inr,
                place_of_supply, customer_gstin, razorpay_order_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'paid', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                # An early renewal starts when the current period ends, so the invoice shows the
                # real service period and MRR does not count both periods at once.
                tenant_id, plan_id, invoice_no, gateway_payment_id, billing_cycle,
                round(float(amount_paid_inr), 2), payment_method, _iso(base_dt), _iso(expires),
                parts["taxable"], parts["cgst"], parts["sgst"], parts["igst"],
                customer_state, customer_gstin, razorpay_order_id,
            ),
        )
        master.execute(
            "UPDATE tenants SET plan_id = ?, status = 'active' WHERE id = ? AND is_primary = 0",
            (plan_id, tenant_id),
        )
        master.execute("UPDATE tenants SET plan_id = ? WHERE id = ? AND is_primary = 1", (plan_id, tenant_id))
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


def fetch_razorpay_payment(*, key_id: str, key_secret: str, payment_id: str) -> dict[str, Any]:
    """Ask Razorpay what was really paid (never trust amounts sent by a browser)."""
    import httpx

    res = httpx.get(f"https://api.razorpay.com/v1/payments/{payment_id}", auth=(key_id, key_secret), timeout=15.0)
    res.raise_for_status()
    return res.json()


def create_checkout_order(
    master: MasterStorage,
    settings: Any,
    *,
    tenant: dict[str, Any],
    plan: dict[str, Any],
    billing_cycle: str,
    active_employees: int,
    created_by: str,
) -> dict[str, Any]:
    """Create a Razorpay order and remember exactly what it is for and how much it costs."""
    if billing_cycle not in ("monthly", "yearly"):
        raise ValueError("Invalid billing cycle.")
    quote = quote_plan(master, plan, active_employees, billing_cycle)
    if quote["total"] <= 0:
        raise ValueError("Plan amount must be greater than zero for online checkout.")
    order = create_razorpay_order(
        key_id=settings.razorpay_key_id,
        key_secret=settings.razorpay_key_secret,
        amount_inr=quote["total"],
        receipt=f"{tenant['slug']}-{billing_cycle}-{secrets.token_hex(3)}",
        notes={"tenant_slug": tenant["slug"], "plan_id": str(plan["id"]), "billing_cycle": billing_cycle},
    )
    master.execute(
        "INSERT INTO razorpay_orders (order_id, tenant_id, plan_id, billing_cycle, amount_paise, status, created_by) "
        "VALUES (?, ?, ?, ?, ?, 'created', ?)",
        (order["id"], tenant["id"], plan["id"], billing_cycle, int(order["amount"]), created_by),
    )
    return {**order, "quote": quote}


class PaymentRejected(ValueError):
    """The payment does not match its order; nothing was recorded.

    ``pending`` is true when the only problem is that Razorpay has not captured the
    payment yet: the ``payment.captured`` webhook will apply it later.
    """

    def __init__(self, message: str, *, pending: bool = False) -> None:
        super().__init__(message)
        self.pending = pending


def settle_razorpay_payment(
    master: MasterStorage,
    settings: Any,
    *,
    order_id: str,
    payment_id: str,
    payment: dict[str, Any] | None = None,
    actor: str,
) -> dict[str, Any]:
    """Record a captured payment against its stored order, once.

    ``payment`` is the signed webhook entity; when absent (browser checkout callback) the
    payment is fetched from Razorpay. The order row fixes tenant, plan, cycle and amount,
    so a headcount change after checkout or a tampered form cannot change what is applied.
    """
    order = master.query_one("SELECT * FROM razorpay_orders WHERE order_id = ?", (order_id,))
    if order is None:
        raise PaymentRejected("Unknown order.")
    if order["status"] == "paid" and order.get("payment_id"):
        existing = master.query_one(
            "SELECT * FROM tenant_subscriptions WHERE gateway_payment_id = ?", (order["payment_id"],)
        )
        if existing:
            return existing
    if payment is None:
        payment = fetch_razorpay_payment(
            key_id=settings.razorpay_key_id, key_secret=settings.razorpay_key_secret, payment_id=payment_id
        )
    problems = []
    if str(payment.get("id") or "") != payment_id:
        problems.append("payment id")
    if str(payment.get("order_id") or "") != order_id:
        problems.append("order id")
    if str(payment.get("status") or "") != "captured":
        problems.append(f"status {payment.get('status')!r}")
    if str(payment.get("currency") or "INR").upper() != "INR":
        problems.append("currency")
    if int(payment.get("amount") or 0) != int(order["amount_paise"]):
        problems.append("amount")
    tenant = master.query_one("SELECT slug FROM tenants WHERE id = ?", (order["tenant_id"],))
    if problems:
        not_captured_only = problems == [p for p in problems if p.startswith("status")]
        if not not_captured_only:  # an authorised-but-not-captured payment may still settle later
            master.execute(
                "UPDATE razorpay_orders SET status = 'mismatch', payment_id = COALESCE(payment_id, ?) "
                "WHERE order_id = ? AND status != 'paid'",
                (payment_id, order_id),
            )
        master.log_audit(
            actor,
            "RAZORPAY_PAYMENT_REJECTED",
            target_tenant_slug=tenant["slug"] if tenant else None,
            details={"order_id": order_id, "payment_id": payment_id, "problems": problems,
                     "expected_paise": order["amount_paise"], "received_paise": payment.get("amount")},
        )
        raise PaymentRejected("Payment does not match the order: " + ", ".join(problems) + ".",
                              pending=not_captured_only)
    sub = record_subscription(
        master,
        tenant_id=int(order["tenant_id"]),
        plan_id=int(order["plan_id"]),
        billing_cycle=order["billing_cycle"],
        amount_paid_inr=int(payment["amount"]) / 100.0,
        payment_method="razorpay",
        gateway_payment_id=payment_id,
        admin_email=actor,
        razorpay_order_id=order_id,
    )
    master.execute(
        "UPDATE razorpay_orders SET status = 'paid', payment_id = ?, paid_at = datetime('now') WHERE order_id = ?",
        (payment_id, order_id),
    )
    return sub


def monthly_recurring_revenue(master: MasterStorage) -> float:
    """MRR from what customers actually pay (GST excluded, yearly plans spread over 12 months)."""
    rows = master.query(
        """
        SELECT s.billing_cycle, s.amount_paid_inr, s.taxable_amount_inr
        FROM tenant_subscriptions s
        JOIN tenants t ON t.id = s.tenant_id
        WHERE s.status = 'paid' AND t.is_primary = 0 AND t.archived_at IS NULL
          AND s.expires_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
          AND s.starts_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        """
    )
    total = 0.0
    for r in rows:
        value = float(r["taxable_amount_inr"] or 0) or float(r["amount_paid_inr"] or 0)
        total += value / 12.0 if r["billing_cycle"] == "yearly" else value
    return round(total, 2)


#: Renewal reminders go out this many whole days before the end date.
REMINDER_DAYS = (7, 3, 1)


def evaluate_expiry_and_reminders(master: MasterStorage, *, grace_days: int | None = None) -> dict[str, list[str]]:
    """Move tenants through ``active/trial -> past_due -> expired`` and list reminder candidates.

    Full access continues for the grace period, then the workspace is read-only
    (``past_due``) for :data:`~app.tenant_resolver.PAST_DUE_DAYS`, then ``expired``.
    """
    from ..tenant_resolver import GRACE_DAYS, PAST_DUE_DAYS

    grace = GRACE_DAYS if grace_days is None else grace_days
    now = datetime.now(timezone.utc)
    expired_slugs: list[str] = []
    past_due_slugs: list[str] = []
    reminder_slugs: list[str] = []

    tenants = master.query(
        """
        SELECT t.id, t.slug, t.status, t.is_primary, t.trial_ends_at,
               (SELECT MAX(expires_at) FROM tenant_subscriptions s
                 WHERE s.tenant_id = t.id AND s.status = 'paid') AS sub_expires_at
        FROM tenants t
        WHERE t.is_primary = 0 AND t.archived_at IS NULL AND t.status IN ('active', 'trial', 'past_due')
        """
    )
    for t in tenants:
        # Manually activated tenants without a subscription row (billed offline) never lapse.
        raw_exp = t["sub_expires_at"] or (t["trial_ends_at"] if t["status"] in ("trial", "past_due") else None)
        if not raw_exp:
            continue
        try:
            exp_dt = datetime.fromisoformat(str(raw_exp).replace("Z", "+00:00").replace(" ", "T"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        days_left = (exp_dt - now).total_seconds() / 86400.0
        if days_left < -(grace + PAST_DUE_DAYS):
            master.execute("UPDATE tenants SET status = 'expired' WHERE id = ?", (t["id"],))
            expired_slugs.append(t["slug"])
        elif days_left < -grace:
            if t["status"] != "past_due":
                master.execute("UPDATE tenants SET status = 'past_due' WHERE id = ?", (t["id"],))
                past_due_slugs.append(t["slug"])
        elif days_left >= 0:
            if t["status"] == "past_due":  # renewed manually: restore access
                master.execute("UPDATE tenants SET status = 'active' WHERE id = ?", (t["id"],))
            whole = int(days_left) + (0 if days_left == int(days_left) else 1)
            if whole in REMINDER_DAYS:
                reminder_slugs.append(t["slug"])

    return {"expired": expired_slugs, "past_due": past_due_slugs, "reminders": reminder_slugs}


def run_daily_billing_checks(master: MasterStorage, tenant_pool: Any = None, *, force: bool = True) -> dict[str, list[str]]:
    """Lifecycle transitions and 7/3/1-day renewal reminders to company admins.

    The background worker calls this with ``force=False``: it then runs at most once a
    day (guarded by ``last_billing_check`` in ``platform_settings``) instead of every tick.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not force and platform_setting(master, "last_billing_check") == today:
        return {"expired": [], "past_due": [], "reminders": [], "skipped": ["already ran today"]}
    master.execute(
        "INSERT INTO platform_settings (key, value) VALUES ('last_billing_check', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (today,),
    )
    result = evaluate_expiry_and_reminders(master)
    if tenant_pool is None:
        return result
    for slug in result["expired"] + result["past_due"]:
        tenant_pool.invalidate(slug)
    for slug in result["reminders"]:
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            continue
        try:
            t_storage, t_settings = tenant_pool.get(tenant)
            renew_url = f"{t_settings.public_base_url.rstrip('/')}/billing"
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
                        VALUES ('email', ?, 'Your Fakhri HRMS subscription renews soon', ?,
                                'billing_reminder', 'pending', datetime('now'))
                        """,
                        (
                            email,
                            f"<p>Your {html.escape(str(tenant['org_name']))} subscription ends soon. "
                            f"Renew from <a href=\"{html.escape(renew_url)}\">{html.escape(renew_url)}</a> "
                            "to keep full access. After the end date you have a few days of full access, "
                            "then the workspace becomes read-only until it is renewed.</p>",
                        ),
                    )
            _mark_notify_pending(master, slug)
        except Exception:
            logger.exception("billing reminder check failed for tenant=%s", slug)
    return result


def _mark_notify_pending(master: MasterStorage, slug: str) -> None:
    try:
        from ..shared_state import store

        store().put(f"notify_pending:{slug}", 1, 86400)
    except Exception:  # pragma: no cover
        pass


def render_invoice_html(master: MasterStorage, tenant: dict[str, Any], sub: dict[str, Any], *, back_url: str = "") -> str:
    """GST tax invoice (or bill of supply when GST is not registered), printable to PDF."""
    from ..numfmt import in_words, inr as _inr

    inr = lambda v: _inr(v, paise="always")

    e = lambda v: html.escape(str(v if v is not None else ""), quote=True)
    cfg = gst_config(master)
    total = float(sub.get("amount_paid_inr") or 0)
    taxable = float(sub.get("taxable_amount_inr") or 0)
    cgst, sgst, igst = (float(sub.get(k) or 0) for k in ("cgst_inr", "sgst_inr", "igst_inr"))
    if not taxable and total:  # rows written before GST fields existed
        parts = split_gst(total, cfg["rate"], cfg["state_code"], str(sub.get("place_of_supply") or ""))
        taxable, cgst, sgst, igst = parts["taxable"], parts["cgst"], parts["sgst"], parts["igst"]
    registered = bool(cfg["gstin"])
    title = "Tax Invoice" if registered else "Invoice"
    half = cfg["rate"] / 2
    tax_rows = ""
    if cgst or sgst:
        tax_rows += f"<tr><td>CGST @ {half:g}%</td><td class=r>{e(inr(cgst))}</td></tr>"
        tax_rows += f"<tr><td>SGST @ {half:g}%</td><td class=r>{e(inr(sgst))}</td></tr>"
    if igst:
        tax_rows += f"<tr><td>IGST @ {cfg['rate']:g}%</td><td class=r>{e(inr(igst))}</td></tr>"
    customer_gstin = sub.get("customer_gstin") or tenant.get("gstin") or ""
    legal = tenant.get("billing_legal_name") or tenant.get("org_name")
    back = f'<a href="{e(back_url)}">Back</a>' if back_url else ""
    return f"""<!doctype html><html lang="en-IN"><head><meta charset="utf-8"><title>{title} {e(sub['invoice_number'])}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:32px auto;padding:20px;color:#0f172a;font-size:14px}}
.box{{border:1px solid #cbd5e1;border-radius:8px;padding:24px}}h1{{font-size:20px;margin:0}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin:18px 0}}.muted{{color:#475569}}
table{{width:100%;border-collapse:collapse;margin-top:8px}}td,th{{padding:8px;border-bottom:1px solid #e2e8f0;text-align:left}}
.r{{text-align:right}}.tot td{{font-weight:700;border-top:2px solid #0f172a}}
@media print{{.noprint{{display:none}}body{{margin:0}}.box{{border:0}}}}</style></head>
<body><div class="box">
<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px">
<div><h1>{title}</h1><div class="muted">Original for recipient</div></div>
<div class="r"><strong>{e(sub['invoice_number'])}</strong><br><span class="muted">Date: {e(str(sub.get('created_at') or sub['starts_at'])[:10])}</span></div></div>
<div class="grid">
<div><div class="muted">Supplier</div><strong>{e(cfg['legal_name'])}</strong><br>{e(cfg['address'])}
{f"<br>GSTIN: <strong>{e(cfg['gstin'])}</strong>" if registered else ""}
{f"<br>State code: {e(cfg['state_code'])}" if cfg['state_code'] else ""}</div>
<div><div class="muted">Billed to</div><strong>{e(legal)}</strong><br>{e(tenant.get('billing_address') or '')}
{f"<br>GSTIN: <strong>{e(customer_gstin)}</strong>" if customer_gstin else ""}
<br>Place of supply: {e(sub.get('place_of_supply') or tenant.get('billing_state_code') or '-')}</div></div>
<table><tr><th>Description</th><th>SAC</th><th class=r>Amount</th></tr>
<tr><td>{e(sub.get('plan_name') or 'Subscription')} plan, {e(sub['billing_cycle'])} subscription<br>
<span class="muted">Service period {e(str(sub['starts_at'])[:10])} to {e(str(sub['expires_at'])[:10])}</span></td>
<td>{e(cfg['sac'])}</td><td class=r>{e(inr(taxable))}</td></tr></table>
<table style="max-width:360px;margin-left:auto"><tr><td>Taxable value</td><td class=r>{e(inr(taxable))}</td></tr>
{tax_rows}<tr class="tot"><td>Total</td><td class=r>{e(inr(total))}</td></tr></table>
<p><strong>Amount in words:</strong> {e(in_words(total))}</p>
<p class="muted">Paid by {e(sub.get('payment_method'))} {e(sub.get('gateway_payment_id') or '')}. Tax payable on reverse charge: No.
{'' if registered else ' The supplier is not registered under GST; no GST is charged.'}</p>
<div class="noprint" style="margin-top:20px;display:flex;gap:12px;align-items:center">
<button onclick="window.print()" style="padding:8px 16px;cursor:pointer">Print or save as PDF</button>{back}</div>
</div></body></html>"""
