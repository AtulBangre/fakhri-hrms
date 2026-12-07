"""Sign in / sign out for both the HR console and the gate kiosk."""

from __future__ import annotations

from html import escape as html_escape

import base64
import logging
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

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


@router.get("/login")
def login_page(request: Request, next: str | None = None):
    settings = get_settings_dep(request)
    storage = get_storage(request)
    session = get_session(request)
    if session is not None:
        return RedirectResponse(_home_for(session), status_code=303)
    return render(
        request,
        "login.html",
        active="login",
        user=None,
        next_url=next or "",
        demo_hint=_show_demo_hint(request, settings),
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
    storage = get_storage(request)
    ip = get_client_ip(request)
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

    # Staff Login OTP gate (when login_otp_mode is 'self' or 'approver')
    otp_mode = (user.get("login_otp_mode") or "off").strip().lower()
    if otp_mode in ("self", "approver"):
        import hashlib, hmac, json, secrets
        from datetime import datetime, timedelta, timezone
        from .. import notify
        from ..rbac import resolve_login_otp_recipient

        recipient = resolve_login_otp_recipient(storage, user)
        if recipient is None or not recipient.get("email"):
            return render(
                request,
                "login.html",
                active="login",
                user=None,
                error="Login OTP is required, but no email is configured for your account or approver.",
                username_value=username,
                next_url=next,
                demo_hint=_show_demo_hint(request, settings),
                status_code=403,
            )

        code = f"{secrets.randbelow(900000) + 100000}"
        code_hash = hashlib.sha256(f"{settings.secret_key}:{user['id']}:{code}".encode()).hexdigest()
        now_dt = datetime.now(timezone.utc)
        exp = (now_dt + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        storage.execute(
            "INSERT INTO otp_codes (user_id, code_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (user["id"], code_hash, now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), exp),
        )
        notify.queue(
            storage,
            channel="email",
            recipient=recipient["email"],
            subject=f"Login OTP for {user['username']}",
            body=f"Your 6-digit login verification code for {user['username']} is: {code} (valid 5 minutes).",
            category="login_otp",
            settings=settings,
        )
        safe_next = next if is_safe_redirect(next) else ""
        tenant_slug = getattr(request.state, "tenant_slug", None) or ""
        pending_payload = json.dumps(
            {
                "uid": user["id"],
                "next": safe_next,
                "target": recipient["email"],
                "tenant_slug": tenant_slug,
                "exp": int(now_dt.timestamp()) + 300,
            },
            separators=(",", ":"),
        )
        sig = hmac.new(settings.secret_key.encode("utf-8"), pending_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        pending_tok = base64.urlsafe_b64encode(pending_payload.encode("utf-8")).decode("ascii") + "." + sig
        resp = RedirectResponse("/login/otp", status_code=303)
        resp.set_cookie("hrms_pending_otp", pending_tok, httponly=True, samesite="lax", secure=settings.secure_cookies, max_age=300)
        return resp

    lifetime = settings.kiosk_session_days * 86400 if user["role"] == ROLE_KIOSK else settings.hr_session_hours * 3600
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


def _read_pending_otp(token: str | None, settings: Settings, request: Request | None = None) -> dict | None:
    import hashlib, hmac, json, time
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        raw = base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8")
        expected = hmac.new(settings.secret_key.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(raw)
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        if request is not None:
            current_slug = getattr(request.state, "tenant_slug", None) or ""
            if str(data.get("tenant_slug") or "") != str(current_slug):
                return None
        return data
    except Exception:
        return None


@router.get("/login/otp")
def login_otp_page(request: Request):
    settings = get_settings_dep(request)
    pending = _read_pending_otp(request.cookies.get("hrms_pending_otp"), settings, request)
    if not pending:
        return RedirectResponse("/login", status_code=303)
    return render(request, "login_otp.html", active="login", user=None, masked_target=pending.get("target", "approver"), error=None)


@router.post("/login/otp")
def login_otp_verify(request: Request, code: str = Form("")):
    import hashlib, hmac
    from datetime import datetime, timezone
    settings = get_settings_dep(request)
    storage = get_storage(request)
    pending = _read_pending_otp(request.cookies.get("hrms_pending_otp"), settings, request)
    if not pending:
        return RedirectResponse("/login", status_code=303)

    uid = int(pending["uid"])
    row = storage.query_one(
        "SELECT * FROM otp_codes WHERE user_id = ? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
        (uid,),
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if row is None or row["expires_at"] < now_iso or int(row["attempts"] or 0) >= 5:
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            error="OTP expired or maximum attempts exceeded. Please log in again.",
            status_code=401,
        )

    candidate = hashlib.sha256(f"{settings.secret_key}:{uid}:{code.strip()}".encode()).hexdigest()
    if not hmac.compare_digest(candidate, row["code_hash"]):
        storage.execute("UPDATE otp_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        return render(
            request, "login_otp.html", active="login", user=None,
            masked_target=pending.get("target", "approver"),
            error="Incorrect OTP code.",
            status_code=401,
        )

    storage.execute("UPDATE otp_codes SET used_at = ? WHERE id = ?", (now_iso, row["id"]))
    user_row = storage.query_one("SELECT * FROM users WHERE id = ? AND active = 1", (uid,))
    if user_row is None:
        return RedirectResponse("/login", status_code=303)
    user_dict = dict(user_row)
    user_dict["tenant_slug"] = getattr(request.state, "tenant_slug", None)
    lifetime = settings.hr_session_hours * 3600
    token, session = create_session_token(user_dict, settings, lifetime_seconds=lifetime)
    next_target = pending.get("next")
    target = next_target if is_safe_redirect(next_target) else _home_for(session)
    resp = RedirectResponse(target, status_code=303)
    resp.delete_cookie("hrms_pending_otp")
    set_session_cookie(resp, token, settings, max_age=lifetime)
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
    return settings.kiosk_session_days * 86400 if role == ROLE_KIOSK else settings.hr_session_hours * 3600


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
    # Login OTP is never skipped: such accounts finish signing in on the web login page.
    if (user_row.get("login_otp_mode") or "off").strip().lower() in ("self", "approver"):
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
    resp = RedirectResponse(_home_for_role(role), status_code=303)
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
    response = RedirectResponse("/login", status_code=303)
    clear_session_cookie(response, settings)
    # Pages are cached privately so Back works; on a shared computer the next person
    # must not be able to page back through them. "cache" leaves the kiosk's offline
    # queue (IndexedDB / Cache Storage) alone.
    response.headers["Clear-Site-Data"] = '"cache"'
    return response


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
def face_available(face: FaceService = Depends(get_face)):
    """Check if the face recognition service is healthy and available for login."""
    try:
        health = face.health()
        return {"available": bool(health.get("ok")), "detail": health.get("detail", "")}
    except Exception:
        return {"available": False, "detail": "unavailable"}


@router.post("/api/auth/face-login", dependencies=[Depends(require_module("biometric_kiosk"))])
async def face_login(
    request: Request,
    response: Response,
    storage: Storage = Depends(get_storage),
    settings: Settings = Depends(get_settings_dep),
    face: FaceService = Depends(get_face),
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
    content_type = request.headers.get("content-type", "")

    if "application/json" in content_type:
        try:
            body = await request.json()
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
            form = await request.form()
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

    # Successful login: clear failures & issue session cookie
    auth.clear_login_failures(storage, failure_key)
    auth.clear_login_failures(storage, user["username"])
    lifetime = settings.hr_session_hours * 3600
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

