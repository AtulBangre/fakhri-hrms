"""Independent Platform Owner Portal routes (``platform.hrms.fakhriitservices.com``)."""

from __future__ import annotations

import csv
import hashlib
import hmac
import html as html_lib
import io
import json
import re
import secrets
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.background import BackgroundTask

from ..auth import hash_password, verify_password
from ..config import Settings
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
from .backup_offsite import create_encrypted_snapshot
from .billing import (
    create_razorpay_order,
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


def _get_master(request: Request) -> MasterStorage:
    master = getattr(request.app.state, "master_db", None)
    if master is None:
        raise HTTPException(status_code=503, detail="Platform master database not initialized.")
    return master


def _get_base_settings(request: Request) -> Settings:
    return request.app.state.settings


def _require_admin(request: Request) -> PlatformAdmin:
    admin = get_platform_session(request, _get_base_settings(request))
    if admin is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Platform login required.")
    return admin


def _require_admin_or_redirect(request: Request) -> PlatformAdmin | RedirectResponse:
    admin = get_platform_session(request, _get_base_settings(request))
    if admin is None:
        return RedirectResponse("/login", status_code=303)
    return admin


def _redir(url: str, *, ok: str | None = None, err: str | None = None, anchor: str = "") -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if ok:
        url = f"{url}{sep}ok={quote(ok)}"
    elif err:
        url = f"{url}{sep}err={quote(err)}"
    if anchor:
        url = f"{url}#{anchor}"
    return RedirectResponse(url, status_code=303)


def _flash_ctx(request: Request) -> dict[str, Any]:
    return {
        "ok_msg": request.query_params.get("ok"),
        "err_msg": request.query_params.get("err"),
        "temp_secret": request.cookies.get("hrms_plat_temp_pw", ""),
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
        ip = request.client.host if request.client else "unknown"

        challenge_admin_id = _read_totp_challenge(
            request.cookies.get(_TOTP_CHALLENGE_COOKIE), settings.secret_key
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
                    _sign_totp_challenge(int(admin["id"]), settings.secret_key),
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
        mrr = sum(float(t["monthly_base_inr"] or 0) for t in tenants if t["status"] == "active" and not t["is_primary"])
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

    _ONBOARD_CREDS_CACHE: dict[str, tuple[int, str, float, list[dict[str, str]]]] = {}

    def _stash_onboard_creds(admin_id: int, slug: str, creds: list[dict[str, str]]) -> str | None:
        if not creds:
            return None
        now = time.time()
        for k in [k for k, v in _ONBOARD_CREDS_CACHE.items() if v[2] < now]:
            _ONBOARD_CREDS_CACHE.pop(k, None)
        tok = secrets.token_urlsafe(24)
        _ONBOARD_CREDS_CACHE[tok] = (admin_id, slug, now + 300.0, creds)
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
    async def preview_onboarding_excel(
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
        xlsx_bytes = await onboarding_excel.read(MAX_XLSX_BYTES + 1)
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
                "quota": {
                    "plan_name": plan["name"] if plan else "Selected Plan",
                    "max_employees": max_emp,
                    "incoming_active": incoming_active,
                    "within_quota": within_quota,
                },
            }
        )

    @router.post("/tenants")
    async def create_tenant_submit(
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
        skip_sample_rows: str = Form(""),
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
            logo_bytes = await org_logo.read(MAX_LOGO_BYTES + 1)
            if len(logo_bytes) > MAX_LOGO_BYTES:
                return _redir("/tenants?new=1", err="Organization logo must be 2 MB or smaller.")

        onboarding_payload = None
        if onboarding_excel is not None and onboarding_excel.filename:
            if not onboarding_excel.filename.lower().endswith(".xlsx"):
                return _redir("/tenants?new=1", err="Onboarding file must be an .xlsx Excel file.")
            xlsx_bytes = await onboarding_excel.read(MAX_XLSX_BYTES + 1)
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
            resp.set_cookie(
                "hrms_plat_temp_pw",
                f"{res['admin_username']} / {res['temp_password']}",
                httponly=True,
                samesite="lax",
                secure=sec_cookie,
                max_age=120,
            )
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
    async def onboard_existing_tenant_excel(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        skip_sample_rows: str = Form(""),
        org_logo: UploadFile | None = File(None),
        onboarding_excel: UploadFile | None = File(None),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)

        logo_bytes: bytes | None = None
        if org_logo is not None and org_logo.filename:
            logo_bytes = await org_logo.read(MAX_LOGO_BYTES + 1)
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
            xlsx_bytes = await onboarding_excel.read(MAX_XLSX_BYTES + 1)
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
        entry = _ONBOARD_CREDS_CACHE.get(tok)
        if not entry or entry[0] != admin.id or entry[1] != slug or entry[2] < time.time():
            raise HTTPException(status_code=404, detail="Credentials download link expired or invalid.")
        _ONBOARD_CREDS_CACHE.pop(tok, None)
        creds = entry[3]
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
        if onboard_creds_tok and onboard_creds_tok not in _ONBOARD_CREDS_CACHE:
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
            resp.delete_cookie("hrms_plat_temp_pw")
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
        master.log_audit(admin.email, "ARCHIVE_TENANT", target_tenant_slug=slug)
        return _redir(f"/tenants/{slug}", ok="Organization archived and suspended. Database & uploads preserved.")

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
        return templates.TemplateResponse(
            request,
            "leads.html",
            {"admin": admin, "active_nav": "leads", **_flash_ctx(request), "leads": leads},
        )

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
        resp.set_cookie(
            "hrms_plat_temp_pw",
            f"{result['admin_username']} / {result['temp_password']}",
            httponly=True,
            samesite="lax",
            secure=_get_base_settings(request).secure_cookies,
            max_age=120,
        )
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
            ok=f"Billing check complete: {len(res['expired'])} expired, {len(res['reminders'])} reminder candidates.",
        )

    def _expected_plan_amount_inr(plan: dict[str, Any], tenant: dict[str, Any], billing_cycle: str) -> float:
        base_amt = float(plan["yearly_base_inr"] if billing_cycle == "yearly" else plan["monthly_base_inr"])
        per_emp = float(plan.get("per_employee_inr") or 0.0)
        emp_count = int(_tenant_metrics(tenant)["active_employees"])
        mult = 12 if billing_cycle == "yearly" else 1
        return round(base_amt + (per_emp * emp_count * mult), 2)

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
        if billing_cycle not in ("monthly", "yearly"):
            raise HTTPException(status_code=400, detail="Invalid billing cycle.")
        amount = _expected_plan_amount_inr(plan, tenant, billing_cycle)
        if amount <= 0:
            raise HTTPException(status_code=400, detail="Plan amount must be greater than zero for online checkout.")
        try:
            order = create_razorpay_order(
                key_id=settings.razorpay_key_id,
                key_secret=settings.razorpay_key_secret,
                amount_inr=amount,
                receipt=f"{slug}-{billing_cycle}",
                notes={"tenant_slug": slug, "plan_id": str(plan_id), "billing_cycle": billing_cycle},
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Razorpay order failed: {exc}") from exc
        return JSONResponse({"ok": True, "key_id": settings.razorpay_key_id, "order": order})

    @router.post("/tenants/{slug}/razorpay-verify")
    def verify_tenant_razorpay_payment(
        request: Request,
        slug: str,
        csrf: str = Form(..., alias="_csrf"),
        plan_id: int = Form(...),
        billing_cycle: str = Form("monthly"),
        razorpay_order_id: str = Form(...),
        razorpay_payment_id: str = Form(...),
        razorpay_signature: str = Form(...),
        amount_inr: float = Form(...),
    ):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        settings = _get_base_settings(request)
        tenant = master.get_tenant_by_slug(slug)
        plan = master.query_one("SELECT * FROM plans WHERE id = ?", (plan_id,))
        if tenant is None or plan is None:
            raise HTTPException(status_code=404, detail="Tenant or plan not found.")
        if billing_cycle not in ("monthly", "yearly"):
            raise HTTPException(status_code=400, detail="Invalid billing cycle.")
        if not verify_razorpay_payment_signature(
            razorpay_order_id, razorpay_payment_id, razorpay_signature, settings.razorpay_key_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid Razorpay payment signature.")
        expected_amount = _expected_plan_amount_inr(plan, tenant, billing_cycle)
        if expected_amount <= 0 or abs(float(amount_inr) - expected_amount) > 1.0:
            raise HTTPException(status_code=400, detail="Payment amount does not match server plan pricing.")
        sub = record_subscription(
            master,
            tenant_id=tenant["id"],
            plan_id=plan_id,
            billing_cycle=billing_cycle,
            amount_paid_inr=expected_amount,
            payment_method="razorpay",
            gateway_payment_id=razorpay_payment_id.strip(),
            admin_email=admin.email,
        )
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
        e = lambda v: html_lib.escape(str(v or ""), quote=True)
        html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Invoice {e(sub['invoice_number'])}</title>
        <style>body{{font-family:system-ui,sans-serif;max-width:680px;margin:40px auto;padding:24px;color:#0f172a}}
        .box{{border:1px solid #e2e8f0;border-radius:10px;padding:24px}}table{{width:100%;border-collapse:collapse;margin-top:16px}}
        td,th{{padding:10px;border-bottom:1px solid #e2e8f0;text-align:left}}@media print{{.noprint{{display:none}}}}</style></head>
        <body><div class="box"><div style="display:flex;justify-content:space-between;align-items:center">
        <h2 style="margin:0">Tax Invoice / Receipt</h2><code>{e(sub['invoice_number'])}</code></div>
        <p style="color:#64748b">Billed To: <strong>{e(tenant['org_name'])}</strong> (<code>{e(tenant['slug'])}</code>)</p>
        <table><tr><th>Plan</th><td>{e(sub['plan_name'])} ({e(sub['billing_cycle'])})</td></tr>
        <tr><th>Amount Paid</th><td><strong>₹{e(sub['amount_paid_inr'])}</strong></td></tr>
        <tr><th>Payment Method</th><td>{e(sub['payment_method'])} {e(sub.get('gateway_payment_id'))}</td></tr>
        <tr><th>Valid From</th><td>{e(str(sub['starts_at'])[:10])}</td></tr>
        <tr><th>Expires On</th><td>{e(str(sub['expires_at'])[:10])}</td></tr></table>
        <div class="noprint" style="margin-top:20px;display:flex;gap:10px">
        <button onclick="window.print()" style="padding:8px 16px;cursor:pointer">Print / Save PDF</button>
        <a href="/tenants/{e(slug)}#tab-billing" style="padding:8px 16px">Back to Tenant</a></div></div></body></html>"""
        return HTMLResponse(html)

    @router.post("/webhooks/razorpay")
    async def razorpay_webhook(request: Request):
        master = _get_master(request)
        settings = _get_base_settings(request)
        raw = await request.body()
        sig = request.headers.get("x-razorpay-signature", "")
        wh_secret = settings.razorpay_webhook_secret or settings.razorpay_key_secret
        if not verify_razorpay_signature(raw, sig, wh_secret):
            raise HTTPException(status_code=403, detail="Invalid Razorpay signature.")
        body = json.loads(raw.decode("utf-8"))
        event = body.get("event", "")
        if event in ("payment.captured", "order.paid"):
            pay = ((body.get("payload") or {}).get("payment") or {}).get("entity") or {}
            notes = pay.get("notes") or {}
            slug = str(notes.get("tenant_slug") or "").strip()
            tenant = master.get_tenant_by_slug(slug) if slug else None
            if tenant is not None:
                plan_id = int(notes.get("plan_id") or tenant["plan_id"])
                cycle = str(notes.get("billing_cycle") or "monthly")
                amt_inr = float(pay.get("amount", 0)) / 100.0
                record_subscription(
                    master,
                    tenant_id=tenant["id"],
                    plan_id=plan_id,
                    billing_cycle=cycle,
                    amount_paid_inr=amt_inr,
                    payment_method="razorpay",
                    gateway_payment_id=str(pay.get("id") or "").strip() or None,
                    admin_email="razorpay-webhook",
                )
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

    def _sign_pending_totp(sec: str, secret_key: str) -> str:
        sig = hmac.new(secret_key.encode("utf-8"), sec.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{sec}.{sig}"

    def _read_pending_totp(tok: str | None, secret_key: str) -> str | None:
        if not tok or "." not in tok:
            return None
        sec, sig = tok.rsplit(".", 1)
        expected = hmac.new(secret_key.encode("utf-8"), sec.encode("utf-8"), hashlib.sha256).hexdigest()
        return sec if hmac.compare_digest(sig, expected) else None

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
            request.cookies.get("hrms_plat_pending_totp"), settings.secret_key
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
            resp.delete_cookie("hrms_plat_temp_pw")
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
            _sign_pending_totp(sec, settings.secret_key),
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
        pending_sec = _read_pending_totp(request.cookies.get("hrms_plat_pending_totp"), settings.secret_key)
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
    def disable_admin_totp(request: Request, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        master = _get_master(request)
        master.execute("UPDATE platform_admins SET totp_secret = NULL WHERE id = ?", (admin.id,))
        master.log_audit(admin.email, "DISABLE_PLATFORM_TOTP")
        return _redir("/account", ok="2FA TOTP disabled.")

    @router.post("/backups/run")
    def run_offsite_backup_now(request: Request, csrf: str = Form(..., alias="_csrf")):
        admin = _require_admin(request)
        verify_platform_csrf(admin, csrf)
        settings = _get_base_settings(request)
        out_path = Path(settings.data_dir) / "backups" / "latest-saas-snapshot.fkhr"
        stats = create_encrypted_snapshot(Path(settings.data_dir), out_path, settings.secret_key)
        _get_master(request).log_audit(admin.email, "RUN_ENCRYPTED_BACKUP", details=stats)
        return _redir("/account", ok=f"Encrypted DR snapshot created ({stats['databases_backed_up']} DBs, {stats['encrypted_bytes']} bytes).")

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
        return _redir("/account", ok="Platform Super Admin password updated.")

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
            },
        )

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
