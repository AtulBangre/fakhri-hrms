"""Public, unauthenticated SaaS endpoints: plans, self-serve trial sign-up and mobile sign-in.

Security rules every endpoint here follows:

* The caller's IP comes from :func:`app.deps.get_client_ip` (proxy-verified), never from a
  raw ``X-Forwarded-For`` header.
* Rate limits and single-use state live in :mod:`app.shared_state`, so they hold across
  workers and restarts.
* Mobile sign-in never tests a password against tenants the person does not belong to,
  honours the per-account lockout, and never skips login OTP.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from .. import auth as auth_core
from ..auth import authenticate
from ..config import Settings
from ..deps import get_client_ip
from ..shared_state import store
from ..tenant_resolver import check_tenant_active
from .auth import create_mobile_handoff_token
from .billing import gst_config
from .login_directory import candidates as directory_candidates
from .login_directory import identifiers_for_user, ident_hash, remember
from .master_db import MasterStorage
from .provisioning import validate_slug

logger = logging.getLogger("hrms.platform.public_api")

#: Origins of the Capacitor/Android/iOS app shells. These are not websites: only the
#: packaged app can use them, so they are always allowed.
APP_SHELL_ORIGINS = frozenset({"capacitor://localhost", "https://localhost", "ionic://localhost"})

GENERIC_LOGIN_ERROR = "Invalid username, email, mobile or password."
TRIAL_VERIFY_HOURS = 48


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or Settings()


def allowed_origins(settings: Settings) -> set[str]:
    base = (settings.base_domain or "").strip().lower()
    origins = set(APP_SHELL_ORIGINS)
    if base:
        origins |= {f"https://{base}", f"https://www.{base}"}
        parent = base.split(".", 1)[1] if base.count(".") >= 2 else ""
        if parent:
            origins |= {f"https://{parent}", f"https://www.{parent}"}
    if settings.platform_host:
        origins.add(f"https://{settings.platform_host.strip().lower()}")
    for extra in (settings.public_cors_origins or "").split(","):
        if extra.strip():
            origins.add(extra.strip().rstrip("/"))
    return origins


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin", "")
    if origin and origin in allowed_origins(_settings(request)):
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Vary": "Origin",
        }
    return {"Vary": "Origin"}


def _too_many(request: Request, message: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=429, headers=_cors_headers(request))


class TrialSignupPayload(BaseModel):
    company_name: str = Field(..., min_length=2, max_length=120)
    requested_slug: str = Field(..., min_length=3, max_length=32)
    contact_name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., min_length=5, max_length=120)
    phone: str = Field(default="", max_length=30)
    employee_count_est: int = Field(default=15, ge=1, le=50000)
    plan_slug: str = Field(default="growth", max_length=32)
    #: Hidden form field; real people leave it empty, form-filling bots do not.
    website: str = Field(default="", max_length=200)
    #: Cloudflare Turnstile token (required only when a Turnstile secret is configured).
    captcha_token: str = Field(default="", max_length=4096)
    industry_preset: str = Field(default="services", max_length=32)
    onboarding_excel_b64: str = Field(default="", max_length=3_000_000)


class DemoRequestPayload(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    company: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=5, max_length=120)
    phone: str = Field(..., min_length=6, max_length=30)
    staff_count: int = Field(default=25, ge=1, le=50000)
    preferred_time: str = Field(default="morning", max_length=40)
    website: str = Field(default="", max_length=200)
    captcha_token: str = Field(default="", max_length=4096)
    source: dict[str, Any] = Field(default_factory=dict)
    consent_version: str = Field(default="", max_length=32)


class MobileLoginPayload(BaseModel):
    identifier: str = Field(..., min_length=2, max_length=120)
    password: str = Field(..., min_length=1, max_length=200)
    slug: str | None = Field(default=None, max_length=32)


def _verify_captcha(settings: Settings, token: str, ip: str) -> bool:
    if not settings.turnstile_secret:
        return True
    if not token:
        return False
    try:
        resp = httpx.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret": settings.turnstile_secret, "response": token, "remoteip": ip},
            timeout=8,
        )
        return bool(resp.json().get("success"))
    except Exception:  # pragma: no cover - network failure fails closed
        logger.warning("turnstile verification unavailable")
        return False


def send_platform_email(settings: Settings, to: str, subject: str, body_html: str) -> None:
    """Send one platform email (no tenant outbox exists yet). Errors are logged, never raised."""
    from dataclasses import replace

    from ..notify import _send_email

    try:
        mail_settings = replace(settings, org_name="Fakhri HRMS")
        _send_email(None, mail_settings, {"id": 0, "recipient": to, "subject": subject, "body": body_html, "meta": None})
    except Exception:
        logger.exception("platform email to %s failed", to)


def _workspace_url(settings: Settings, tenant: dict[str, Any]) -> str:
    base_dom = settings.base_domain or "hrms.fakhriitservices.com"
    host = tenant.get("custom_domain") or f"{tenant['slug']}.{base_dom}"
    scheme = "http" if base_dom == "localhost" or base_dom.endswith(".localhost") else "https"
    return f"{scheme}://{host}"


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en-IN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f6f7f9;color:#111827;margin:0;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:14px;max-width:520px;padding:28px;line-height:1.55}}
h1{{font-size:20px;margin:0 0 10px}}a.btn{{display:inline-block;margin-top:14px;background:#111827;color:#fff;
padding:10px 16px;border-radius:9px;text-decoration:none}}
button.btn{{margin-top:14px;background:#111827;color:#fff;border:0;
padding:10px 16px;border-radius:9px;font:inherit;cursor:pointer}}</style></head>
<body><main class="card"><h1>{html.escape(title)}</h1>{body}</main></body></html>""",
        status_code=status_code,
    )


def build_public_router(get_master_fn: Any) -> APIRouter:
    router = APIRouter(prefix="/api/public", tags=["platform-public"])

    @router.options("/plans")
    @router.options("/site")
    @router.options("/slug-available")
    @router.options("/signup-trial")
    @router.options("/demo-request")
    @router.options("/mobile-login")
    def public_options(request: Request) -> Response:
        return Response(status_code=204, headers=_cors_headers(request))

    @router.get("/plans")
    def public_plans(request: Request) -> JSONResponse:
        master: MasterStorage = get_master_fn(request)
        rows = master.query(
            """
            SELECT slug, name, tagline, monthly_base_inr, yearly_base_inr,
                   per_employee_inr, max_employees, max_kiosks, max_storage_mb,
                   modules_json, whatsapp_tier, is_popular
            FROM plans
            WHERE is_active = 1
            ORDER BY monthly_base_inr ASC, id ASC
            """
        )
        plans = [
            {
                "plan_slug": row["slug"],
                "name": row["name"],
                "tagline": row["tagline"],
                "monthly_base_inr": row["monthly_base_inr"],
                "yearly_base_inr": row["yearly_base_inr"],
                "per_employee_inr": row["per_employee_inr"],
                "max_employees": row["max_employees"],
                "max_kiosks": row["max_kiosks"],
                "max_storage_mb": row["max_storage_mb"],
                "modules": json.loads(row["modules_json"] or "[]"),
                "whatsapp_tier": row["whatsapp_tier"],
                "is_popular": bool(row["is_popular"]),
                "display_order": idx,
            }
            for idx, row in enumerate(rows, start=1)
        ]
        min_emp_row = master.query_one("SELECT value FROM platform_settings WHERE key = 'meta_min_employees'")
        min_emp = int(min_emp_row["value"]) if min_emp_row and str(min_emp_row["value"]).isdigit() else 50
        settings = _settings(request)
        gst = gst_config(master)  # 0% until a supplier GSTIN is set (bill of supply)
        return JSONResponse(
            {
                "plans": plans,
                "gst_rate": gst["rate"],
                "prices_include_gst": gst["prices_include_gst"],
                "meta_whatsapp_min_employees": min_emp,
                "turnstile_site_key": settings.turnstile_site_key or None,
            },
            headers={**_cors_headers(request), "Cache-Control": "public, max-age=300"},
        )

    # ------------------------------------------------------------ trial sign-up
    @router.post("/signup-trial")
    def public_signup_trial(
        request: Request, payload: TrialSignupPayload, background: BackgroundTasks
    ) -> JSONResponse:
        settings = _settings(request)
        ip = get_client_ip(request)
        cors = _cors_headers(request)
        accepted = JSONResponse(
            {
                "ok": True,
                "status": "verification_sent",
                "message": "Check your inbox and click the confirmation link to activate your free trial.",
            },
            status_code=201,
            headers=cors,
        )
        if payload.website.strip():  # honeypot: answer like a success, store nothing
            return accepted
        if not store().allow(f"lead_ip:{ip}", limit=5, window_seconds=3600):
            return _too_many(request, "Too many trial requests. Please try again later.")
        if not _verify_captcha(settings, payload.captcha_token, ip):
            raise HTTPException(status_code=400, detail="Please complete the security check and try again.")
        try:
            clean_slug = validate_slug(payload.requested_slug)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        clean_email = payload.email.strip().lower()
        if "@" not in clean_email or "." not in clean_email.split("@")[-1] or " " in clean_email:
            raise HTTPException(status_code=400, detail="Valid work email address is required.")
        if not store().allow(f"lead_email:{clean_email}", limit=3, window_seconds=86400):
            return _too_many(request, "Too many trial requests for this email. Please check your inbox.")

        master: MasterStorage = get_master_fn(request)
        plan_slug = payload.plan_slug.strip().lower()
        if master.query_one("SELECT id FROM plans WHERE slug = ? AND is_active = 1", (plan_slug,)) is None:
            raise HTTPException(status_code=400, detail="Invalid or inactive plan selected.")
        if master.get_tenant_by_slug(clean_slug) is not None:
            raise HTTPException(status_code=409, detail="Requested workspace slug is already taken.")
        if master.query_one(
            "SELECT id FROM trial_leads WHERE requested_slug = ? AND status = 'pending'",
            (clean_slug,),
        ) is not None:
            raise HTTPException(status_code=409, detail="A pending trial request already exists for this workspace slug.")

        pending_xlsx_bytes: bytes | None = None
        if payload.onboarding_excel_b64.strip():
            from .onboarding_excel import parse_and_validate_onboarding_xlsx

            raw_b64 = payload.onboarding_excel_b64.strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                pending_xlsx_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception as exc:
                raise HTTPException(status_code=400, detail="Invalid Excel file encoding.") from exc
            if len(pending_xlsx_bytes) > 2 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Excel file is too large (max 2 MB).")
            try:
                parse_and_validate_onboarding_xlsx(pending_xlsx_bytes)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Excel sheet error: {exc}") from exc

        token = secrets.token_urlsafe(32)
        preset = (payload.industry_preset or "services").strip().lower()
        if preset not in ("services", "factory", "school", "generic"):
            preset = "services"
        lead_id = master.execute(
            """
            INSERT INTO trial_leads (
                company_name, requested_slug, contact_name, email,
                phone, employee_count_est, plan_slug, industry_preset, status, verify_token_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unverified', ?)
            """,
            (
                payload.company_name.strip(),
                clean_slug,
                payload.contact_name.strip(),
                clean_email,
                payload.phone.strip(),
                payload.employee_count_est,
                plan_slug,
                preset,
                hashlib.sha256(token.encode()).hexdigest(),
            ),
        )
        if pending_xlsx_bytes is not None:
            from .provisioning import pending_onboarding_file, remove_stale_onboarding_files

            # One file per request. Named by workspace, a second sign-up could replace the first one's file.
            pending_file = pending_onboarding_file(settings, lead_id)
            pending_file.parent.mkdir(parents=True, exist_ok=True)
            pending_file.write_bytes(pending_xlsx_bytes)
            remove_stale_onboarding_files(master, settings)
        link = f"https://{settings.platform_host}/api/public/verify-trial?token={token}"
        if settings.platform_host.endswith("localhost"):
            link = f"http://{settings.platform_host}/api/public/verify-trial?token={token}"
        body = (
            f"<p>Hello {html.escape(payload.contact_name.strip())},</p>"
            f"<p>Thank you for choosing Fakhri HRMS for <strong>{html.escape(payload.company_name.strip())}</strong>. "
            f"Please confirm your email address to activate your free trial workspace "
            f"<code>{html.escape(clean_slug)}</code>.</p>"
            f'<p><a href="{html.escape(link)}">Confirm my email and start the trial</a></p>'
            f"<p>This link is valid for {TRIAL_VERIFY_HOURS} hours. If you did not request a trial, ignore this email.</p>"
        )
        background.add_task(send_platform_email, settings, clean_email, "Confirm your Fakhri HRMS free trial", body)
        return accepted

    def _find_lead(master: MasterStorage, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        return master.query_one(
            "SELECT * FROM trial_leads WHERE verify_token_hash = ? AND status = 'unverified'",
            (hashlib.sha256(token.encode()).hexdigest(),),
        )

    _INVALID_LINK = (
        "Link expired or already used",
        "<p>This confirmation link is no longer valid. If you have already confirmed, check your inbox "
        "for the workspace email, or request a new trial.</p>",
    )

    @router.get("/verify-trial")
    def verify_trial_page(request: Request, token: str = ""):
        """Show a confirm button only. Email security scanners open links automatically;
        a GET must never use up the token or create a workspace."""
        master: MasterStorage = get_master_fn(request)
        if not store().allow(f"verify_ip:{get_client_ip(request)}", limit=30, window_seconds=3600):
            return _page("Please wait", "<p>Too many attempts. Try again in a little while.</p>", 429)
        lead = _find_lead(master, token)
        if lead is None:
            return _page(*_INVALID_LINK, 400)
        return _page(
            "Confirm your free trial",
            f"<p>Confirm your email to activate the workspace <code>{html.escape(lead['requested_slug'])}</code> "
            f"for <strong>{html.escape(lead['company_name'])}</strong>.</p>"
            '<form method="post" action="/api/public/verify-trial">'
            f'<input type="hidden" name="token" value="{html.escape(token)}">'
            '<button class="btn" type="submit">Confirm and start my trial</button></form>',
        )

    @router.post("/verify-trial")
    def verify_trial(request: Request, token: str = Form("")):
        settings = _settings(request)
        master: MasterStorage = get_master_fn(request)
        if not store().allow(f"verify_ip:{get_client_ip(request)}", limit=30, window_seconds=3600):
            return _page("Please wait", "<p>Too many attempts. Try again in a little while.</p>", 429)
        lead = master.query_one(
            "SELECT * FROM trial_leads WHERE verify_token_hash = ? AND status = 'unverified'",
            (hashlib.sha256((token or "").encode()).hexdigest(),),
        ) if token else None
        if lead is None:
            return _page(*_INVALID_LINK, 400)
        created = datetime.fromisoformat(str(lead["created_at"]).replace("Z", "+00:00").replace(" ", "T"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created > timedelta(hours=TRIAL_VERIFY_HOURS):
            master.execute("UPDATE trial_leads SET status = 'expired', verify_token_hash = NULL WHERE id = ?", (lead["id"],))
            return _page("Link expired", "<p>This confirmation link has expired. Please request a new trial.</p>", 400)

        master.execute(
            "UPDATE trial_leads SET status = 'pending', verified_at = datetime('now'), verify_token_hash = NULL WHERE id = ?",
            (lead["id"],),
        )
        auto = master.query_one("SELECT value FROM platform_settings WHERE key = 'auto_approve_trials'")
        if auto is not None and str(auto["value"]).strip() in ("0", "no", "false"):
            return _page(
                "Email confirmed",
                "<p>Thank you. Your email is confirmed and our team will activate your workspace shortly. "
                "You will receive an email as soon as it is ready.</p>",
            )

        from .provisioning import approve_trial_lead

        try:
            result = approve_trial_lead(master, settings, int(lead["id"]), actor_email="self-signup", send_welcome=True)
        except ValueError as exc:
            master.execute("UPDATE trial_leads SET status = 'pending' WHERE id = ?", (lead["id"],))
            logger.warning("auto-provisioning lead %s failed: %s", lead["id"], exc)
            return _page(
                "Email confirmed",
                "<p>Your email is confirmed. We could not create the workspace automatically "
                f"({html.escape(str(exc))}), so our team will contact you shortly.</p>",
            )
        tenant = result["tenant"]
        url = _workspace_url(settings, tenant)
        return _page(
            "Your workspace is ready",
            f"<p>Welcome to Fakhri HRMS. Your workspace <strong>{html.escape(tenant['org_name'])}</strong> is live at "
            f"<code>{html.escape(url)}</code>.</p><p>We have emailed you a secure link to set your password. "
            "The link is valid for a limited time.</p>"
            f'<a class="btn" href="{html.escape(url)}/login">Go to my workspace</a>',
        )

    # ------------------------------------------------------------ mobile sign-in
    @router.get("/slug-available")
    def slug_available(request: Request, slug: str = "") -> JSONResponse:
        cors = _cors_headers(request)
        master: MasterStorage = get_master_fn(request)
        try:
            clean = validate_slug(slug)
        except ValueError as exc:
            return JSONResponse({"available": False, "error": str(exc)}, headers=cors)

        def _taken(candidate: str) -> bool:
            if master.get_tenant_by_slug(candidate) is not None:
                return True
            return master.query_one(
                "SELECT id FROM trial_leads WHERE requested_slug = ? AND status = 'pending'",
                (candidate,),
            ) is not None

        if not _taken(clean):
            return JSONResponse({"available": True, "slug": clean}, headers=cors)
        suggestion = next((f"{clean[:28]}-{i}" for i in range(2, 20) if not _taken(f"{clean[:28]}-{i}")), None)
        return JSONResponse({"available": False, "slug": clean, "suggestion": suggestion}, headers=cors)

    @router.get("/onboarding-template.xlsx")
    def public_onboarding_template(request: Request) -> Response:
        from .onboarding_excel import build_onboarding_template_xlsx

        payload = build_onboarding_template_xlsx()
        return Response(
            content=payload,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                **_cors_headers(request),
                "Content-Disposition": 'attachment; filename="hrms_org_setup_template.xlsx"',
                "Cache-Control": "public, max-age=3600",
            },
        )

    @router.get("/site")
    def public_site_content(request: Request) -> JSONResponse:
        master: MasterStorage = get_master_fn(request)
        rows = {r["key"]: r["value"] for r in master.query("SELECT key, value FROM platform_settings")}

        def _json_list(key: str) -> list[Any]:
            try:
                val = json.loads(rows.get(key) or "[]")
                return val if isinstance(val, list) else []
            except Exception:
                return []

        ann_text = (rows.get("site_announcement_text") or "").strip()
        ann_href = (rows.get("site_announcement_href") or "").strip()
        auto_row = rows.get("auto_approve_trials")
        auto_approve = True if auto_row is None else str(auto_row).strip() not in ("0", "no", "false")
        trial_days = int(rows["site_trial_days"]) if str(rows.get("site_trial_days", "")).isdigit() else 14

        return JSONResponse(
            {
                "announcement": {"text": ann_text, "href": ann_href or None} if ann_text else None,
                "contact": {
                    "sales_email": rows.get("site_sales_email") or None,
                    "sales_phone": rows.get("site_sales_phone") or None,
                    "whatsapp": rows.get("site_whatsapp") or None,
                    "address": rows.get("site_address") or None,
                },
                "faqs": [f for f in _json_list("site_faqs_json") if isinstance(f, dict) and f.get("published", True)],
                "changelog": [c for c in _json_list("site_changelog_json") if isinstance(c, dict) and c.get("published", True)],
                "trial_days": trial_days,
                "auto_approve_trials": auto_approve,
            },
            headers={**_cors_headers(request), "Cache-Control": "public, max-age=300"},
        )

    @router.post("/demo-request")
    def public_demo_request(
        request: Request, payload: DemoRequestPayload, background: BackgroundTasks
    ) -> JSONResponse:
        settings = _settings(request)
        ip = get_client_ip(request)
        cors = _cors_headers(request)
        accepted = JSONResponse(
            {"ok": True, "message": "Demo request received. Our team will reach out shortly."},
            status_code=201,
            headers=cors,
        )
        if payload.website.strip():
            return accepted
        if not store().allow(f"demo_ip:{ip}", limit=8, window_seconds=3600):
            return _too_many(request, "Too many demo requests. Please try again later.")
        if not _verify_captcha(settings, payload.captcha_token, ip):
            raise HTTPException(status_code=400, detail="Please complete the security check and try again.")
        clean_email = payload.email.strip().lower()
        if "@" not in clean_email or "." not in clean_email.split("@")[-1] or " " in clean_email:
            raise HTTPException(status_code=400, detail="Valid work email address is required.")

        master: MasterStorage = get_master_fn(request)
        master.execute(
            """
            INSERT INTO demo_requests (name, company, email, phone, staff_count, preferred_time, source_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.name.strip(),
                payload.company.strip(),
                clean_email,
                payload.phone.strip(),
                payload.staff_count,
                payload.preferred_time.strip() or "morning",
                json.dumps(payload.source or {}),
            ),
        )
        return accepted

    @router.post("/mobile-login")
    def mobile_auto_login(request: Request, payload: MobileLoginPayload) -> Response:
        from ..routes.auth_routes import login_otp_required

        settings = _settings(request)
        cors = _cors_headers(request)
        ip = get_client_ip(request)
        ident = payload.identifier.strip()
        ident_key = ident_hash(settings, ident)
        if not store().allow(f"mob_ip:{ip}", limit=30, window_seconds=600) or not store().allow(
            f"mob_id:{ident_key}", limit=10, window_seconds=600
        ):
            return _too_many(request, "Too many sign-in attempts. Please wait 10 minutes and try again.")

        master: MasterStorage = get_master_fn(request)
        req_slug = (payload.slug or "").strip().lower() or None
        slugs = [req_slug] if req_slug else directory_candidates(master, settings, ident)

        tenants: list[dict[str, Any]] = []
        for slug in dict.fromkeys(slugs):
            tenant = master.get_tenant_by_slug(slug)
            if tenant is None or tenant.get("archived_at"):
                continue
            allowed, _code, _msg = check_tenant_active(tenant)
            if allowed:
                tenants.append(tenant)

        pool = getattr(request.app.state, "tenant_pool", None)
        matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
        locked = False
        if not tenants:
            # Same work as a real check, so response time does not reveal unknown accounts.
            auth_core.verify_password(payload.password, "0" * 64, "0" * 32)
        for tenant in tenants:
            if pool is None:
                break
            t_storage, _t_settings = pool.get(tenant)
            if auth_core.login_locked(t_storage, ident, ip):
                locked = True
                continue
            user = authenticate(t_storage, ident, payload.password)
            if user is None:
                auth_core.record_login_failure(t_storage, ident, ip)
                t_storage.audit(actor=ident[:40], action="login_failed", entity="user", ip=ip, detail="mobile")
                continue
            auth_core.clear_login_failures(t_storage, ident)
            user = dict(user)
            remember(master, settings, tenant["slug"], [ident, *identifiers_for_user(t_storage, user)])
            matches.append((tenant, user))

        if not matches:
            if locked:
                return _too_many(request, "Too many failed sign-ins. Wait 10 minutes, or reset your password.")
            return JSONResponse(
                {
                    "ok": False,
                    "error": GENERIC_LOGIN_ERROR,
                    # Shown for every failure without a code, so it reveals nothing about the account.
                    "workspace_hint": req_slug is None,
                },
                status_code=401,
                headers=cors,
            )

        if len(matches) > 1:
            orgs = [
                {"slug": t["slug"], "org_name": t["org_name"], "domain": _workspace_url(settings, t).split("://", 1)[1]}
                for t, _ in matches
            ]
            return JSONResponse({"ok": True, "status": "multiple", "organizations": orgs}, headers=cors)

        tenant, user = matches[0]
        workspace_url = _workspace_url(settings, tenant)
        base = {"ok": True, "slug": tenant["slug"], "org_name": tenant["org_name"], "workspace_url": workspace_url}
        if login_otp_required(request, settings, user):
            # Login OTP is never bypassed: finish on the workspace's own sign-in page.
            return JSONResponse({**base, "status": "otp_required", "login_url": f"{workspace_url}/login"}, headers=cors)

        tok = create_mobile_handoff_token(
            settings, tenant["slug"], int(user["id"]), session_version=int(user.get("session_version") or 0)
        )
        return JSONResponse(
            {
                **base,
                "status": "authenticated",
                "handoff_post_url": f"{workspace_url}/auth/handoff",
                "handoff_token": tok,
                # Kept for app builds released before the POST handoff existed.
                "handoff_url": f"{workspace_url}/auth/handoff?token={tok}",
            },
            headers=cors,
        )

    return router
