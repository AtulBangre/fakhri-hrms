"""Independent Platform Owner Portal routes (``platform.hrms.fakhriitservices.com``)."""

from __future__ import annotations

import logging

import csv
import hashlib
import hmac
import html as html_lib
import io
import json
import re
import base64
import secrets
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import BackgroundTasks, APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from ..auth import hash_password, revoke_token, verify_password
from ..config import Settings
from ..deps import get_client_ip
from ..services.csvsafe import neutralize as csv_neutralize
from .auth import (
    PLATFORM_COOKIE,
    PlatformAdmin,
    authenticate_platform_admin,
    clear_platform_login_failures,
    create_support_token,
    encrypt_secret,
    generate_totp_secret,
    get_platform_session,
    is_platform_login_locked,
    record_platform_login_failure,
    sign_platform_session,
    verify_platform_csrf,
    verify_totp_code,
)
from .backup_offsite import create_encrypted_snapshot, run_tenant_backups
from .billing import (
    PaymentRejected,
    create_checkout_order,
    create_razorpay_order,
    monthly_recurring_revenue,
    render_invoice_html,
    settle_razorpay_payment,
    record_subscription,
    run_daily_billing_checks,
    verify_razorpay_payment_signature,
    verify_razorpay_signature,
)
from .master_db import MasterStorage
from .onboarding_excel import (
    MAX_XLSX_BYTES,
    analyze_onboarding_xlsx,
    build_onboarding_template_xlsx,
    parse_and_validate_onboarding_xlsx,
)
from .provisioning import (
    MAX_LOGO_BYTES,
    approve_trial_lead,
    onboard_excel_into_tenant,
    provision_tenant,
    validate_slug,
)
from .public_api import build_public_router

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

ALL_MODULE_KEYS: tuple[tuple[str, str], ...] = (
    ("core", "Core HR & Passkeys"),
    ("attendance", "Attendance, Shifts & Leave"),
    ("biometric_kiosk", "Face Kiosk & Field GPS"),
    ("payroll", "Payroll, Payslip Studio & Tax"),
    ("loans_expenses", "Loans, Advances & Expenses"),
    ("performance_docs", "Appraisals, Letters & Assets"),
    ("omnichannel_apk", "WhatsApp, Mobile APK & Voice"),
    ("ai_cloud", "Ask HR AI, Audit & Cloud Sync"),
)

logger = logging.getLogger("hrms.platform.routes")


def _get_master(request: Request) -> MasterStorage:
    master = getattr(request.app.state, "master_db", None)
    if master is None:
        raise HTTPException(status_code=503, detail="Platform master database not initialized.")
    return master


def _get_base_settings(request: Request) -> Settings:
    return request.app.state.settings


def _delete_face_collection(request: Request, master: MasterStorage, settings: Settings, tenant: dict[str, Any]) -> str:
    """Delete an organisation's enrolled faces; returns what happened, for the audit log."""
    from ..face import FaceServiceError

    name = str(tenant["face_collection"] or "").strip()
    if not name:
        return "none stored"
    shared = master.query_one("SELECT slug FROM tenants WHERE face_collection = ? AND id != ?", (name, tenant["id"]))
    if shared is not None or name == settings.face_collection:
        return "kept: another organisation uses the same collection"
    face = getattr(request.app.state, "face", None)
    if face is None:
        return "face service is not configured"
    try:
        return "deleted" if face.delete_collection(name) else "none stored"
    except FaceServiceError as exc:
        logger.warning("face collection %s not deleted: %s", name, exc)
        return "face service did not answer"


_TOTP_EXEMPT_PREFIXES = ("/account", "/logout", "/login")


def _needs_totp_setup(request: Request, admin: PlatformAdmin) -> bool:
    """With HRMS_STRICT_PRODUCTION, platform admins must turn on two-step verification first."""
    if not getattr(_get_base_settings(request), "strict_production", False):
        return False
    if request.url.path.startswith(_TOTP_EXEMPT_PREFIXES):
        return False
    row = _get_master(request).query_one("SELECT totp_secret FROM platform_admins WHERE id = ?", (admin.id,))
    return not (row and row.get("totp_secret"))


def _require_admin(request: Request) -> PlatformAdmin:
    admin = get_platform_session(request, _get_base_settings(request))
    if admin is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Platform login required.")
    if _needs_totp_setup(request, admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Turn on two-step verification on the Account page first.")
    return admin


def _require_admin_or_redirect(request: Request) -> PlatformAdmin | RedirectResponse:
    admin = get_platform_session(request, _get_base_settings(request))
    if admin is None:
        return RedirectResponse("/login", status_code=303)
    if _needs_totp_setup(request, admin):
        return _redir("/account", err="Turn on two-step verification to continue. It is required for platform admins.")
    return admin


#: Signs the messages this process puts in its own redirects, so a link cannot invent one.
_MESSAGE_KEY = secrets.token_bytes(32)


def _message_sig(text: str) -> str:
    return hmac.new(_MESSAGE_KEY, text.encode("utf-8"), hashlib.sha256).hexdigest()[:20]


def _redir(url: str, *, ok: str | None = None, err: str | None = None, anchor: str = "") -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    text = ok or err
    if text:
        url = f"{url}{sep}{'ok' if ok else 'err'}={quote(text)}&sig={_message_sig(text)}"
    if anchor:
        url = f"{url}#{anchor}"
    return RedirectResponse(url, status_code=303)


TEMP_SECRET_COOKIE = "hrms_plat_temp_tok"


def _cookie_key(settings: Any) -> str:
    """Key for the short-lived 2FA cookies (never the raw secret, never empty)."""
    from .auth import derive_key

    return derive_key(settings, "platform-2fa-cookies").hex()

#: Platform-wide business settings shown on the Integrations page.
BUSINESS_SETTING_DEFAULTS = {
    "supplier_legal_name": "Fakhri IT Services",
    "supplier_gstin": "",
    "supplier_address": "",
    "supplier_state_code": "",
    "supplier_sac": "997331",
    "gst_rate_percent": "18",
    "prices_include_gst": "0",
    "invoice_prefix": "FHR",
    "auto_approve_trials": "1",
}


def _stash_temp_secret(resp: Response, text: str, *, secure: bool) -> None:
    """Show a generated password once. The cookie carries only a random handle; the
    secret itself sits in the shared store for two minutes and is deleted when shown."""
    from ..shared_state import store

    tok = secrets.token_urlsafe(24)
    store().put(f"plat_temp:{tok}", text, 120)
    resp.set_cookie(TEMP_SECRET_COOKIE, tok, httponly=True, samesite="strict", secure=secure, max_age=120)


def _flash_ctx(request: Request) -> dict[str, Any]:
    from ..shared_state import store

    tok = request.cookies.get(TEMP_SECRET_COOKIE, "")
    ok, err = request.query_params.get("ok"), request.query_params.get("err")
    if not hmac.compare_digest(request.query_params.get("sig", ""), _message_sig(ok or err or "")):
        ok = err = None
    if request.query_params.get("notice") == "paid":
        ok = "Payment verified and invoice issued."
    return {
        "ok_msg": ok,
        "err_msg": err,
        "temp_secret": (store().pop(f"plat_temp:{tok}") or "") if tok else "",
    }


def _tenant_metrics(tenant: dict[str, Any]) -> dict[str, Any]:
    db_path = Path(tenant["db_path"])
    active_employees = 0
    kiosks = 0
    db_size_mb = 0.0
    if db_path.exists():
        db_size_mb = round(db_path.stat().st_size / (1024 * 1024), 2)
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            row = conn.execute("SELECT COUNT(*) FROM employees WHERE status = 'active'").fetchone()
            active_employees = int(row[0]) if row else 0
            krow = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'kiosk' AND active = 1").fetchone()
            kiosks = int(krow[0]) if krow else 0
            conn.close()
        except Exception:
            pass
    return {"active_employees": active_employees, "kiosks": kiosks, "db_size_mb": db_size_mb}


def create_platform_app(base_settings: Settings, master_db: MasterStorage) -> FastAPI:
    """Create the isolated FastAPI sub-application for the Platform Owner Portal."""
    plat = FastAPI(title="Fakhri HRMS Platform Portal", docs_url=None, redoc_url=None)
    plat.state.settings = base_settings
    plat.state.master_db = master_db

    static_dir = Path(__file__).resolve().parent.parent / "static"
    if static_dir.exists():
        plat.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    plat.include_router(build_public_router(_get_master))

    router = APIRouter()

    @router.get("/healthz", include_in_schema=False)
    def platform_health() -> dict[str, str]:
        return {"status": "ok", "scope": "platform"}

    _TOTP_CHALLENGE_COOKIE = "hrms_plat_totp_challenge"

    def _sign_totp_challenge(admin_id: int, secret_key: str) -> str:
        exp = int(time.time()) + 120
        payload = f"{admin_id}:{exp}"
        sig = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def _read_totp_challenge(tok: str | None, secret_key: str) -> int | None:
        if not tok or "." not in tok:
            return None
        payload, sig = tok.rsplit(".", 1)
        expected = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected) or ":" not in payload:
            return None
        aid_s, exp_s = payload.split(":", 1)
        try:
            if int(exp_s) < int(time.time()):
                return None
            return int(aid_s)
        except ValueError:
            return None

    def _login_ctx(
        *,
        error: str | None = None,
        info: str | None = None,
        show_totp: bool = False,
        email_value: str = "",
    ) -> dict[str, Any]:
        return {
            "error": error,
            "info": info,
            "show_totp": show_totp,
            "email_value": email_value,
        }

    @router.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", _login_ctx())

    @router.post("/login")
    def login_submit(
        request: Request,
        email: str = Form(""),
        password: str = Form(""),
        totp_code: str = Form(""),
    ):
        master = _get_master(request)
        settings = _get_base_settings(request)
        ip = get_client_ip(request)

        challenge_admin_id = _read_totp_challenge(
            request.cookies.get(_TOTP_CHALLENGE_COOKIE), _cookie_key(settings)
        )
        admin: dict[str, Any] | None = None
        if challenge_admin_id is not None and not password:
            row = master.query_one(
                "SELECT * FROM platform_admins WHERE id = ? AND is_active = 1",
                (challenge_admin_id,),
            )
            if row is not None:
                admin = dict(row)
                email = admin["email"]

        fail_key = f"{ip}:{email.strip().lower()}"
        if is_platform_login_locked(fail_key):
            return templates.TemplateResponse(
                request,
                "login.html",
                _login_ctx(
                    error="Too many failed login attempts. Please wait 10 minutes.",
                    email_value=email,
                ),
                status_code=429,
            )

        if admin is None:
            admin = authenticate_platform_admin(master, email, password)
        if admin is None:
            record_platform_login_failure(fail_key)
            master.log_audit(email.strip().lower(), "PLATFORM_LOGIN_FAILED", ip_address=ip)
            return templates.TemplateResponse(
                request,
                "login.html",
                _login_ctx(
                    error="Invalid platform email or password.",
                    email_value=email,
                ),
                status_code=401,
            )

        if admin.get("totp_secret"):
            if not totp_code.strip():
                resp = templates.TemplateResponse(
                    request,
                    "login.html",
                    _login_ctx(
                        info="2FA is enabled on this account. Enter your 6-digit Authenticator code.",
                        show_totp=True,
                        email_value=admin["email"],
                    ),
                )
                resp.set_cookie(
                    _TOTP_CHALLENGE_COOKIE,
                    _sign_totp_challenge(int(admin["id"]), _cookie_key(settings)),
                    httponly=True,
                    samesite="lax",
                    secure=settings.secure_cookies,
                    max_age=120,
                )
                return resp
            if not verify_totp_code(admin["totp_secret"], totp_code):
                record_platform_login_failure(fail_key)
                master.log_audit(admin["email"], "PLATFORM_TOTP_FAILED", ip_address=ip)
                return templates.TemplateResponse(
                    request,
                    "login.html",
                    _login_ctx(
                        error="Valid 6-digit 2FA Authenticator code is required.",
                        show_totp=True,
                        email_value=admin["email"],
                    ),
                    status_code=401,
                )

        clear_platform_login_failures(fail_key)
        token = sign_platform_session(settings, admin)
        master.log_audit(admin["email"], "PLATFORM_LOGIN", ip_address=ip)
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(_TOTP_CHALLENGE_COOKIE)
        resp.set_cookie(
            PLATFORM_COOKIE,
            token,
            httponly=True,
            samesite="lax",
            secure=settings.secure_cookies,
            max_age=12 * 3600,
        )
        return resp

    @router.post("/logout")
    def logout_submit(request: Request, csrf: str = Form("", alias="_csrf")) -> RedirectResponse:
        admin = get_platform_session(request, _get_base_settings(request))
        if admin is not None:
            verify_platform_csrf(admin, csrf)
            revoke_token(request.cookies.get(PLATFORM_COOKIE), admin.exp)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(PLATFORM_COOKIE)
        return resp

    @router.get("/", response_class=HTMLResponse)
    def dashboard_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        tenants = master.query(
            """
            SELECT t.*, p.name AS plan_name, p.monthly_base_inr, p.per_employee_inr
            FROM tenants t JOIN plans p ON p.id = t.plan_id
            ORDER BY t.is_primary DESC, t.id DESC
            """
        )
        active_count = sum(1 for t in tenants if t["status"] == "active")
        trial_count = sum(1 for t in tenants if t["status"] == "trial")
        pending_leads = master.query_one("SELECT COUNT(*) AS n FROM trial_leads WHERE status = 'pending'")
        mrr = monthly_recurring_revenue(master)
        recent_audit = master.query("SELECT * FROM platform_audit_log ORDER BY id DESC LIMIT 10")
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "admin": admin,
                "active_nav": "dashboard",
                **_flash_ctx(request),
                "kpis": {
                    "active_orgs": active_count,
                    "trial_orgs": trial_count,
                    "mrr_inr": f"{mrr:,.0f}",
                    "pending_leads": int(pending_leads["n"] if pending_leads else 0),
                },
                "tenants": tenants[:8],
                "recent_audit": recent_audit,
            },
        )

    @router.get("/plans", response_class=HTMLResponse)
    def plans_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        plans = master.query("SELECT * FROM plans ORDER BY monthly_base_inr ASC, id ASC")
        for p in plans:
            p["modules"] = json.loads(p["modules_json"] or "[]")
        return templates.TemplateResponse(
            request,
            "plans.html",
            {
                "admin": admin,
                "active_nav": "plans",
                **_flash_ctx(request),
                "plans": plans,
                "all_modules": ALL_MODULE_KEYS,
            },
        )

    @router.post("/plans")
    def save_plan(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        slug: str = Form(...),
        name: str = Form(...),
        tagline: str = Form(""),
        monthly_base_inr: float = Form(0.0),
        yearly_base_inr: float = Form(0.0),
        per_employee_inr: float = Form(0.0),
        max_employees: int = Form(50),
        max_kiosks: int = Form(1),
        max_storage_mb: int = Form(1024),
        whatsapp_tier: str = Form("none"),
        is_popular: str = Form("0"),
        modules: list[str] = Form(default=[]),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        try:
            clean_slug = validate_slug(slug)
        except ValueError as exc:
            return _redir("/plans", err=str(exc))
        if not name.strip() or min(monthly_base_inr, yearly_base_inr, per_employee_inr) < 0:
            return _redir("/plans", err="Plan name is required and prices must be non-negative.")
        if whatsapp_tier not in ("none", "waha_plus", "meta_cloud_50_plus"):
            return _redir("/plans", err="Invalid WhatsApp tier.")

        clean_modules = sorted(set(["core"] + [m for m in modules if m in dict(ALL_MODULE_KEYS)]))
        existing = master.query_one("SELECT id FROM plans WHERE slug = ?", (clean_slug,))
        pop_val = 1 if is_popular in ("1", "true", "on") else 0
        if existing:
            master.execute(
                """
                UPDATE plans SET name=?, tagline=?, monthly_base_inr=?, yearly_base_inr=?,
                    per_employee_inr=?, max_employees=?, max_kiosks=?, max_storage_mb=?,
                    modules_json=?, whatsapp_tier=?, is_popular=?
                WHERE id = ?
                """,
                (
                    name.strip(),
                    tagline.strip(),
                    monthly_base_inr,
                    yearly_base_inr,
                    per_employee_inr,
                    max(1, max_employees),
                    max(1, max_kiosks),
                    max(64, max_storage_mb),
                    json.dumps(clean_modules),
                    whatsapp_tier,
                    pop_val,
                    existing["id"],
                ),
            )
        else:
            master.execute(
                """
                INSERT INTO plans (
                    slug, name, tagline, monthly_base_inr, yearly_base_inr,
                    per_employee_inr, max_employees, max_kiosks, max_storage_mb,
                    modules_json, whatsapp_tier, is_popular, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    clean_slug,
                    name.strip(),
                    tagline.strip(),
                    monthly_base_inr,
                    yearly_base_inr,
                    per_employee_inr,
                    max(1, max_employees),
                    max(1, max_kiosks),
                    max(64, max_storage_mb),
                    json.dumps(clean_modules),
                    whatsapp_tier,
                    pop_val,
                ),
            )
        master.log_audit(admin.email, "UPSERT_PLAN", details={"slug": clean_slug, "modules": clean_modules})
        return _redir("/plans", ok=f"Plan '{name.strip()}' saved and synced.")

    @router.post("/plans/{plan_id}/toggle")
    def toggle_plan_active(request: Request, plan_id: int, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        plan = master.query_one("SELECT id, name, is_active FROM plans WHERE id = ?", (plan_id,))
        if plan is None:
            return _redir("/plans", err="Plan not found.")
        new_val = 0 if plan["is_active"] else 1
        master.execute("UPDATE plans SET is_active = ? WHERE id = ?", (new_val, plan_id))
        master.log_audit(admin.email, "TOGGLE_PLAN", details={"plan_id": plan_id, "is_active": new_val})
        return _redir("/plans", ok=f"Plan '{plan['name']}' {'activated' if new_val else 'deactivated'}.")

    @router.get("/tenants", response_class=HTMLResponse)
    def tenants_page(request: Request, q: str = "", status_filter: str = "", new: str = ""):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        sql = """
            SELECT t.*, p.name AS plan_name, p.max_employees
            FROM tenants t JOIN plans p ON p.id = t.plan_id
            WHERE 1=1
        """
        params: list[Any] = []
        if q.strip():
            sql += " AND (lower(t.org_name) LIKE ? OR lower(t.slug) LIKE ?)"
            like = f"%{q.strip().lower()}%"
            params.extend([like, like])
        if status_filter.strip():
            sql += " AND t.status = ?"
            params.append(status_filter.strip())
        sql += " ORDER BY t.is_primary DESC, t.id DESC"
        tenants = master.query(sql, tuple(params))
        plans = master.query("SELECT id, slug, name FROM plans WHERE is_active = 1 ORDER BY id ASC")
        return templates.TemplateResponse(
            request,
            "tenants.html",
            {
                "admin": admin,
                "active_nav": "tenants",
                **_flash_ctx(request),
                "tenants": tenants,
                "plans": plans,
                "q": q,
                "status_filter": status_filter,
                "open_new": new in ("1", "true"),
            },
        )

    def _stash_onboard_creds(admin_id: int, slug: str, creds: list[dict[str, str]]) -> str | None:
        """One download of the generated portal passwords, valid 5 minutes, any worker."""
        from ..shared_state import store

        if not creds:
            return None
        tok = secrets.token_urlsafe(24)
        store().put(f"plat_onboard:{tok}", [admin_id, slug, creds], 300)
        return tok

    @router.get("/tenants/onboarding-template.xlsx")
    def download_onboarding_template(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        xlsx_bytes = build_onboarding_template_xlsx()
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": 'attachment; filename="fakhri_hrms_org_setup_template.xlsx"',
                "Cache-Control": "no-store",
            },
        )

    @router.post("/tenants/onboarding-preview")
    def preview_onboarding_excel(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        plan_id: int = Form(0),
        skip_sample_rows: str = Form("1"),
        onboarding_excel: UploadFile = File(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)

        if not onboarding_excel.filename or not onboarding_excel.filename.lower().endswith(".xlsx"):
            return JSONResponse({"ok": False, "error": "Please upload a valid .xlsx Excel file."}, status_code=400)
        xlsx_bytes = onboarding_excel.file.read(MAX_XLSX_BYTES + 1)
        if len(xlsx_bytes) > MAX_XLSX_BYTES:
            return JSONResponse({"ok": False, "error": "Excel file exceeds 5 MB limit."}, status_code=400)

        try:
            analysis = analyze_onboarding_xlsx(xlsx_bytes, skip_samples=(skip_sample_rows == "1"))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

        plan = master.query_one("SELECT name, max_employees FROM plans WHERE id = ?", (plan_id,)) if plan_id else None
        max_emp = int(plan["max_employees"] or 0) if plan else 0
        incoming_active = sum(1 for e in analysis.payload.employees if e.get("status", "active") == "active")
        within_quota = (max_emp == 0) or (incoming_active <= max_emp)
        if not within_quota and plan:
            analysis.error_rows.append(
                {
                    "row_num": 0,
                    "emp_code": "-",
                    "field": "plan_quota",
                    "message": f"{incoming_active} active employees exceed {plan['name']} plan limit ({max_emp}).",
                }
            )

        return JSONResponse(
            {
                "ok": True,
                "filename": onboarding_excel.filename,
                "settings": analysis.payload.settings,
                "shifts": analysis.payload.shifts,
                "holidays": [{"day": d, "name": n} for d, n in analysis.payload.holidays],
                "valid_rows": analysis.valid_rows,
                "error_rows": analysis.error_rows,
                "warnings": analysis.warnings,
                "skipped_samples": analysis.payload.skipped_samples,
                "admin_rows": [
                    {"emp_code": e.get("code"), "name": e.get("name"), "role": e.get("portal_role")}
                    for e in analysis.payload.employees
                    if e.get("create_portal_login") and (e.get("portal_role") or "") in ("hr", "admin")
                ],
                "quota": {
                    "plan_name": plan["name"] if plan else "Selected Plan",
                    "max_employees": max_emp,
                    "incoming_active": incoming_active,
                    "within_quota": within_quota,
                },
            }
        )

    @router.post("/tenants")
    def create_tenant_submit(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        slug: str = Form(...),
        org_name: str = Form(...),
        plan_id: int = Form(...),
        tenant_status: str = Form("trial"),
        admin_name: str = Form(...),
        admin_email: str = Form(...),
        admin_password: str = Form(""),
        org_tagline: str = Form(""),
        currency_symbol: str = Form(""),
        week_off_days: str = Form(""),
        shift_start: str = Form(""),
        shift_end: str = Form(""),
        late_grace_minutes: str = Form(""),
        industry_preset: str = Form("generic"),
        skip_sample_rows: str = Form(""),
        confirm_admin_rows: str = Form(""),
        org_logo: UploadFile | None = File(None),
        onboarding_excel: UploadFile | None = File(None),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        if tenant_status not in ("trial", "active"):
            return _redir("/tenants?new=1", err="Invalid initial status.")

        logo_bytes: bytes | None = None
        if org_logo is not None and org_logo.filename:
            logo_bytes = org_logo.file.read(MAX_LOGO_BYTES + 1)
            if len(logo_bytes) > MAX_LOGO_BYTES:
                return _redir("/tenants?new=1", err="Organization logo must be 2 MB or smaller.")

        if onboarding_excel is None or not onboarding_excel.filename:
            return _redir("/tenants?new=1", err="Please upload the filled onboarding Excel (.xlsx) file.")
        if not onboarding_excel.filename.lower().endswith(".xlsx"):
            return _redir("/tenants?new=1", err="Onboarding file must be an .xlsx Excel file.")
        xlsx_bytes = onboarding_excel.file.read(MAX_XLSX_BYTES + 1)
        if len(xlsx_bytes) > MAX_XLSX_BYTES:
            return _redir("/tenants?new=1", err="Excel file exceeds 5 MB limit.")
        try:
            onboarding_payload = parse_and_validate_onboarding_xlsx(
                xlsx_bytes,
                skip_samples=(skip_sample_rows == "1"),
            )
        except ValueError as exc:
            return _redir("/tenants?new=1", err=f"Excel error: {exc}")

        settings_overrides = {
            "org_tagline": org_tagline.strip(),
            "currency_symbol": currency_symbol.strip(),
            "week_off_days": week_off_days.strip().replace("+", ","),
            "shift_start": shift_start.strip(),
            "shift_end": shift_end.strip(),
            "late_grace_minutes": late_grace_minutes.strip(),
        }

        try:
            res = provision_tenant(
                master,
                _get_base_settings(request),
                slug=slug,
                org_name=org_name,
                plan_id=plan_id,
                status=tenant_status,
                admin_name=admin_name,
                admin_email=admin_email,
                admin_password=admin_password.strip() or None,
                actor_email=admin.email,
                logo_bytes=logo_bytes,
                settings_overrides=settings_overrides,
                onboarding_payload=onboarding_payload,
                industry_preset=industry_preset,
                confirm_admin_rows=bool(confirm_admin_rows),
                send_welcome=True,
            )
        except ValueError as exc:
            return _redir("/tenants?new=1", err=str(exc))

        clean_slug = res["tenant"]["slug"]
        ob = res.get("onboarding") or {}
        parts = [f"Organization '{org_name.strip()}' provisioned."]
        if ob.get("employees_created"):
            parts.append(f"{ob['employees_created']} employees onboarded")
        if ob.get("settings_applied"):
            parts.append(f"{ob['settings_applied']} settings applied")
        if ob.get("logo_saved"):
            parts.append("logo saved")
        ok_msg = " ".join(parts)

        resp = _redir(f"/tenants/{clean_slug}", ok=ok_msg)
        sec_cookie = _get_base_settings(request).secure_cookies
        if not admin_password.strip():
            _stash_temp_secret(resp, f"{res['admin_username']} / {res['temp_password']}", secure=sec_cookie)
        creds_tok = _stash_onboard_creds(admin.id, clean_slug, ob.get("portal_credentials") or [])
        if creds_tok:
            resp.set_cookie(
                "hrms_plat_onboard_tok",
                creds_tok,
                httponly=True,
                samesite="lax",
                secure=sec_cookie,
                max_age=300,
            )
        return resp

    @router.post("/tenants/{slug}/onboard-excel")
    def onboard_existing_tenant_excel(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        skip_sample_rows: str = Form(""),
        confirm_admin_rows: str = Form(""),
        org_logo: UploadFile | None = File(None),
        onboarding_excel: UploadFile | None = File(None),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)

        logo_bytes: bytes | None = None
        if org_logo is not None and org_logo.filename:
            logo_bytes = org_logo.file.read(MAX_LOGO_BYTES + 1)
            if len(logo_bytes) > MAX_LOGO_BYTES:
                return _redir(f"/tenants/{slug}", err="Organization logo must be 2 MB or smaller.")

        if onboarding_excel is None or not onboarding_excel.filename:
            if logo_bytes is None:
                return _redir(f"/tenants/{slug}", err="Please select an .xlsx file or organization logo to upload.")
            from .onboarding_excel import OnboardingPayload
            payload = OnboardingPayload()
        else:
            if not onboarding_excel.filename.lower().endswith(".xlsx"):
                return _redir(f"/tenants/{slug}", err="Onboarding file must be an .xlsx Excel file.")
            xlsx_bytes = onboarding_excel.file.read(MAX_XLSX_BYTES + 1)
            if len(xlsx_bytes) > MAX_XLSX_BYTES:
                return _redir(f"/tenants/{slug}", err="Excel file exceeds 5 MB limit.")
            try:
                payload = parse_and_validate_onboarding_xlsx(
                    xlsx_bytes,
                    skip_samples=(skip_sample_rows == "1"),
                )
            except ValueError as exc:
                return _redir(f"/tenants/{slug}", err=f"Excel error: {exc}")

        try:
            ob = onboard_excel_into_tenant(
                master,
                _get_base_settings(request),
                slug=slug,
                onboarding_payload=payload,
                logo_bytes=logo_bytes,
                actor_email=admin.email,
                confirm_admin_rows=bool(confirm_admin_rows),
            )
        except ValueError as exc:
            return _redir(f"/tenants/{slug}", err=str(exc))

        msg = (
            f"Onboarding complete: {ob['employees_created']} employees added, "
            f"{ob['settings_applied']} settings updated, {ob['holidays_added']} holidays added."
        )
        resp = _redir(f"/tenants/{slug}", ok=msg)
        creds_tok = _stash_onboard_creds(admin.id, slug, ob.get("portal_credentials") or [])
        if creds_tok:
            resp.set_cookie(
                "hrms_plat_onboard_tok",
                creds_tok,
                httponly=True,
                samesite="lax",
                secure=_get_base_settings(request).secure_cookies,
                max_age=300,
            )
        return resp

    @router.get("/tenants/{slug}/onboard-credentials.csv")
    def download_onboard_credentials(request: Request, slug: str, tok: str = ""):
        admin = _require_admin(request)
        from ..shared_state import store

        entry = store().get(f"plat_onboard:{tok}") if tok else None
        if not entry or entry[0] != admin.id or entry[1] != slug:
            raise HTTPException(status_code=404, detail="Credentials download link expired or invalid.")
        store().pop(f"plat_onboard:{tok}")
        creds = entry[2]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["emp_code", "name", "username", "role", "temp_password"])
        for c in creds:
            writer.writerow([
                csv_neutralize(c["emp_code"]),
                csv_neutralize(c["name"]),
                csv_neutralize(c["username"]),
                csv_neutralize(c["role"]),
                csv_neutralize(c["temp_password"]),
            ])
        return Response(
            content=buf.getvalue().encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{slug}_employee_portal_credentials.csv"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/tenants/{slug}", response_class=HTMLResponse)
    def tenant_detail_page(request: Request, slug: str):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err=f"Organization '{slug}' not found.")
        metrics = _tenant_metrics(tenant)
        plans = master.query("SELECT id, slug, name FROM plans WHERE is_active = 1 OR id = ? ORDER BY id ASC", (tenant["plan_id"],))
        subs = master.query(
            """
            SELECT s.*, p.name AS plan_name
            FROM tenant_subscriptions s JOIN plans p ON p.id = s.plan_id
            WHERE s.tenant_id = ? ORDER BY s.id DESC
            """,
            (tenant["id"],),
        )
        overrides = json.loads(tenant["module_overrides_json"] or '{"enable":[],"disable":[]}')
        plan_modules = json.loads(tenant["plan_modules_json"] or "[]")
        flash = _flash_ctx(request)
        settings = _get_base_settings(request)
        onboard_creds_tok = request.cookies.get("hrms_plat_onboard_tok", "")
        if onboard_creds_tok:
            from ..shared_state import store

            if store().get(f"plat_onboard:{onboard_creds_tok}") is None:
                onboard_creds_tok = ""
        resp = templates.TemplateResponse(
            request,
            "tenant_detail.html",
            {
                "admin": admin,
                "active_nav": "tenants",
                **flash,
                "tenant": tenant,
                "metrics": metrics,
                "plans": plans,
                "subs": subs,
                "overrides": overrides,
                "plan_modules": plan_modules,
                "all_modules": ALL_MODULE_KEYS,
                "razorpay_configured": bool(settings.razorpay_key_id and settings.razorpay_key_secret),
                "onboard_creds_token": onboard_creds_tok,
            },
        )
        if flash["temp_secret"]:
            resp.delete_cookie(TEMP_SECRET_COOKIE)
        if request.cookies.get("hrms_plat_onboard_tok"):
            resp.delete_cookie("hrms_plat_onboard_tok")
        return resp

    @router.post("/tenants/{slug}/status")
    def toggle_tenant_status(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        new_status: str = Form(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if tenant["is_primary"] and new_status in ("suspended", "expired", "deleted"):
            raise HTTPException(status_code=403, detail="Primary tenant cannot be suspended or deleted.")
        if new_status not in ("active", "trial", "suspended", "expired"):
            return _redir(f"/tenants/{slug}", err="Invalid status.")
        master.execute("UPDATE tenants SET status = ? WHERE id = ?", (new_status, tenant["id"]))
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        master.log_audit(admin.email, "SET_TENANT_STATUS", target_tenant_slug=slug, details={"status": new_status})
        return _redir(f"/tenants/{slug}", ok=f"Status updated to '{new_status}'.")

    @router.post("/tenants/{slug}/plan")
    def change_tenant_plan(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        plan_id: int = Form(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        plan = master.query_one("SELECT id, name FROM plans WHERE id = ?", (plan_id,))
        if plan is None:
            return _redir(f"/tenants/{slug}", err="Selected plan not found.", anchor="tab-modules")
        master.execute("UPDATE tenants SET plan_id = ? WHERE id = ?", (plan_id, tenant["id"]))
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        master.log_audit(admin.email, "CHANGE_TENANT_PLAN", target_tenant_slug=slug, details={"plan_id": plan_id, "plan_name": plan["name"]})
        return _redir(f"/tenants/{slug}", ok=f"Plan switched to '{plan['name']}'.", anchor="tab-modules")

    @router.post("/tenants/{slug}/archive")
    def archive_tenant(request: Request, slug: str, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if tenant["is_primary"]:
            raise HTTPException(status_code=403, detail="Primary tenant cannot be archived.")
        master.execute(
            "UPDATE tenants SET status = 'suspended', archived_at = COALESCE(archived_at, datetime('now')) WHERE id = ?",
            (tenant["id"],),
        )
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        from .login_directory import forget_tenant

        forget_tenant(master, slug)  # the mobile app stops offering an archived organisation
        master.log_audit(admin.email, "ARCHIVE_TENANT", target_tenant_slug=slug)
        return _redir(f"/tenants/{slug}", ok="Organization archived and suspended. Database & uploads preserved.")

    @router.post("/tenants/{slug}/purge")
    def purge_tenant_data(request: Request, slug: str, csrf: str = Form(..., alias="_csrf"), confirm_slug: str = Form("")):
        """DPDP deletion: remove the database, uploads, sign-in index and backups of one organisation.

        Allowed for an archived organisation, or 30 days after the customer asked for closure.
        Invoices (tenant_subscriptions) stay in master.db: GST law requires keeping them.
        """
        import shutil
        from datetime import datetime, timedelta, timezone

        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if tenant["is_primary"]:
            raise HTTPException(status_code=403, detail="Primary tenant cannot be deleted.")
        if confirm_slug.strip().lower() != slug:
            return _redir(f"/tenants/{slug}", err=f"Type '{slug}' to confirm permanent deletion.")
        requested = tenant.get("deletion_requested_at")
        cooled = False
        if requested:
            try:
                req_dt = datetime.fromisoformat(str(requested).replace(" ", "T")).replace(tzinfo=timezone.utc)
                cooled = datetime.now(timezone.utc) - req_dt >= timedelta(days=30)
            except ValueError:
                cooled = False
        if not tenant.get("archived_at") and not cooled:
            return _redir(f"/tenants/{slug}", err="Archive the organisation first, or wait 30 days after the closure request.")
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        settings = _get_base_settings(request)
        tenant_dir = Path(tenant["db_path"]).parent
        tenants_root = (Path(settings.data_dir) / "tenants").resolve()
        removed = []
        if tenant_dir.resolve().parent == tenants_root and tenant_dir.is_dir():
            shutil.rmtree(tenant_dir, ignore_errors=True)
            removed.append("database+uploads")
        runs = Path(settings.data_dir) / "backups" / "runs"
        if runs.is_dir():
            for f in runs.glob(f"*/tenants/{slug}.fkhr"):
                f.unlink(missing_ok=True)
            removed.append("tenant backups")
        from .login_directory import forget_tenant

        forget_tenant(master, slug)
        master.execute(
            "UPDATE tenants SET status = 'suspended', archived_at = COALESCE(archived_at, datetime('now')) WHERE id = ?",
            (tenant["id"],),
        )
        face_result = _delete_face_collection(request, master, settings, tenant)
        master.log_audit(admin.email, "PURGE_TENANT_DATA", target_tenant_slug=slug,
                         details={"removed": removed, "face_collection": tenant["face_collection"],
                                  "face_data": face_result})
        if face_result in ("deleted", "none stored"):
            return _redir(f"/tenants/{slug}", ok="All data deleted, face data included. Invoices are retained.")
        return _redir(f"/tenants/{slug}", err=f"The database and files are deleted, but the face data is not ({face_result}). "
                                              "Run the deletion again when the face service is available.")

    @router.post("/tenants/{slug}/settings")
    def update_tenant_metadata(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        org_name: str = Form(...),
        custom_domain: str = Form(""),
        whatsapp_mode: str = Form("inherit"),
        trial_ends_at: str = Form(""),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if whatsapp_mode not in ("inherit", "waha_plus", "meta_cloud"):
            return _redir(f"/tenants/{slug}", err="Invalid WhatsApp mode.", anchor="tab-settings")
        domain_val = custom_domain.strip().lower() or None
        if domain_val and not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", domain_val):
            return _redir(f"/tenants/{slug}", err="Invalid custom domain format.", anchor="tab-settings")
        trial_val = trial_ends_at.strip() or None
        if trial_val:
            try:
                datetime.fromisoformat(trial_val.replace("Z", "+00:00"))
            except ValueError:
                return _redir(f"/tenants/{slug}", err="Invalid Trial Ends At date format (expected ISO date e.g. 2026-12-31).", anchor="tab-settings")
        try:
            master.execute(
                """
                UPDATE tenants
                SET org_name = ?, custom_domain = ?, whatsapp_mode = ?, trial_ends_at = ?
                WHERE id = ?
                """,
                (
                    org_name.strip() or tenant["org_name"],
                    domain_val,
                    whatsapp_mode,
                    trial_val,
                    tenant["id"],
                ),
            )
        except sqlite3.IntegrityError:
            return _redir(f"/tenants/{slug}", err="Custom domain is already assigned to another tenant.", anchor="tab-settings")
        master.log_audit(admin.email, "UPDATE_TENANT_SETTINGS", target_tenant_slug=slug)
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        return _redir(f"/tenants/{slug}", ok="Organization settings updated.", anchor="tab-settings")

    @router.post("/tenants/{slug}/modules")
    def update_tenant_modules(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        enable_modules: list[str] = Form(default=[]),
        disable_modules: list[str] = Form(default=[]),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        clean_disable = sorted(set(m for m in disable_modules if m != "core"))
        clean_enable = sorted(set(m for m in enable_modules if m not in clean_disable))
        payload = {"enable": clean_enable, "disable": clean_disable}
        master.execute(
            "UPDATE tenants SET module_overrides_json = ? WHERE id = ?",
            (json.dumps(payload), tenant["id"]),
        )
        master.log_audit(admin.email, "UPDATE_TENANT_MODULES", target_tenant_slug=slug, details=payload)
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        return _redir(f"/tenants/{slug}", ok="Module overrides updated.", anchor="tab-modules")

    @router.post("/tenants/{slug}/billing")
    def record_tenant_payment(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        plan_id: int = Form(...),
        billing_cycle: str = Form("monthly"),
        amount_paid_inr: float = Form(0.0),
        payment_method: str = Form("manual"),
        gateway_payment_id: str = Form(""),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if master.query_one("SELECT id FROM plans WHERE id = ?", (plan_id,)) is None:
            return _redir(f"/tenants/{slug}", err="Invalid plan selected.", anchor="tab-billing")
        if billing_cycle not in ("monthly", "yearly") or amount_paid_inr < 0:
            return _redir(f"/tenants/{slug}", err="Invalid billing cycle or amount.", anchor="tab-billing")
        record_subscription(
            master,
            tenant_id=tenant["id"],
            plan_id=plan_id,
            billing_cycle=billing_cycle,
            amount_paid_inr=amount_paid_inr,
            payment_method=payment_method,
            gateway_payment_id=gateway_payment_id.strip() or None,
            admin_email=admin.email,
        )
        return _redir(f"/tenants/{slug}", ok="Payment recorded and invoice issued.", anchor="tab-billing")

    @router.get("/tenants/{slug}/backup")
    def download_tenant_backup(request: Request, slug: str):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        src = Path(tenant["db_path"])
        if not src.exists():
            return _redir(f"/tenants/{slug}", err="Tenant database file not found.")
        tmp = tempfile.NamedTemporaryFile(prefix=f"{slug}_", suffix=".db", delete=False)
        tmp.close()
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(tmp.name)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        master.log_audit(admin.email, "DOWNLOAD_TENANT_BACKUP", target_tenant_slug=slug)
        return FileResponse(
            tmp.name,
            filename=f"{slug}-hrms-backup.db",
            media_type="application/octet-stream",
            background=BackgroundTask(lambda p=tmp.name: Path(p).unlink(missing_ok=True)),
        )

    @router.post("/tenants/{slug}/impersonate")
    def impersonate_tenant_admin(request: Request, slug: str, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        settings = _get_base_settings(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        if not tenant["is_primary"] and tenant["status"] in ("suspended", "expired"):
            return _redir(f"/tenants/{slug}", err="Cannot support-login into a suspended or expired tenant.")
        token = create_support_token(settings, slug, admin.email)
        master.log_audit(admin.email, "SUPPORT_LOGIN", target_tenant_slug=slug)
        host_header = request.headers.get("host", "")
        is_local = "localhost" in host_header or "127.0.0.1" in host_header
        base_dom = "localhost" if (is_local and "localhost" in host_header and "localhost" not in settings.base_domain) else settings.base_domain
        target_host = tenant["custom_domain"] or f"{slug}.{base_dom}"
        port_suffix = f":{request.url.port}" if is_local and request.url.port and request.url.port not in (80, 443) else ""
        scheme = "http" if is_local and not settings.secure_cookies else "https"
        return RedirectResponse(f"{scheme}://{target_host}{port_suffix}/auth/support-login?token={token}", status_code=303)

    @router.get("/leads", response_class=HTMLResponse)
    def leads_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        leads = master.query("SELECT * FROM trial_leads ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, id DESC")
        demo_requests = master.query("SELECT * FROM demo_requests ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, id DESC")
        return templates.TemplateResponse(
            request,
            "leads.html",
            {"admin": admin, "active_nav": "leads", **_flash_ctx(request), "leads": leads, "demo_requests": demo_requests},
        )

    @router.post("/leads/demo/{demo_id}/contacted")
    def mark_demo_contacted(request: Request, demo_id: int, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        master.execute("UPDATE demo_requests SET status = 'contacted' WHERE id = ?", (demo_id,))
        master.log_audit(admin.email, "MARK_DEMO_CONTACTED", details={"demo_id": demo_id})
        return _redir("/leads", ok="Demo request marked as contacted.")

    @router.post("/leads/{lead_id}/approve")
    def approve_lead_submit(
        request: Request,
        lead_id: int,
        csrf: str = Form(..., alias="_csrf"),
        requested_slug: str = Form(""),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        try:
            result = approve_trial_lead(
                master,
                _get_base_settings(request),
                lead_id,
                actor_email=admin.email,
                slug_override=requested_slug.strip() or None,
            )
        except ValueError as exc:
            return _redir("/leads", err=str(exc))
        slug = result["tenant"]["slug"]
        resp = _redir(f"/tenants/{slug}", ok="Trial lead approved and tenant provisioned.")
        _stash_temp_secret(resp, f"{result['admin_username']} / {result['temp_password']}", secure=_get_base_settings(request).secure_cookies)
        return resp

    @router.post("/leads/{lead_id}/reject")
    def reject_lead_submit(request: Request, lead_id: int, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        lead = master.query_one("SELECT id, company_name, status FROM trial_leads WHERE id = ?", (lead_id,))
        if lead is None:
            return _redir("/leads", err="Lead not found.")
        master.execute("UPDATE trial_leads SET status = 'rejected', reviewed_by = ? WHERE id = ?", (admin.email, lead_id))
        master.log_audit(admin.email, "REJECT_TRIAL_LEAD", details={"lead_id": lead_id, "company": lead["company_name"]})
        return _redir("/leads", ok=f"Lead '{lead['company_name']}' rejected.")

    @router.get("/website", response_class=HTMLResponse)
    def website_cms_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        rows = {r["key"]: r["value"] for r in master.query("SELECT key, value FROM platform_settings")}
        keys = (
            "site_announcement_text", "site_announcement_href", "site_sales_email", "site_sales_phone",
            "site_whatsapp", "site_address", "site_trial_days", "site_faqs_json", "site_changelog_json",
            "website_revalidate_url", "website_revalidate_secret",
        )
        cfg = {k: rows.get(k, "") for k in keys}
        return templates.TemplateResponse(
            request,
            "website.html",
            {"admin": admin, "active_nav": "website", **_flash_ctx(request), "cfg": cfg},
        )

    @router.post("/website")
    def website_cms_save(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        site_announcement_text: str = Form(""),
        site_announcement_href: str = Form(""),
        site_sales_email: str = Form(""),
        site_sales_phone: str = Form(""),
        site_whatsapp: str = Form(""),
        site_address: str = Form(""),
        site_trial_days: str = Form("14"),
        site_faqs_json: str = Form("[]"),
        site_changelog_json: str = Form("[]"),
        website_revalidate_url: str = Form(""),
        website_revalidate_secret: str = Form(""),
    ):
        import hmac as _hmac

        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        for label, raw in (("FAQs JSON", site_faqs_json), ("Changelog JSON", site_changelog_json)):
            try:
                parsed = json.loads(raw or "[]")
                if not isinstance(parsed, list):
                    raise ValueError("must be a JSON array")
            except Exception as exc:
                return _redir("/website", err=f"Invalid {label}: {exc}")

        try:
            trial_days = max(1, min(90, int((site_trial_days or "14").strip())))
        except ValueError:
            return _redir("/website", err="Invalid Free Trial Days: must be a number between 1 and 90.")

        master = _get_master(request)
        updates = {
            "site_announcement_text": site_announcement_text.strip(),
            "site_announcement_href": site_announcement_href.strip(),
            "site_sales_email": site_sales_email.strip(),
            "site_sales_phone": site_sales_phone.strip(),
            "site_whatsapp": site_whatsapp.strip(),
            "site_address": site_address.strip(),
            "site_trial_days": str(trial_days),
            "site_faqs_json": site_faqs_json.strip() or "[]",
            "site_changelog_json": site_changelog_json.strip() or "[]",
            "website_revalidate_url": website_revalidate_url.strip(),
            "website_revalidate_secret": website_revalidate_secret.strip(),
        }
        for k, v in updates.items():
            master.execute(
                "INSERT INTO platform_settings (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
                (k, v),
            )
        master.log_audit(admin.email, "UPDATE_WEBSITE_CMS")

        reval_note = ""
        if updates["website_revalidate_url"]:
            body = json.dumps({"tags": ["site", "plans"]}).encode()
            headers = {"Content-Type": "application/json"}
            if updates["website_revalidate_secret"]:
                sig = _hmac.new(updates["website_revalidate_secret"].encode(), body, "sha256").hexdigest()
                headers["x-revalidate-signature"] = sig
            try:
                import httpx as _httpx

                _httpx.post(updates["website_revalidate_url"], content=body, headers=headers, timeout=5)
                reval_note = " Website cache refreshed."
            except Exception:
                reval_note = " (Website revalidate ping could not be reached.)"
        return _redir("/website", ok="Website CMS saved." + reval_note)

    @router.get("/otps", response_class=HTMLResponse)
    def platform_otps_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        from datetime import datetime, timezone

        master = _get_master(request)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        master.execute("DELETE FROM platform_live_otps WHERE expires_at <= ?", (now_iso,))
        rows = master.query(
            "SELECT * FROM platform_live_otps WHERE expires_at > ? ORDER BY id DESC LIMIT 200",
            (now_iso,),
        )
        otps = []
        for r in rows:
            otps.append(
                {
                    "id": r["id"],
                    "tenant_slug": r["tenant_slug"],
                    "org_name": r["org_name"],
                    "username": r["username"],
                    "role": r["role"],
                    "target_email": r["target_email"],
                    "created_at": r["created_at"],
                    "expires_at": r["expires_at"],
                }
            )
        flag_row = master.query_one("SELECT value FROM platform_settings WHERE key = 'require_global_login_otp'")
        global_otp_enabled = bool(flag_row and str(flag_row["value"]).strip() == "1")
        return templates.TemplateResponse(
            request,
            "otps.html",
            {
                "admin": admin,
                "active_nav": "otps",
                **_flash_ctx(request),
                "otps": otps,
                "global_otp_enabled": global_otp_enabled,
            },
        )

    @router.post("/otps/toggle-global")
    def platform_otps_toggle_global(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        enabled: str = Form("0"),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        val = "1" if enabled.strip() == "1" else "0"
        master.execute(
            "INSERT INTO platform_settings (key, value, updated_at) VALUES ('require_global_login_otp', ?, datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
            (val,),
        )
        master.log_audit(admin.email, "TOGGLE_GLOBAL_LOGIN_OTP", details={"enabled": val})
        return _redir("/otps", ok=("2FA OTP enforced on all subdomain logins." if val == "1" else "Subdomain 2FA OTP set to centralized + per-user mode."))

    @router.get("/billing", response_class=HTMLResponse)
    def billing_ledger_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        subs = master.query(
            """
            SELECT s.*, t.org_name, t.slug, p.name AS plan_name
            FROM tenant_subscriptions s
            JOIN tenants t ON t.id = s.tenant_id
            JOIN plans p ON p.id = s.plan_id
            ORDER BY s.id DESC LIMIT 100
            """
        )
        return templates.TemplateResponse(
            request,
            "billing.html",
            {"admin": admin, "active_nav": "billing", **_flash_ctx(request), "subs": subs},
        )

    @router.post("/billing/run-checks")
    def run_billing_checks_submit(request: Request, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        res = run_daily_billing_checks(master, getattr(request.app.state, "tenant_pool", None))
        master.log_audit(admin.email, "RUN_BILLING_CHECKS", details=res)
        return _redir(
            "/billing",
            ok=(f"Billing check complete: {len(res.get('past_due', []))} moved to read-only, "
                f"{len(res['expired'])} expired, {len(res['reminders'])} renewal reminders queued."),
        )

    @router.post("/tenants/{slug}/razorpay-order")
    def create_tenant_razorpay_order(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        plan_id: int = Form(...),
        billing_cycle: str = Form("monthly"),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        settings = _get_base_settings(request)
        tenant = master.get_tenant_by_slug(slug)
        plan = master.query_one("SELECT * FROM plans WHERE id = ?", (plan_id,))
        if tenant is None or plan is None:
            raise HTTPException(status_code=404, detail="Tenant or plan not found.")
        try:
            order = create_checkout_order(
                master, settings, tenant=tenant, plan=plan, billing_cycle=billing_cycle,
                active_employees=int(_tenant_metrics(tenant)["active_employees"]), created_by=admin.email,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Razorpay order failed for tenant=%s", slug)
            raise HTTPException(status_code=502, detail="Could not create the Razorpay order. Please try again.") from exc
        return JSONResponse({"ok": True, "key_id": settings.razorpay_key_id, "order": order})

    @router.post("/tenants/{slug}/razorpay-verify")
    def verify_tenant_razorpay_payment(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        razorpay_order_id: str = Form(...),
        razorpay_payment_id: str = Form(...),
        razorpay_signature: str = Form(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        settings = _get_base_settings(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found.")
        if not verify_razorpay_payment_signature(
            razorpay_order_id, razorpay_payment_id, razorpay_signature, settings.razorpay_key_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid Razorpay payment signature.")
        order = master.query_one("SELECT tenant_id FROM razorpay_orders WHERE order_id = ?", (razorpay_order_id.strip(),))
        if order is None or int(order["tenant_id"]) != int(tenant["id"]):
            raise HTTPException(status_code=400, detail="This payment does not belong to an order for this organisation.")
        try:
            sub = settle_razorpay_payment(
                master, settings, order_id=razorpay_order_id.strip(), payment_id=razorpay_payment_id.strip(),
                actor=admin.email,
            )
        except PaymentRejected as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Razorpay verification failed for tenant=%s", slug)
            raise HTTPException(
                status_code=502,
                detail="Payment received but could not be confirmed with Razorpay yet. It will be applied automatically.",
            ) from exc
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool:
            pool.invalidate(slug)
        return JSONResponse({"ok": True, "invoice_number": sub.get("invoice_number")})

    @router.get("/tenants/{slug}/invoices/{sub_id}", response_class=HTMLResponse)
    def view_tenant_invoice(request: Request, slug: str, sub_id: int):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        tenant = master.get_tenant_by_slug(slug)
        if tenant is None:
            return _redir("/tenants", err="Tenant not found.")
        sub = master.query_one(
            """
            SELECT s.*, p.name AS plan_name
            FROM tenant_subscriptions s JOIN plans p ON p.id = s.plan_id
            WHERE s.id = ? AND s.tenant_id = ?
            """,
            (sub_id, tenant["id"]),
        )
        if sub is None:
            return _redir(f"/tenants/{slug}", err="Invoice not found.", anchor="tab-billing")
        return HTMLResponse(render_invoice_html(master, tenant, sub, back_url=f"/tenants/{slug}#tab-billing"))

    @router.post("/webhooks/razorpay")
    async def razorpay_webhook(request: Request):
        # The body is read here; the database work runs in a worker thread.
        return await run_in_threadpool(_handle_razorpay_webhook, request, await request.body())

    def _handle_razorpay_webhook(request: Request, raw: bytes):
        master = _get_master(request)
        settings = _get_base_settings(request)
        sig = request.headers.get("x-razorpay-signature", "")
        wh_secret = settings.razorpay_webhook_secret or settings.razorpay_key_secret
        if not verify_razorpay_signature(raw, sig, wh_secret):
            raise HTTPException(status_code=403, detail="Invalid Razorpay signature.")
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Malformed webhook body.")
        event = body.get("event", "")
        if event in ("payment.captured", "order.paid"):
            pay = ((body.get("payload") or {}).get("payment") or {}).get("entity") or {}
            order_id = str(pay.get("order_id") or "").strip()
            payment_id = str(pay.get("id") or "").strip()
            if not order_id or not payment_id:
                return JSONResponse({"ok": True, "ignored": "no order"})
            if master.query_one("SELECT 1 AS ok FROM razorpay_orders WHERE order_id = ?", (order_id,)) is None:
                # Not created by this platform (or another environment): acknowledge, record nothing.
                master.log_audit("razorpay-webhook", "RAZORPAY_WEBHOOK_UNKNOWN_ORDER",
                                 details={"order_id": order_id, "payment_id": payment_id})
                return JSONResponse({"ok": True, "ignored": "unknown order"})
            try:
                # The webhook body is signed by Razorpay, so its payment entity is trusted as is.
                settle_razorpay_payment(master, settings, order_id=order_id, payment_id=payment_id,
                                        payment=pay, actor="razorpay-webhook")
            except PaymentRejected as exc:
                # 200 so Razorpay does not retry forever; the mismatch is in the audit log.
                return JSONResponse({"ok": False, "error": str(exc)})
            order = master.query_one("SELECT tenant_id FROM razorpay_orders WHERE order_id = ?", (order_id,))
            t = master.query_one("SELECT slug FROM tenants WHERE id = ?", (order["tenant_id"],)) if order else None
            pool = getattr(request.app.state, "tenant_pool", None)
            if pool and t:
                pool.invalidate(t["slug"])
        return JSONResponse({"ok": True})

    @router.get("/audit", response_class=HTMLResponse)
    def audit_log_page(request: Request, q: str = ""):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        if q.strip():
            like = f"%{q.strip().lower()}%"
            logs = master.query(
                """
                SELECT * FROM platform_audit_log
                WHERE lower(admin_email) LIKE ? OR lower(action) LIKE ? OR lower(COALESCE(target_tenant_slug,'')) LIKE ?
                ORDER BY id DESC LIMIT 200
                """,
                (like, like, like),
            )
        else:
            logs = master.query("SELECT * FROM platform_audit_log ORDER BY id DESC LIMIT 200")
        return templates.TemplateResponse(
            request,
            "audit.html",
            {"admin": admin, "active_nav": "audit", **_flash_ctx(request), "logs": logs, "q": q},
        )

    def _sign_pending_totp(sec: str, key_hex: str) -> str:
        """Encrypt (not just sign) the not-yet-confirmed authenticator secret in its cookie."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = secrets.token_bytes(12)
        ct = AESGCM(bytes.fromhex(key_hex)).encrypt(nonce, sec.encode("utf-8"), b"pending-totp")
        return base64.urlsafe_b64encode(nonce + ct).decode("ascii")

    def _read_pending_totp(tok: str | None, key_hex: str) -> str | None:
        if not tok:
            return None
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            raw = base64.urlsafe_b64decode(tok.encode("ascii"))
            return AESGCM(bytes.fromhex(key_hex)).decrypt(raw[:12], raw[12:], b"pending-totp").decode("utf-8")
        except (ValueError, InvalidTag):
            return None

    @router.get("/account", response_class=HTMLResponse)
    def account_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        settings = _get_base_settings(request)
        row = master.query_one("SELECT totp_secret FROM platform_admins WHERE id = ?", (admin.id,))
        totp_enabled = bool(row and row["totp_secret"])
        pending_totp_secret = None if totp_enabled else _read_pending_totp(
            request.cookies.get("hrms_plat_pending_totp"), _cookie_key(settings)
        )
        flash = _flash_ctx(request)
        resp = templates.TemplateResponse(
            request,
            "account.html",
            {
                "admin": admin,
                "active_nav": "account",
                **flash,
                "totp_enabled": totp_enabled,
                "pending_totp_secret": pending_totp_secret,
            },
        )
        if flash["temp_secret"]:
            resp.delete_cookie(TEMP_SECRET_COOKIE)
        return resp

    @router.post("/account/totp/enable")
    def enable_admin_totp(request: Request, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        settings = _get_base_settings(request)
        sec = generate_totp_secret()
        resp = _redir("/account", ok="Scan or enter the TOTP secret below and verify a 6-digit code to activate 2FA.")
        resp.set_cookie(
            "hrms_plat_pending_totp",
            _sign_pending_totp(sec, _cookie_key(settings)),
            httponly=True,
            samesite="lax",
            secure=settings.secure_cookies,
            max_age=600,
        )
        return resp

    @router.post("/account/totp/confirm")
    def confirm_admin_totp(request: Request, csrf: str = Form(..., alias="_csrf"), totp_code: str = Form("")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        settings = _get_base_settings(request)
        pending_sec = _read_pending_totp(request.cookies.get("hrms_plat_pending_totp"), _cookie_key(settings))
        if not pending_sec:
            return _redir("/account", err="2FA setup session expired. Click Setup 2FA TOTP again.")
        if not verify_totp_code(pending_sec, totp_code):
            return _redir("/account", err="Invalid 6-digit TOTP code. Please try again.")
        master = _get_master(request)
        master.execute("UPDATE platform_admins SET totp_secret = ? WHERE id = ?", (pending_sec, admin.id))
        master.log_audit(admin.email, "ENABLE_PLATFORM_TOTP")
        resp = _redir("/account", ok="2FA TOTP confirmed and enabled.")
        resp.delete_cookie("hrms_plat_pending_totp")
        return resp

    @router.post("/account/totp/cancel")
    def cancel_admin_totp(request: Request, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        resp = _redir("/account", ok="2FA TOTP setup cancelled.")
        resp.delete_cookie("hrms_plat_pending_totp")
        return resp

    @router.post("/account/totp/disable")
    def disable_admin_totp(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        current_password: str = Form(""),
        totp_code: str = Form(""),
    ):
        """Needs the password and a current code: an open browser alone must not remove 2FA."""
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        fail_key = f"totp-off:{admin.id}"
        if is_platform_login_locked(fail_key):
            return _redir("/account", err="Too many wrong attempts. Please wait 10 minutes.")
        row = master.query_one("SELECT * FROM platform_admins WHERE id = ?", (admin.id,))
        if (row is None or not row["totp_secret"]
                or not verify_password(current_password, row["password_hash"], row["password_salt"])
                or not verify_totp_code(row["totp_secret"], totp_code)):
            record_platform_login_failure(fail_key)
            return _redir("/account", err="Enter your current password and a current 6-digit code to turn off 2FA.")
        master.execute("UPDATE platform_admins SET totp_secret = NULL WHERE id = ?", (admin.id,))
        master.log_audit(admin.email, "DISABLE_PLATFORM_TOTP")
        return _redir("/account", ok="2FA TOTP disabled.")

    @router.post("/backups/run")
    def run_offsite_backup_now(request: Request, background: BackgroundTasks, csrf: str = Form(..., alias="_csrf")):
        """Full snapshot plus one archive per organisation, after the response is sent."""
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        settings = _get_base_settings(request)
        master = _get_master(request)
        secret = settings.secret_key or settings.load_or_create_secret()

        def _job() -> None:
            try:
                out_path = Path(settings.data_dir) / "backups" / "latest-saas-snapshot.fkhr"
                stats = create_encrypted_snapshot(Path(settings.data_dir), out_path, secret)
                per_tenant = run_tenant_backups(Path(settings.data_dir), secret)
                master.log_audit(admin.email, "RUN_ENCRYPTED_BACKUP", details={**stats, **per_tenant})
            except Exception as exc:  # pragma: no cover
                logger.exception("encrypted backup failed")
                master.log_audit(admin.email, "ENCRYPTED_BACKUP_FAILED", details={"error": str(exc)[:300]})

        background.add_task(_job)
        return _redir("/account", ok="Encrypted backup started. It appears in the audit log when finished.")

    @router.post("/account/password")
    def change_admin_password(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        current_password: str = Form(...),
        new_password: str = Form(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        if len(new_password.strip()) < 8:
            return _redir("/account", err="New password must be at least 8 characters.")
        master = _get_master(request)
        row = master.query_one("SELECT * FROM platform_admins WHERE id = ?", (admin.id,))
        if row is None or not verify_password(current_password, row["password_hash"], row["password_salt"]):
            return _redir("/account", err="Current password is incorrect.")
        pw_h, pw_s = hash_password(new_password.strip())
        master.execute(
            "UPDATE platform_admins SET password_hash = ?, password_salt = ? WHERE id = ?",
            (pw_h, pw_s, admin.id),
        )
        master.log_audit(admin.email, "CHANGE_PLATFORM_PASSWORD")
        settings = _get_base_settings(request)
        resp = _redir("/account", ok="Password updated. Every other session has been signed out.")
        resp.set_cookie(PLATFORM_COOKIE, sign_platform_session(settings, {**row, "password_hash": pw_h}),
                        httponly=True, samesite="lax", secure=settings.secure_cookies, max_age=12 * 3600)
        return resp

    @router.get("/integrations", response_class=HTMLResponse)
    def integrations_page(request: Request):
        admin = _require_admin_or_redirect(request)
        if isinstance(admin, RedirectResponse):
            return admin
        master = _get_master(request)
        rows = master.query("SELECT key, value FROM platform_settings")
        cfg = {r["key"]: r["value"] for r in rows}
        has_token = bool(cfg.get("meta_access_token"))
        return templates.TemplateResponse(
            request,
            "integrations.html",
            {
                "admin": admin,
                "active_nav": "integrations",
                **_flash_ctx(request),
                "meta_waba_id": cfg.get("meta_waba_id", ""),
                "meta_phone_number_id": cfg.get("meta_phone_number_id", ""),
                "meta_min_employees": cfg.get("meta_min_employees", "50"),
                "has_meta_token": has_token,
                "biz": {k: cfg.get(k, d) for k, d in BUSINESS_SETTING_DEFAULTS.items()},
            },
        )

    @router.post("/integrations/business")
    def save_business_settings(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        supplier_legal_name: str = Form(""),
        supplier_gstin: str = Form(""),
        supplier_address: str = Form(""),
        supplier_state_code: str = Form(""),
        supplier_sac: str = Form("997331"),
        gst_rate_percent: str = Form("18"),
        prices_include_gst: str = Form(""),
        invoice_prefix: str = Form("FHR"),
        auto_approve_trials: str = Form(""),
    ):
        import re as _re

        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        gstin = supplier_gstin.strip().upper().replace(" ", "")
        if gstin and not _re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$", gstin):
            return _redir("/integrations", err="Supplier GSTIN is not valid (15 characters, e.g. 27AAPFU0939F1ZV).")
        try:
            rate = float(gst_rate_percent or 0)
        except ValueError:
            rate = -1
        if not 0 <= rate <= 28:
            return _redir("/integrations", err="GST rate must be between 0 and 28 per cent.")
        prefix = _re.sub(r"[^A-Z0-9-]", "", invoice_prefix.strip().upper())[:8] or "FHR"
        updates = {
            "supplier_legal_name": supplier_legal_name.strip()[:200],
            "supplier_gstin": gstin,
            "supplier_address": supplier_address.strip()[:500],
            "supplier_state_code": (supplier_state_code.strip() or gstin[:2])[:2],
            "supplier_sac": _re.sub(r"[^0-9]", "", supplier_sac)[:8] or "997331",
            "gst_rate_percent": f"{rate:g}",
            "prices_include_gst": "1" if prices_include_gst else "0",
            "invoice_prefix": prefix,
            "auto_approve_trials": "1" if auto_approve_trials else "0",
        }
        for k, v in updates.items():
            master.execute(
                "INSERT INTO platform_settings (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
                (k, v),
            )
        master.log_audit(admin.email, "UPDATE_BUSINESS_SETTINGS", details=updates)
        return _redir("/integrations", ok="Business, GST and sign-up settings saved.")

    @router.post("/integrations")
    def save_integrations(
        request: Request,
        csrf: str = Form(..., alias="_csrf"),
        meta_waba_id: str = Form(""),
        meta_phone_number_id: str = Form(""),
        meta_access_token: str = Form(""),
        meta_min_employees: int = Form(50),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        settings = _get_base_settings(request)
        updates = {
            "meta_waba_id": meta_waba_id.strip(),
            "meta_phone_number_id": meta_phone_number_id.strip(),
            "meta_min_employees": str(max(1, int(meta_min_employees))),
        }
        if meta_access_token.strip():
            updates["meta_access_token"] = encrypt_secret(settings, meta_access_token.strip())
        for k, v in updates.items():
            master.execute(
                """
                INSERT INTO platform_settings (key, value, updated_at)
                VALUES (?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')
                """,
                (k, v),
            )
        master.log_audit(admin.email, "UPDATE_INTEGRATIONS", details={"meta_min_employees": updates["meta_min_employees"]})
        return _redir("/integrations", ok="Platform Meta Cloud API integrations saved.")

    plat.include_router(router)
    return plat
