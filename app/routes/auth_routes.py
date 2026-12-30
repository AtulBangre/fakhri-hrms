"""Sign in / sign out for both the HR console and the gate kiosk."""

from __future__ import annotations

from html import escape as html_escape

import base64
import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import auth
from ..auth import (
    ROLE_EMPLOYEE,
    ROLE_HR,
    ROLE_KIOSK,
    authenticate,
    clear_session_cookie,
    create_session_token,
    set_session_cookie,
    verify_form_csrf,
)
from ..config import Settings
from ..deps import get_client_ip, get_face, get_session, get_settings_dep, get_storage, redirect, render
from ..face import FaceService, FaceServiceError, FaceServiceUnavailable
from ..services import employees as employees_service
from ..db import Storage
from ..uploads import read_capped

logger = logging.getLogger("hrms.auth")
router = APIRouter(tags=["auth"])


def is_safe_redirect(url: str | None) -> bool:
    """Ensure the target is a safe local path (rejecting protocol-relative and external URLs)."""
    if not url or not url.startswith("/"):
        return False
    if url.startswith(("//", "/\\")):
        return False
    parsed = urlsplit(url)
    return not parsed.netloc and not parsed.scheme


def _show_demo_hint(request: Request, settings: Settings) -> bool:
    if getattr(settings, "saas_mode", False):
        return False
    host = request.client.host if request.client else ""
    is_local = host in ("127.0.0.1", "::1", "localhost", "testclient")
    return is_local and (settings.data_dir / "initial_credentials.txt").exists()


def _base_settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings_dep(request)


def _sign_cookie_payload(secret_key: str, payload: dict) -> str:
    import hashlib, hmac, json

    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(secret_key.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(raw).decode("ascii") + "." + sig


def _read_cookie_payload(secret_key: str, token: str | None) -> dict | None:
    import hashlib, hmac, json, time

    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        raw = base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8")
        expected = hmac.new(secret_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(raw)
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None


def purge_expired_otps(storage: Storage, master=None) -> None:
    """Immediately remove expired or already-used OTPs from tenant and platform DBs."""
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.execute("DELETE FROM otp_codes WHERE expires_at <= ? OR used_at IS NOT NULL", (now_iso,))
    if master is not None:
        try:
            master.execute("DELETE FROM platform_live_otps WHERE expires_at <= ?", (now_iso,))
        except Exception:
            pass


def _is_centralized_login(request: Request, base_settings: Settings) -> bool:
    if not getattr(base_settings, "saas_mode", False):
        return False
    if getattr(request.app.state, "master_db", None) is None or getattr(request.app.state, "tenant_pool", None) is None:
        return False
    from ..tenant_resolver import normalize_host

    req_host = normalize_host(request.headers.get("host"))
    base = normalize_host(base_settings.base_domain)
    return bool(req_host and base and req_host == base)


#: Codes sent to one login per hour, and wrong codes accepted per 15 minutes. Counted per
#: login, so asking for a new code never buys more guesses.
OTP_SENDS_PER_HOUR = 6
OTP_RESEND_SECONDS = 60
OTP_GUESSES = 10
OTP_GUESS_WINDOW = 900


def _otp_key(kind: str, tenant_slug: str | None, user_id: int) -> str:
    return f"otp_{kind}:{tenant_slug or 'local'}:{int(user_id)}"


def _clear_otp_limits(tenant_slug: str | None, user_id: int) -> None:
    from ..shared_state import store

    for kind in ("send", "resend", "guess"):
        store().clear(_otp_key(kind, tenant_slug, user_id))


def login_otp_required(
    request: Request, base_settings: Settings, user: dict, *, centralized: bool = False
) -> bool:
    """Whether this login must confirm a one-time code.

    The single rule for every way in (web, mobile app, handoff, face): the user's own
    mode, the server-wide switch and the platform owner's switch.
    """
    if centralized:
        return True
    if getattr(base_settings, "require_login_otp", False):
        return True
    if (user.get("login_otp_mode") or "off").strip().lower() in ("self", "approver"):
        return True
    master = getattr(request.app.state, "master_db", None)
    if getattr(base_settings, "saas_mode", False) and master is not None:
        row = master.query_one("SELECT value FROM platform_settings WHERE key = 'require_global_login_otp'")
        if row and str(row["value"]).strip() == "1":
            return True
    return False


def _mask_email(email: str) -> str:
    if "@" not in email:
        return email
    local, dom = email.split("@", 1)
    if len(local) <= 2:
        return f"{local[0]}***@{dom}" if local else f"***@{dom}"
    return f"{local[:2]}***@{dom}"


def _resolve_otp_email_target(storage: Storage, user: dict) -> tuple[str | None, str]:
    from ..rbac import resolve_login_otp_recipient

    mode = (user.get("login_otp_mode") or "off").strip().lower()
    if mode in ("self", "approver"):
        recipient = resolve_login_otp_recipient(storage, user)
        if recipient is None or not recipient.get("email"):
            return None, ""
        em = str(recipient["email"]).strip()
        return em, _mask_email(em)

    direct = (user.get("email") or "").strip()
    if not direct and user.get("employee_id"):
        emp = storage.query_one("SELECT email FROM employees WHERE id = ?", (user["employee_id"],))
        if emp and emp.get("email"):
            direct = str(emp["email"]).strip()
    if not direct:
        uname = str(user.get("username") or "").strip()
        if "@" in uname and "." in uname.split("@", 1)[1]:
            direct = uname
    if direct:
        return direct, _mask_email(direct)

    fallback = storage.query_one(
        "SELECT email FROM users WHERE role IN ('admin', 'hr') AND active = 1 "
        "AND COALESCE(email, '') != '' ORDER BY id ASC LIMIT 1"
    )
    if fallback and fallback.get("email"):
        em = str(fallback["email"]).strip()
        return em, f"Workspace Admin ({_mask_email(em)})"

    return "", "Workspace Admin / Platform OTPs"


def _workspace_url_for_tenant(request: Request, base_settings: Settings, tenant: dict) -> str:
    custom = (tenant.get("custom_domain") or "").strip()
    scheme = request.url.scheme or "https"
    if custom:
        return f"{scheme}://{custom}"
    base = (base_settings.base_domain or "").strip()
    host_hdr = (request.headers.get("host") or "").strip()
    port = f":{host_hdr.split(':', 1)[1]}" if ":" in host_hdr else ""
    return f"{scheme}://{tenant['slug']}.{base}{port}"


def _issue_login_otp_challenge(
    request: Request,
    *,
    storage: Storage,
    t_settings: Settings,
    base_settings: Settings,
    user: dict,
    tenant_slug: str,
    org_name: str,
    next_url: str,
    centralized: bool,
) -> RedirectResponse:
    import hashlib, secrets
    from datetime import datetime, timedelta, timezone
    from .. import notify
    from ..platform.auth import encrypt_secret

    from ..shared_state import store

    master = getattr(request.app.state, "master_db", None)
    purge_expired_otps(storage, master)

    if not store().allow(_otp_key("send", tenant_slug, user["id"]), limit=OTP_SENDS_PER_HOUR, window_seconds=3600):
        return render(
            request, "login.html", active="login", user=None,
            error="Too many codes were requested for this login. Use the last code you received, or try again in an hour.",
            username_value=str(user.get("username") or ""), next_url=next_url,
            demo_hint=False, centralized=centralized, status_code=429,
        )

    email_target, masked_target = _resolve_otp_email_target(storage, user)
    if email_target is None:
        return render(
            request,
            "login.html",
            active="login",
            user=None,
            error="Login OTP is required, but no email is configured for your account or approver.",
            username_value=str(user.get("username") or ""),
            next_url=next_url,
            demo_hint=False if centralized else _show_demo_hint(request, t_settings),
            centralized=centralized,
            status_code=403,
        )
    code = f"{secrets.randbelow(900000) + 100000}"
    code_hash = hashlib.sha256(f"{t_settings.secret_key}:{user['id']}:{code}".encode()).hexdigest()
    t_enc = encrypt_secret(t_settings, code)
    now_dt = datetime.now(timezone.utc)
    created_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_iso = (now_dt + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    storage.execute("DELETE FROM otp_codes WHERE user_id = ? AND used_at IS NULL", (user["id"],))
    storage.execute(
        "INSERT INTO otp_codes (user_id, code_hash, code_encrypted, target_email, created_at, expires_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user["id"], code_hash, t_enc, email_target, created_iso, exp_iso),
    )

    if master is not None:
        try:
            master.execute(
                "DELETE FROM platform_live_otps WHERE tenant_slug = ? AND user_id = ?",
                (tenant_slug or "", int(user["id"])),
            )
            master.execute(
                "INSERT INTO platform_live_otps "
                "(tenant_slug, org_name, user_id, username, role, target_email, code_encrypted, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tenant_slug or "",
                    org_name or tenant_slug or "",
                    int(user["id"]),
                    str(user["username"]),
                    str(user.get("role") or "employee"),
                    email_target,
                    "",  # the platform sees that a code is pending, never the code itself
                    created_iso,
                    exp_iso,
                ),
            )
        except Exception:
            logger.exception("failed to mirror live OTP to master_db")

    if email_target:
        recipients: list[str] = [email_target]
        role_l = str(user.get("role") or "").strip().lower()
        if role_l in ("hr", "sub_hr"):
            admin_rows = storage.query(
                "SELECT email FROM users WHERE role = 'admin' AND active = 1 AND COALESCE(email, '') != ''"
            )
            seen = {email_target.lower()}
            for ar in admin_rows:
                a_em = str(ar.get("email") or "").strip()
                if a_em and a_em.lower() not in seen:
                    seen.add(a_em.lower())
                    recipients.append(a_em)
        for rcpt in recipients:
            notify.queue_email(
                storage,
                to=rcpt,
                template="login_otp",
                settings=t_settings,
                category="login_otp",
                code=code,
                minutes=5,
                username=user["username"],
                role=user.get("role") or "employee",
                name=user.get("full_name") or user["username"],
            )

    safe_next = next_url if is_safe_redirect(next_url) else ""
    pending_tok = _sign_cookie_payload(
        base_settings.secret_key,
        {
            "uid": int(user["id"]),
            "next": safe_next,
            "target": masked_target,
            "tenant_slug": tenant_slug or "",
            "org_name": org_name or "",
            "centralized": bool(centralized),
            "exp": int(now_dt.timestamp()) + 300,
        },
    )
    resp = RedirectResponse("/login/otp", status_code=303)
    resp.set_cookie(
        "hrms_pending_otp",
        pending_tok,
        httponly=True,
        samesite="lax",
        secure=base_settings.secure_cookies,
        max_age=300,
    )
    return resp


def _no_store(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _active_session_redirect(request: Request) -> RedirectResponse | None:
    session = get_session(request)
    if session is None:
        return None
    resp = RedirectResponse(_home_for(session), status_code=303)
    resp.delete_cookie("hrms_pending_otp")
    resp.delete_cookie("hrms_pending_picker")
    return _no_store(resp)


@router.get("/login")
def login_page(request: Request, next: str | None = None):
    settings = get_settings_dep(request)
    base_settings = _base_settings(request)
    existing = _active_session_redirect(request)
    if existing is not None:
        return existing
    return render(
        request,
        "login.html",
        active="login",
        user=None,
        next_url=next or "",
        demo_hint=_show_demo_hint(request, settings),
        centralized=_is_centralized_login(request, base_settings),
    )


@router.post("/login")
def login_submit(
    request: Request,
    response: Response,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
):
    settings = get_settings_dep(request)
    base_settings = _base_settings(request)
    ip = get_client_ip(request)

    if _is_centralized_login(request, base_settings):
        from ..platform.login_directory import candidates as directory_candidates, identifiers_for_user, remember
        from ..tenant_resolver import tenant_access

        master = request.app.state.master_db
        pool = request.app.state.tenant_pool
        slugs = directory_candidates(master, base_settings, username)
        if not slugs:
            primary = master.get_primary_tenant()
            if primary:
                slugs = [primary["slug"]]

        tenants: list[dict] = []
        for slug in dict.fromkeys(slugs):
            t = master.get_tenant_by_slug(slug)
            if t is None or t.get("archived_at"):
                continue
            level, _code, _msg = tenant_access(t)
            if level != "blocked":
                tenants.append(t)

        matches: list[tuple[dict, Storage, Settings, dict]] = []
        locked = False
        if not tenants:
            auth.verify_password(password, "0" * 64, "0" * 32)
        for t in tenants:
            t_storage, t_settings = pool.get(t)
            if auth.login_locked(t_storage, username, ip):
                locked = True
                continue
            matched_user = authenticate(t_storage, username, password)
            if matched_user is None:
                auth.record_login_failure(t_storage, username, ip)
                t_storage.audit(actor=username[:40], action="login_failed", entity="user", ip=ip, detail="central")
                continue
            auth.clear_login_failures(t_storage, username)
            matched_user = dict(matched_user)
            remember(master, base_settings, t["slug"], [username, *identifiers_for_user(t_storage, matched_user)])
            matches.append((t, t_storage, t_settings, matched_user))

        if not matches:
            if locked:
                return render(
                    request, "login.html", active="login", user=None,
                    error="Too many failed sign-ins. Wait 10 minutes and try again, or reset your password.",
                    username_value=username, next_url=next,
                    demo_hint=False, centralized=True, status_code=429,
                )
            return render(
                request, "login.html", active="login", user=None,
                error="Incorrect username or password.",
                username_value=username, next_url=next,
                demo_hint=False, centralized=True, status_code=401,
            )

        if len(matches) > 1:
            from datetime import datetime, timezone

            safe_next = next if is_safe_redirect(next) else ""
            picker_matches = [
                {
                    "slug": t["slug"],
                    "org_name": t["org_name"],
                    "uid": int(u["id"]),
                    "role": str(u.get("role") or "employee"),
                    "domain": f"{t['slug']}.{base_settings.base_domain}",
                }
                for t, _ts, _tset, u in matches
            ]
            picker_tok = _sign_cookie_payload(
                base_settings.secret_key,
                {
                    "matches": picker_matches,
                    "next": safe_next,
                    "exp": int(datetime.now(timezone.utc).timestamp()) + 300,
                },
            )
            resp = render(
                request,
                "login_picker.html",
                active="login",
                user=None,
                organizations=picker_matches,
                username_value=username,
                error=None,
            )
            resp.set_cookie(
                "hrms_pending_picker",
                picker_tok,
                httponly=True,
                samesite="lax",
                secure=base_settings.secure_cookies,
                max_age=300,
            )
            return resp

        t, t_storage, t_settings, u = matches[0]
        if u.get("must_change_password"):
            link_token = auth.issue_password_link(t_storage, u["id"])
            t_storage.audit(actor=u["username"], action="password_change_required", entity="user", entity_id=u["id"])
            ws_url = _workspace_url_for_tenant(request, base_settings, t)
            return RedirectResponse(f"{ws_url}/set-password?token={link_token}", status_code=303)
        return _issue_login_otp_challenge(
            request,
            storage=t_storage,
            t_settings=t_settings,
            base_settings=base_settings,
            user=u,
            tenant_slug=t["slug"],
            org_name=t["org_name"],
            next_url=next,
            centralized=True,
        )

    storage = get_storage(request)
    if auth.login_locked(storage, username, ip):
        storage.audit(actor=username[:40], action="login_locked", entity="user", ip=ip)
        return render(
            request, "login.html", active="login", user=None,
            error="Too many failed sign-ins. Wait 10 minutes and try again, or reset your password.",
            username_value=username, next_url=next,
            demo_hint=_show_demo_hint(request, settings),
            status_code=429,
        )
    user = authenticate(storage, username, password)

    if user is None:
        auth.record_login_failure(storage, username, ip)
        storage.audit(
            actor=username[:40], action="login_failed", entity="user",
            ip=ip,
        )
        return render(
            request,
            "login.html",
            active="login",
            user=None,
            error="Incorrect username or password.",
            username_value=username,
            next_url=next,
            demo_hint=_show_demo_hint(request, settings),
            status_code=401,
        )

    auth.clear_login_failures(storage, username)
    _remember_sign_in(request, settings, storage, user, username)

    # Imported logins and temporary passwords must be replaced before first use.
    if user.get("must_change_password"):
        link_token = auth.issue_password_link(storage, user["id"])
        storage.audit(actor=user["username"], action="password_change_required", entity="user", entity_id=user["id"])
        return redirect(f"/set-password?token={link_token}",
                        ok="Welcome. Choose your own password to finish signing in.")
    # B20: Delete initial credentials upon successful HR login and purge legacy files
    if user["role"] == ROLE_HR:
        for fname in ("initial_credentials.txt", "employee_portal_logins.txt"):
            p = settings.data_dir / fname
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    # Login OTP gate (when global 2FA or per-user login_otp_mode is active)
    if login_otp_required(request, base_settings, user):
        tenant_obj = getattr(request.state, "tenant", None) or {}
        return _issue_login_otp_challenge(
            request,
            storage=storage,
            t_settings=settings,
            base_settings=base_settings,
            user=user,
            tenant_slug=getattr(request.state, "tenant_slug", None) or "",
            org_name=tenant_obj.get("org_name") or settings.org_name,
            next_url=next,
            centralized=False,
        )

    lifetime = auth.session_lifetime_seconds(settings, user.get("role"))
    user["tenant_slug"] = getattr(request.state, "tenant_slug", None)
    token, session = create_session_token(user, settings, lifetime_seconds=lifetime)
    storage.audit(
        actor=user["username"], action="login", entity="user", entity_id=user["id"],
        detail=user["role"], ip=get_client_ip(request),
    )

    if is_safe_redirect(next):
        target = next
    elif user["role"] == ROLE_KIOSK:
        target = "/kiosk"
    elif user["role"] == ROLE_EMPLOYEE:
        target = "/me"
    else:
        target = "/dashboard"

    redirect_response = RedirectResponse(target, status_code=303)
    set_session_cookie(redirect_response, token, settings, max_age=lifetime)
    return redirect_response


@router.post("/login/pick-tenant")
def login_pick_tenant(request: Request, tenant_slug: str = Form("")):
    existing = _active_session_redirect(request)
    if existing is not None:
        return existing
    base_settings = _base_settings(request)
    pending = _read_cookie_payload(base_settings.secret_key, request.cookies.get("hrms_pending_picker"))
    if not pending:
        return RedirectResponse("/login", status_code=303)
    chosen = next((m for m in pending.get("matches", []) if m.get("slug") == tenant_slug.strip().lower()), None)
    if chosen is None:
        return RedirectResponse("/login", status_code=303)

    master = getattr(request.app.state, "master_db", None)
    pool = getattr(request.app.state, "tenant_pool", None)
    if master is None or pool is None:
        return RedirectResponse("/login", status_code=303)
    t = master.get_tenant_by_slug(chosen["slug"])
    if t is None:
        return RedirectResponse("/login", status_code=303)
    t_storage, t_settings = pool.get(t)
    user_row = t_storage.query_one("SELECT * FROM users WHERE id = ? AND active = 1", (int(chosen["uid"]),))
    if user_row is None:
        return RedirectResponse("/login", status_code=303)
    user_dict = dict(user_row)
    if user_dict.get("must_change_password"):
        link_token = auth.issue_password_link(t_storage, user_dict["id"])
        ws_url = _workspace_url_for_tenant(request, base_settings, t)
        resp = RedirectResponse(f"{ws_url}/set-password?token={link_token}", status_code=303)
        resp.delete_cookie("hrms_pending_picker")
        return resp

    resp = _issue_login_otp_challenge(
        request,
        storage=t_storage,
        t_settings=t_settings,
        base_settings=base_settings,
        user=user_dict,
        tenant_slug=t["slug"],
        org_name=t["org_name"],
        next_url=pending.get("next") or "",
        centralized=True,
    )
    resp.delete_cookie("hrms_pending_picker")
    return resp


def _read_pending_otp(token: str | None, base_settings: Settings, request: Request | None = None) -> dict | None:
    data = _read_cookie_payload(base_settings.secret_key, token)
    if data is None:
        return None
    if request is not None and not data.get("centralized"):
        current_slug = getattr(request.state, "tenant_slug", None) or ""
        if str(data.get("tenant_slug") or "") != str(current_slug):
            return None
    return data


@router.get("/login/otp")
def login_otp_page(request: Request, resent: str = ""):
    existing = _active_session_redirect(request)
    if existing is not None:
        return existing
    base_settings = _base_settings(request)
    pending = _read_pending_otp(request.cookies.get("hrms_pending_otp"), base_settings, request)
    if not pending:
        return RedirectResponse("/login", status_code=303)
    return _no_store(
        render(
            request,
            "login_otp.html",
            active="login",
            user=None,
            masked_target=pending.get("target", "approver"),
            workspace_name=pending.get("org_name") or "",
            resent=(resent == "1"),
            error=None,
        )
    )


@router.post("/login/otp/resend")
def login_otp_resend(request: Request):
    existing = _active_session_redirect(request)
    if existing is not None:
        return existing
    base_settings = _base_settings(request)
    pending = _read_pending_otp(request.cookies.get("hrms_pending_otp"), base_settings, request)
    if not pending:
        return RedirectResponse("/login", status_code=303)

    master = getattr(request.app.state, "master_db", None)
    pool = getattr(request.app.state, "tenant_pool", None)
    target_slug = str(pending.get("tenant_slug") or "")
    target_tenant = None
    if pending.get("centralized") and master is not None and pool is not None and target_slug:
        target_tenant = master.get_tenant_by_slug(target_slug)
        if target_tenant is None:
            return RedirectResponse("/login", status_code=303)
        storage, t_settings = pool.get(target_tenant)
        org_name = target_tenant.get("org_name") or pending.get("org_name") or ""
    else:
        storage = get_storage(request)
        t_settings = get_settings_dep(request)
        org_name = pending.get("org_name") or t_settings.org_name

    user_row = storage.query_one("SELECT * FROM users WHERE id = ? AND active = 1", (int(pending["uid"]),))
    if user_row is None:
        return RedirectResponse("/login", status_code=303)
    from ..shared_state import store

    if not store().allow(_otp_key("resend", target_slug, user_row["id"]), limit=1, window_seconds=OTP_RESEND_SECONDS):
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            workspace_name=pending.get("org_name") or "",
            error="A new code was just sent. Please wait a minute before asking for another.",
            status_code=429,
        )
    resp = _issue_login_otp_challenge(
        request,
        storage=storage,
        t_settings=t_settings,
        base_settings=base_settings,
        user=dict(user_row),
        tenant_slug=target_slug,
        org_name=org_name,
        next_url=pending.get("next") or "",
        centralized=bool(pending.get("centralized")),
    )
    if isinstance(resp, RedirectResponse):
        resp.headers["location"] = "/login/otp?resent=1"
    return resp


@router.post("/login/otp")
def login_otp_verify(request: Request, code: str = Form("")):
    import hashlib, hmac
    from datetime import datetime, timezone
    from ..platform.auth import create_mobile_handoff_token

    existing = _active_session_redirect(request)
    if existing is not None:
        return existing
    base_settings = _base_settings(request)
    pending = _read_pending_otp(request.cookies.get("hrms_pending_otp"), base_settings, request)
    if not pending:
        return RedirectResponse("/login", status_code=303)

    master = getattr(request.app.state, "master_db", None)
    pool = getattr(request.app.state, "tenant_pool", None)
    target_slug = str(pending.get("tenant_slug") or "")
    target_tenant = None
    if pending.get("centralized") and master is not None and pool is not None and target_slug:
        target_tenant = master.get_tenant_by_slug(target_slug)
        if target_tenant is None:
            return RedirectResponse("/login", status_code=303)
        storage, t_settings = pool.get(target_tenant)
    else:
        storage = get_storage(request)
        t_settings = get_settings_dep(request)

    purge_expired_otps(storage, master)

    uid = int(pending["uid"])
    from ..shared_state import store

    if not store().allow(_otp_key("guess", target_slug, uid), limit=OTP_GUESSES, window_seconds=OTP_GUESS_WINDOW):
        storage.audit(actor="unknown", action="login_otp_locked", entity="user", entity_id=uid,
                      ip=get_client_ip(request))
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            workspace_name=pending.get("org_name") or "",
            error="Too many wrong codes. Wait 15 minutes, then sign in again.",
            status_code=429,
        )
    row = storage.query_one(
        "SELECT * FROM otp_codes WHERE user_id = ? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if row is None or row["expires_at"] < now_iso or int(row["attempts"] or 0) >= 5:
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            workspace_name=pending.get("org_name") or "",
            error="OTP expired or maximum attempts exceeded. Please log in again.",
            status_code=401,
        )

    candidate = hashlib.sha256(f"{t_settings.secret_key}:{uid}:{code.strip()}".encode()).hexdigest()
    if not hmac.compare_digest(candidate, row["code_hash"]):
        storage.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            workspace_name=pending.get("org_name") or "",
            error="Incorrect OTP code.",
            status_code=401,
        )

    storage.execute("DELETE FROM otp_codes WHERE id = ?", (row["id"],))
    _clear_otp_limits(target_slug, uid)
    if master is not None:
        try:
            master.execute("DELETE FROM platform_live_otps WHERE tenant_slug = ? AND user_id = ?", (target_slug, uid))
        except Exception:
            pass

    user_row = storage.query_one("SELECT * FROM users WHERE id = ? AND active = 1", (uid,))
    if user_row is None:
        return RedirectResponse("/login", status_code=303)
    user_dict = dict(user_row)
    current_slug = getattr(request.state, "tenant_slug", None) or ""
    if pending.get("centralized") and target_tenant is not None and target_slug != current_slug:
        tok = create_mobile_handoff_token(
            base_settings,
            target_slug,
            int(user_dict["id"]),
            session_version=int(user_dict.get("session_version") or 0),
            otp_verified=True,
            next_url=pending.get("next") or "",
        )
        ws_url = _workspace_url_for_tenant(request, base_settings, target_tenant)
        resp = RedirectResponse(f"{ws_url}/auth/handoff?token={tok}", status_code=303)
        resp.delete_cookie("hrms_pending_otp")
        return resp

    user_dict["tenant_slug"] = current_slug or target_slug or None
    lifetime = _session_lifetime(t_settings, (user_dict.get("role") or "").lower())
    token, session = create_session_token(user_dict, t_settings, lifetime_seconds=lifetime)
    next_target = pending.get("next")
    target = next_target if is_safe_redirect(next_target) else _home_for(session)
    resp = RedirectResponse(target, status_code=303)
    resp.delete_cookie("hrms_pending_otp")
    set_session_cookie(resp, token, t_settings, max_age=lifetime)
    return resp


@router.get("/auth/support-login")
def support_login(request: Request, token: str = ""):
    """Audited 1-click Platform Support Login into a tenant."""
    from ..platform.auth import verify_support_token

    settings = get_settings_dep(request)
    storage = get_storage(request)
    slug = getattr(request.state, "tenant_slug", None) or ""
    claims = verify_support_token(settings, token, slug)
    if claims is None:
        raise HTTPException(status_code=403, detail="Invalid or expired platform support token.")
    access = storage.get_setting("support_access", "full")
    if access == "off":
        storage.audit(actor=f"platform:{claims['admin']}", action="SUPPORT_LOGIN_REFUSED", entity="user",
                      detail="support access is turned off", ip=get_client_ip(request))
        raise HTTPException(status_code=403, detail="This organisation has turned off platform support access.")

    admin_row = storage.query_one(
        "SELECT * FROM users WHERE role IN ('admin', 'hr') AND active = 1 ORDER BY id ASC LIMIT 1"
    )
    if admin_row is None:
        raise HTTPException(status_code=404, detail="No active admin login found for this organisation.")

    admin_user = dict(admin_row)
    admin_user["tenant_slug"] = slug
    admin_user["support_mode"] = True
    admin_user["support_admin"] = claims["admin"]
    session_token, _ = create_session_token(admin_user, settings, lifetime_seconds=900)
    storage.audit(
        actor=f"platform:{claims['admin']}",
        action="SUPPORT_LOGIN",
        entity="user",
        entity_id=admin_user["id"],
        detail=f"support sign-in by {claims['admin']} as {admin_user['username']} ({access.replace('_', '-')})",
        ip=get_client_ip(request),
    )
    # Tell the organisation's admins every time support signs in.
    from .. import notify as notify_mod

    for adm in storage.query("SELECT email FROM users WHERE role IN ('admin', 'hr') AND active = 1 AND email IS NOT NULL"):
        if adm.get("email"):
            notify_mod.queue(
                storage, channel="email", recipient=adm["email"],
                subject="Fakhri HRMS support signed in to your workspace",
                body=(f"<p>{html_escape(claims['admin'])} from Fakhri HRMS support signed in to your workspace "
                      f"({'read-only' if access == 'read_only' else 'full access'}) for up to 15 minutes. "
                      "Every action is recorded in your audit log. You can change or turn off support access "
                      "in Settings.</p>"),
                category="support_login",
            )
    resp = RedirectResponse("/dashboard", status_code=303)
    set_session_cookie(resp, session_token, settings, max_age=900)
    return resp


def _remember_sign_in(request: Request, settings: Settings, storage: Storage, user: dict, typed: str) -> None:
    """Index this sign-in in the platform directory so the mobile app can find the workspace."""
    if not getattr(settings, "saas_mode", False):
        return
    master = getattr(request.app.state, "master_db", None)
    slug = getattr(request.state, "tenant_slug", None)
    if master is None or not slug:
        return
    from ..platform.login_directory import identifiers_for_user, remember

    remember(master, settings, slug, [typed, *identifiers_for_user(storage, dict(user))])


def _session_lifetime(settings: Settings, role: str) -> int:
    return auth.session_lifetime_seconds(settings, role)


def _mobile_handoff(request: Request, token: str):
    """Exchange a single-use mobile handoff token for a normal session cookie."""
    from ..db import utcnow_iso
    from ..platform.auth import verify_mobile_handoff_token

    settings = get_settings_dep(request)
    storage = get_storage(request)
    slug = getattr(request.state, "tenant_slug", None) or ""
    claims = verify_mobile_handoff_token(settings, token, slug)
    if claims is None:
        return RedirectResponse("/login", status_code=303)

    user_row = storage.query_one(
        "SELECT * FROM users WHERE id = ? AND active = 1",
        (int(claims["uid"]),),
    )
    # A password change, deactivation or role change since the token was issued voids it.
    if user_row is None or int(user_row.get("session_version") or 0) != int(claims.get("sv") or 0):
        return RedirectResponse("/login", status_code=303)
    # Login OTP is never skipped unless the handoff token itself proves OTP was just verified.
    if not claims.get("ov") and login_otp_required(request, _base_settings(request), user_row):
        return RedirectResponse("/login", status_code=303)
    if user_row.get("must_change_password"):
        link_token = auth.issue_password_link(storage, user_row["id"])
        return redirect(f"/set-password?token={link_token}",
                        ok="Welcome. Choose your own password to finish signing in.")

    user_dict = dict(user_row)
    user_dict["tenant_slug"] = slug
    role = (user_dict.get("role") or "").lower()
    lifetime = _session_lifetime(settings, role)
    session_token, _ = create_session_token(user_dict, settings, lifetime_seconds=lifetime)
    storage.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (utcnow_iso(), user_dict["id"]))
    storage.audit(
        actor=user_dict["username"],
        action="MOBILE_HANDOFF_LOGIN",
        entity="user",
        entity_id=user_dict["id"],
        ip=get_client_ip(request),
    )
    next_url = str(claims.get("next") or "")
    target = next_url if is_safe_redirect(next_url) else _home_for_role(role)
    resp = RedirectResponse(target, status_code=303)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    set_session_cookie(resp, session_token, settings, max_age=lifetime)
    return resp


def _home_for_role(role: str) -> str:
    return "/kiosk" if role == ROLE_KIOSK else ("/me" if role == "employee" else "/dashboard")


@router.post("/auth/handoff")
def mobile_handoff_login_post(request: Request, token: str = Form("")):
    """Preferred handoff: the token travels in the request body, never in URLs or logs."""
    return _mobile_handoff(request, token)


@router.get("/auth/handoff")
def mobile_handoff_login(request: Request, token: str = ""):
    """Compatibility handoff for older app builds (token is single-use and valid 60 s)."""
    return _mobile_handoff(request, token)


@router.post("/logout")
def logout(request: Request, csrf: str = Form("", alias="_csrf")):
    session = get_session(request)
    storage = get_storage(request)
    settings = get_settings_dep(request)
    if session:
        verify_form_csrf(session, csrf)
        storage.audit(actor=session.username, action="logout", entity="user", entity_id=session.id)
        auth.revoke_token(request.cookies.get(settings.session_cookie), session.exp)
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response, settings)
    return _no_store(response)


def _home_for(session) -> str:
    if session.is_kiosk:
        return "/kiosk"
    if session.is_employee:
        return "/me"
    return "/dashboard"


@router.get("/")
def root(request: Request):
    session = get_session(request)
    if session is None:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(_home_for(session), status_code=303)


@router.get("/offline")
def offline(request: Request):
    return render(request, "offline.html", active="", user=get_session(request))


# ---------------------------------------------------- face recognition sign-in
from ..entitlements import require_module


@router.get("/api/auth/face-available", dependencies=[Depends(require_module("biometric_kiosk"))])
def face_available(face: FaceService = Depends(get_face), storage=Depends(get_storage)):
    """Check if the face recognition service is healthy and available for login."""
    if storage.get_setting("face_login", "on") == "off":
        return {"available": False, "detail": "turned off"}
    try:
        health = face.health()
        return {"available": bool(health.get("ok")), "detail": health.get("detail", "")}
    except Exception:
        return {"available": False, "detail": "unavailable"}


@router.post("/api/auth/face-login", dependencies=[Depends(require_module("biometric_kiosk"))])
async def face_login(request: Request):
    """Sign in with an enrolled face. Reads the upload here; everything else runs in a worker thread."""
    from ..shared_state import store

    ip = get_client_ip(request)
    # Before any work: this route needs no login and each call costs an inference.
    if not await run_in_threadpool(
        store().allow, f"face_login:{ip or 'unknown'}", limit=FACE_LOGIN_PER_MINUTE, window_seconds=60
    ):
        return JSONResponse(
            {"ok": False, "detail": "Too many face scans. Please wait a minute or use your password."}, status_code=429
        )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > 12_500_000:
        return JSONResponse({"ok": False, "detail": "Image payload too large."}, status_code=413)
    is_json = "application/json" in request.headers.get("content-type", "")
    try:
        payload = await (request.json() if is_json else request.form())
    except Exception:
        return JSONResponse({"ok": False, "detail": "Invalid image payload."}, status_code=400)
    return await run_in_threadpool(
        _face_login, request, payload, is_json,
        get_storage(request), get_settings_dep(request), get_face(request),
    )


#: Face sign-in attempts allowed per address per minute (an office can share one address).
FACE_LOGIN_PER_MINUTE = 30


def _face_login(
    request: Request,
    payload,
    is_json: bool,
    storage: Storage,
    settings: Settings,
    face: FaceService,
):
    """Sign in an employee via facial recognition using their enrolled HRMS face."""
    ip = get_client_ip(request)
    # per device/IP: one person's failed scans must not lock face sign-in for everybody
    failure_key = f"face_login:{ip or 'unknown'}"

    # Rate limiting & lockout protection
    if auth.login_locked(storage, failure_key, ip):
        storage.audit(actor="unknown", action="login_locked", entity="user", ip=ip, detail="face_login_lockout")
        return JSONResponse(
            {"ok": False, "detail": "Too many failed sign-in attempts. Please wait 10 minutes or use your password."},
            status_code=429,
        )

    # Read image from JSON body or multipart form
    image_bytes = None
    next_url = ""
    if is_json:
        try:
            body = payload
            if isinstance(body, dict):
                next_url = str(body.get("next") or "")
                raw_image = body.get("image")
                if raw_image and isinstance(raw_image, str):
                    if "," in raw_image:
                        raw_image = raw_image.split(",", 1)[1]
                    if len(raw_image) > 12_000_000:
                        return JSONResponse({"ok": False, "detail": "Image payload too large."}, status_code=413)
                    image_bytes = base64.b64decode(raw_image)
        except Exception:
            return JSONResponse({"ok": False, "detail": "Invalid image payload."}, status_code=400)
    else:
        try:
            form = payload
            next_url = str(form.get("next") or "")
            file_upload = form.get("image")
            if file_upload and hasattr(file_upload, "file"):
                image_bytes = read_capped(file_upload.file)
        except Exception:
            return JSONResponse({"ok": False, "detail": "Could not read image upload."}, status_code=400)

    if not image_bytes:
        return JSONResponse(
            {"ok": False, "detail": "No image provided. Please allow camera access and look at the screen."},
            status_code=400,
        )

    if storage.get_setting("face_login", "on") == "off":
        return JSONResponse(
            {"ok": False, "detail": "Face sign-in is turned off here. Please use your password."}, status_code=403
        )

    # Face API inference
    try:
        identification = face.identify(image_bytes, checks=True)
    except FaceServiceUnavailable:
        return JSONResponse(
            {"ok": False, "detail": "Face service is temporarily unavailable. Please sign in with your password."},
            status_code=503,
        )
    except FaceServiceError as exc:
        return JSONResponse(
            {"ok": False, "detail": exc.message or "Could not process face scan. Please try again."},
            status_code=400,
        )

    # Probe validation: face detected?
    if (identification.faces_in_probe or 0) == 0:
        return JSONResponse(
            {"ok": False, "detail": "No face detected in the frame. Please look directly into the camera in good lighting."},
            status_code=400,
        )

    # Anti-spoofing / liveness check
    if identification.decision == "spoof" or identification.is_live is False:
        auth.record_login_failure(storage, failure_key, ip)
        storage.audit(
            actor="unknown",
            action="login_spoof_rejected",
            entity="user",
            detail=f"reason={identification.spoof_reason or 'spoof'} score={identification.liveness_score}",
            ip=ip,
        )
        return JSONResponse(
            {"ok": False, "detail": "Liveness check failed. Please face the camera directly in person."},
            status_code=400,
        )

    if storage.get_setting("face_login", "on") == "live_only" and identification.is_live is not True:
        return JSONResponse(
            {"ok": False, "detail": "We could not confirm a live person. Please sign in with your password."}, status_code=403
        )

    # Retry decision (e.g. blurry, poor lighting, etc.)
    if identification.decision == "retry":
        reasons = {
            "too_far": "Please move a bit closer to the camera.",
            "too_dark": "Too dark. Please move to a brighter area.",
            "too_bright": "Too bright. Avoid direct light behind you.",
            "too_blurry": "Image was blurry. Please hold steady.",
            "face_unclear": "Face was unclear. Look straight at the camera.",
            "multiple_faces": "Only one person should be in the camera frame.",
        }
        msg = reasons.get(identification.retry_reason, "Look straight at the camera and hold still.")
        return JSONResponse({"ok": False, "detail": msg}, status_code=400)

    # Match employee via resolve_face_match
    resolution = employees_service.resolve_face_match(storage, identification)
    if resolution.employee is None:
        auth.record_login_failure(storage, failure_key, ip)
        storage.audit(actor="unknown", action="login_face_unrecognised", entity="user", ip=ip)
        return JSONResponse(
            {"ok": False, "detail": "Face not recognised. Please ensure your face is registered in HRMS, or sign in with password."},
            status_code=401,
        )

    employee = resolution.employee
    # Verify employee status
    if employee.get("status") != "active":
        return JSONResponse(
            {"ok": False, "detail": "This employee account is inactive. Please contact HR."},
            status_code=403,
        )

    # Lookup or create employee's portal user account
    user = auth.get_user_for_employee(storage, employee["id"])
    if user is None:
        code = str(employee.get("code") or f"emp{employee['id']}").strip().lower()
        if auth.get_user_by_username(storage, code):
            code = f"emp{employee['id']}"
        user = auth.create_user(
            storage,
            username=code,
            password=auth.generate_password(),
            role=auth.ROLE_EMPLOYEE,
            display_name=employee.get("name") or code,
            employee_id=employee["id"],
        )

    if not user.get("active", 1):
        return JSONResponse(
            {"ok": False, "detail": "Your portal login is disabled. Please contact HR."},
            status_code=403,
        )

    auth.clear_login_failures(storage, failure_key)
    auth.clear_login_failures(storage, user["username"])

    # A face replaces the password, never the steps after it.
    if user.get("must_change_password"):
        link_token = auth.issue_password_link(storage, user["id"])
        return JSONResponse({"ok": True, "redirect": f"/set-password?token={link_token}",
                             "name": employee.get("name") or user.get("display_name")})
    base_settings = _base_settings(request)
    if login_otp_required(request, base_settings, user):
        tenant_obj = getattr(request.state, "tenant", None) or {}
        challenge = _issue_login_otp_challenge(
            request, storage=storage, t_settings=settings, base_settings=base_settings, user=user,
            tenant_slug=getattr(request.state, "tenant_slug", None) or "",
            org_name=tenant_obj.get("org_name") or settings.org_name, next_url=next_url, centralized=False,
        )
        if not isinstance(challenge, RedirectResponse):
            return JSONResponse(
                {"ok": False, "detail": "A code could not be sent for this login. Please sign in with your password."},
                status_code=challenge.status_code,
            )
        step = JSONResponse({"ok": True, "redirect": "/login/otp",
                             "name": employee.get("name") or user.get("display_name")})
        step.raw_headers.extend((k, v) for k, v in challenge.raw_headers if k.lower() == b"set-cookie")
        return step

    lifetime = auth.session_lifetime_seconds(settings, user.get("role"))
    user["tenant_slug"] = getattr(request.state, "tenant_slug", None)
    token, session = create_session_token(user, settings, lifetime_seconds=lifetime)

    storage.audit(
        actor=user["username"],
        action="login",
        entity="user",
        entity_id=user["id"],
        detail=f"{user['role']} via face recognition (similarity={resolution.similarity:.2f})",
        ip=ip,
    )

    target = next_url if is_safe_redirect(next_url) else _home_for(session)
    res = JSONResponse({
        "ok": True,
        "redirect": target,
        "name": employee.get("name") or user.get("display_name"),
    })
    set_session_cookie(res, token, settings, max_age=lifetime)
    return res

