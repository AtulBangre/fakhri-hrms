"""Self-serve subscription page for company admins (SaaS mode only).

Shows the plan, usage against limits, the renewal date and invoices, lets the admin
enter GST details and pay or upgrade with Razorpay Checkout. Stays reachable while a
workspace is past due or expired, so customers can always pay without calling support.
"""

from __future__ import annotations

import logging
import re
from html import escape
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import auth, notify
from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_client_ip, get_storage, redirect, render
from ..entitlements import plan_usage
from ..rbac import has_full_access, require_full_access, user_has_permission

logger = logging.getLogger("hrms.billing")

router = APIRouter(tags=["billing"])

GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

#: Razorpay Checkout runs a script and an iframe from these hosts on this page only.
CHECKOUT_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://checkout.razorpay.com; "
    "style-src 'self' 'unsafe-inline'; font-src 'self'; "
    "img-src 'self' data: blob: https://*.razorpay.com; connect-src 'self' https://*.razorpay.com; "
    "frame-src https://api.razorpay.com https://checkout.razorpay.com; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
)


def _context(request: Request) -> tuple[Any, Any, dict[str, Any]]:
    master = getattr(request.app.state, "master_db", None)
    tenant = getattr(request.state, "tenant", None)
    if master is None or tenant is None:
        raise HTTPException(status_code=404, detail="Billing is managed by your administrator.")
    tenant_settings = getattr(request.state, "tenant_settings", None) or request.app.state.settings
    return master, tenant_settings, tenant


def require_billing_admin(request: Request, user: SessionUser = Depends(require_hr), storage=Depends(get_storage)) -> SessionUser:
    """Company admins and HR; staff need the Settings permission."""
    if user.is_limited and not user_has_permission(storage, user, "settings.manage"):
        raise HTTPException(status_code=403, detail="Permission 'settings.manage' is required.")
    if getattr(user, "support_mode", False):
        raise HTTPException(status_code=403, detail="Billing is not available in a support session.")
    return user


def _active_employees(storage) -> int:
    row = storage.query_one("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'") or {}
    return int(row.get("n") or 0)


@router.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request, user: SessionUser = Depends(require_billing_admin), storage=Depends(get_storage)):
    from ..platform.billing import gst_config, quote_plan
    from ..tenant_resolver import effective_status, subscription_end, tenant_access

    master, settings, tenant = _context(request)
    fresh = master.get_tenant_by_slug(tenant["slug"]) or tenant
    plans = master.query("SELECT * FROM plans WHERE is_active = 1 ORDER BY monthly_base_inr")
    employees = _active_employees(storage)
    for p in plans:
        p["quote_monthly"] = quote_plan(master, p, employees, "monthly")
        p["quote_yearly"] = quote_plan(master, p, employees, "yearly")
    invoices = master.query(
        """
        SELECT s.*, p.name AS plan_name FROM tenant_subscriptions s JOIN plans p ON p.id = s.plan_id
        WHERE s.tenant_id = ? ORDER BY s.id DESC LIMIT 50
        """,
        (fresh["id"],),
    )
    end = subscription_end(fresh)
    level, _code, access_msg = tenant_access(fresh)
    response = render(
        request,
        "billing.html",
        active="billing",
        user=user,
        tenant=fresh,
        plans=plans,
        usage=plan_usage(storage, fresh),
        may_export=has_full_access(storage, user),
        invoices=invoices,
        ends_on=end.date().isoformat() if end else None,
        status=effective_status(fresh),
        access_level=level,
        access_msg=access_msg,
        gst=gst_config(master),
        razorpay_ready=bool(settings.razorpay_key_id and settings.razorpay_key_secret),
    )
    response.headers["Content-Security-Policy"] = CHECKOUT_CSP
    return response


@router.post("/billing/details")
def billing_details(
    request: Request,
    csrf: str = Form(..., alias="_csrf"),
    legal_name: str = Form(""),
    gstin: str = Form(""),
    address: str = Form(""),
    state_code: str = Form(""),
    billing_email: str = Form(""),
    user: SessionUser = Depends(require_billing_admin),
):
    verify_form_csrf(user, csrf)
    master, _settings, tenant = _context(request)
    clean_gstin = gstin.strip().upper().replace(" ", "")
    if clean_gstin and not GSTIN_RE.match(clean_gstin):
        return redirect("/billing", err="That GSTIN does not look right. It has 15 characters, for example 27AAPFU0939F1ZV.")
    clean_state = (state_code.strip() or clean_gstin[:2])[:2]
    if clean_state and not clean_state.isdigit():
        return redirect("/billing", err="State code is the two-digit GST state code, for example 27 for Maharashtra.")
    email = billing_email.strip().lower()
    if email and ("@" not in email or len(email) > 200):
        return redirect("/billing", err="Enter a valid billing email address.")
    master.execute(
        "UPDATE tenants SET billing_legal_name = ?, gstin = ?, billing_address = ?, billing_state_code = ?, "
        "billing_email = ? WHERE id = ?",
        (legal_name.strip()[:200], clean_gstin, address.strip()[:500], clean_state, email, tenant["id"]),
    )
    master.log_audit(f"tenant:{user.username}", "UPDATE_BILLING_DETAILS", target_tenant_slug=tenant["slug"],
                     details={"gstin": clean_gstin, "state_code": clean_state})
    pool = getattr(request.app.state, "tenant_pool", None)
    if pool:
        pool.invalidate(tenant["slug"])
    return redirect("/billing", ok="Billing details saved. They appear on your next invoice.")


@router.post("/billing/order")
def billing_order(
    request: Request,
    csrf: str = Form(..., alias="_csrf"),
    plan_id: int = Form(...),
    billing_cycle: str = Form("monthly"),
    user: SessionUser = Depends(require_billing_admin),
    storage=Depends(get_storage),
):
    from ..entitlements import check_plan_limit
    from ..platform.billing import create_checkout_order

    verify_form_csrf(user, csrf)
    master, settings, tenant = _context(request)
    plan = master.query_one("SELECT * FROM plans WHERE id = ? AND is_active = 1", (plan_id,))
    if plan is None:
        return JSONResponse({"ok": False, "error": "That plan is not available."}, status_code=404)
    if not (settings.razorpay_key_id and settings.razorpay_key_secret):
        return JSONResponse({"ok": False, "error": "Online payment is not set up yet. Please contact support."}, status_code=503)
    target = {**tenant, "max_employees": plan["max_employees"], "max_kiosks": plan["max_kiosks"], "is_primary": 0}
    over = check_plan_limit(storage, target, "employees", adding=0) or check_plan_limit(storage, target, "kiosks", adding=0)
    if over:
        return JSONResponse({"ok": False, "error": "This plan is too small for your current usage. " + over}, status_code=400)
    try:
        order = create_checkout_order(
            master, settings, tenant=tenant, plan=plan, billing_cycle=billing_cycle,
            active_employees=_active_employees(storage), created_by=f"tenant:{user.username}",
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception:
        logger.exception("Razorpay order failed for tenant=%s", tenant["slug"])
        return JSONResponse({"ok": False, "error": "Could not start the payment. Please try again in a minute."}, status_code=502)
    fresh = master.get_tenant_by_slug(tenant["slug"]) or tenant
    return JSONResponse({
        "ok": True,
        "key_id": settings.razorpay_key_id,
        "order_id": order["id"],
        "amount": order["amount"],
        "currency": order.get("currency", "INR"),
        "name": "Fakhri HRMS",
        "description": f"{plan['name']} plan ({billing_cycle})",
        "prefill_email": fresh.get("billing_email") or "",
    })


@router.post("/billing/verify")
def billing_verify(
    request: Request,
    csrf: str = Form(..., alias="_csrf"),
    razorpay_order_id: str = Form(...),
    razorpay_payment_id: str = Form(...),
    razorpay_signature: str = Form(...),
    user: SessionUser = Depends(require_billing_admin),
):
    from ..platform.billing import PaymentRejected, settle_razorpay_payment, verify_razorpay_payment_signature

    verify_form_csrf(user, csrf)
    master, settings, tenant = _context(request)
    if not verify_razorpay_payment_signature(
        razorpay_order_id, razorpay_payment_id, razorpay_signature, settings.razorpay_key_secret
    ):
        return JSONResponse({"ok": False, "error": "The payment could not be verified."}, status_code=403)
    order = master.query_one("SELECT tenant_id FROM razorpay_orders WHERE order_id = ?", (razorpay_order_id.strip(),))
    if order is None or int(order["tenant_id"]) != int(tenant["id"]):
        return JSONResponse({"ok": False, "error": "This payment is not for this workspace."}, status_code=400)
    try:
        sub = settle_razorpay_payment(
            master, settings, order_id=razorpay_order_id.strip(), payment_id=razorpay_payment_id.strip(),
            actor=f"tenant:{user.username}",
        )
    except PaymentRejected as exc:
        if exc.pending:
            return JSONResponse({
                "ok": False,
                "error": "Payment received but not yet confirmed by Razorpay. It will be applied automatically "
                         "within a few minutes; if not, contact support with your payment ID.",
            }, status_code=202)
        return JSONResponse({
            "ok": False,
            "error": "This payment does not match the order, so it was not applied. Please contact support "
                     f"with your payment ID ({razorpay_payment_id.strip()[:40]}).",
        }, status_code=400)
    except Exception:
        logger.exception("Razorpay verification failed for tenant=%s", tenant["slug"])
        return JSONResponse({
            "ok": False,
            "error": "Payment received. We could not confirm it with Razorpay just now; it will be applied automatically.",
        }, status_code=202)
    pool = getattr(request.app.state, "tenant_pool", None)
    if pool:
        pool.invalidate(tenant["slug"])
    return JSONResponse({"ok": True, "invoice_number": sub.get("invoice_number")})


@router.get("/billing/invoices/{sub_id}", response_class=HTMLResponse)
def billing_invoice(request: Request, sub_id: int, user: SessionUser = Depends(require_billing_admin)):
    from ..platform.billing import render_invoice_html

    master, _settings, tenant = _context(request)
    sub = master.query_one(
        "SELECT s.*, p.name AS plan_name FROM tenant_subscriptions s JOIN plans p ON p.id = s.plan_id "
        "WHERE s.id = ? AND s.tenant_id = ?",
        (sub_id, tenant["id"]),
    )
    if sub is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    fresh = master.get_tenant_by_slug(tenant["slug"]) or tenant
    return HTMLResponse(render_invoice_html(master, fresh, sub, back_url="/billing"))


# ------------------------------------------------------- data export and closure
#: Tables in the export, with columns that must never leave the server.
#: Never exported: short-lived security data, device push tokens, and messages that may contain sign-in codes.
EXPORT_SKIP_TABLES = frozenset({
    "login_attempts", "otp_codes", "password_tokens", "mobile_devices", "notifications", "sqlite_sequence",
})
#: Columns left out of the export (secrets, and what would identify an anonymous sender).
EXPORT_HIDDEN_COLUMNS: dict[str, tuple[str, ...]] = {
    "users": ("password_hash", "salt", "totp_secret", "passkeys_json"),
    "kiosk_devices": ("device_token_hash",),
    "anonymous_feedback": ("sender_hash",),
}
_SECRET_SETTING = re.compile(r"password|passkey|secret|token|api_key|_key$|db_url|credential|^push", re.I)


def export_tables(storage) -> list[str]:
    """Every table except the named exclusions, so a table added later is exported by default."""
    rows = storage.query("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    return [r["name"] for r in rows if r["name"] not in EXPORT_SKIP_TABLES and not r["name"].startswith("sqlite_")]


def build_data_export(storage, uploads_dir) -> Path:
    """ZIP of every business table as CSV plus uploaded files (temporary file path)."""
    import csv
    import io
    import tempfile
    import zipfile

    from ..services.csvsafe import neutralize

    fd = tempfile.NamedTemporaryFile(prefix="hrms-export-", suffix=".zip", delete=False)
    fd.close()
    path = Path(fd.name)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for table in export_tables(storage):
            hidden = EXPORT_HIDDEN_COLUMNS.get(table, ())
            rows = storage.query(f'SELECT * FROM "{table}"')  # noqa: S608 - names come from the schema
            if table == "app_settings":
                rows = [r for r in rows if not _SECRET_SETTING.search(r["key"])]
            buf = io.StringIO()
            writer = csv.writer(buf)
            cols = [c for c in (rows[0].keys() if rows else []) if c not in hidden]
            writer.writerow(cols)
            for r in rows:
                writer.writerow([neutralize(r.get(c)) for c in cols])
            zf.writestr(f"{table}.csv", buf.getvalue())
        up = Path(uploads_dir) if uploads_dir else None
        if up and up.is_dir():
            for f in up.rglob("*"):
                if f.is_file():
                    zf.write(f, f"uploads/{f.relative_to(up)}")
        zf.writestr("README.txt", "Fakhri HRMS data export. One CSV per table; uploaded files under uploads/.\n")
    return path


@router.get("/billing/export.zip")
def data_export_link(user: SessionUser = Depends(require_billing_admin)):
    """Old links and bookmarks: the download now asks for the password on the Billing page."""
    return redirect("/billing#your-data")


@router.post("/billing/export.zip")
def data_export(
    request: Request,
    user: SessionUser = Depends(require_billing_admin),
    _full: SessionUser = Depends(require_full_access),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    password: str = Form(""),
):
    """Everything the organisation stored, for portability (DPDP Act) or before leaving."""
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask

    verify_form_csrf(user, csrf)
    refused = auth.confirm_password(storage, user, password, get_client_ip(request))
    if refused:
        return redirect("/billing#your-data", err=refused)
    master, _settings, tenant = _context(request)
    t_settings = getattr(request.state, "tenant_settings", None)
    uploads = (t_settings.data_dir / "uploads") if t_settings is not None else None
    path = build_data_export(storage, uploads)
    storage.audit(actor=user.username, action="DATA_EXPORT", entity="organisation", detail="full data export downloaded")
    for address in notify.hr_emails(storage, t_settings):
        notify.queue(
            storage, channel="email", recipient=address, category="security", settings=t_settings,
            subject="Your company's full HR data was downloaded",
            body=f"The login {escape(user.username)} downloaded a full export of your HR data, including salaries and bank "
                 "details. If you did not expect this, change that login's password and sign it out everywhere "
                 "from Settings, Logins.",
        )
    master.log_audit(f"tenant:{user.username}", "TENANT_DATA_EXPORT", target_tenant_slug=tenant["slug"])
    return FileResponse(
        path, media_type="application/zip", filename=f"{tenant['slug']}-hrms-export.zip",
        headers={"Cache-Control": "no-store"}, background=BackgroundTask(path.unlink, missing_ok=True),
    )


@router.post("/billing/close-account")
def request_closure(
    request: Request,
    csrf: str = Form(..., alias="_csrf"),
    confirm_slug: str = Form(""),
    cancel: str = Form(""),
    user: SessionUser = Depends(require_billing_admin),
    storage=Depends(get_storage),
):
    """Ask for the workspace and all its data to be deleted after a 30-day cooling-off period."""
    verify_form_csrf(user, csrf)
    if user.role not in ("admin", "hr"):
        raise HTTPException(status_code=403, detail="Only the company admin can close the account.")
    master, _settings, tenant = _context(request)
    if cancel:
        master.execute("UPDATE tenants SET deletion_requested_at = NULL, deletion_requested_by = NULL WHERE id = ?",
                       (tenant["id"],))
        master.log_audit(f"tenant:{user.username}", "TENANT_DELETION_CANCELLED", target_tenant_slug=tenant["slug"])
        storage.audit(actor=user.username, action="ACCOUNT_CLOSURE_CANCELLED", entity="organisation")
        return redirect("/billing", ok="Account closure cancelled. Nothing will be deleted.")
    if confirm_slug.strip().lower() != tenant["slug"]:
        return redirect("/billing", err=f"Type your company code '{tenant['slug']}' to confirm.")
    master.execute(
        "UPDATE tenants SET deletion_requested_at = datetime('now'), deletion_requested_by = ? WHERE id = ?",
        (user.username, tenant["id"]),
    )
    master.log_audit(f"tenant:{user.username}", "TENANT_DELETION_REQUESTED", target_tenant_slug=tenant["slug"])
    storage.audit(actor=user.username, action="ACCOUNT_CLOSURE_REQUESTED", entity="organisation")
    pool = getattr(request.app.state, "tenant_pool", None)
    if pool:
        pool.invalidate(tenant["slug"])
    return redirect("/billing", ok="Closure requested. Your data is deleted after 30 days; you can cancel until then. "
                                   "Download your data export first.")
