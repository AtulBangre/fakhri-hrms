"""Settings, user accounts, holidays and the face-service health panel."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .. import auth, notify
from ..auth import (
    SessionUser,
    change_password,
    create_user,
    delete_user,
    list_users,
    require_hr,
    set_user_active,
    verify_form_csrf,
)
from ..config import SETTING_DEFS, setting_problem
from ..db import utcnow_iso
from ..deps import get_client_ip, get_face, get_settings_dep, get_storage, redirect, render, return_target
from ..forms import form_body
from ..rbac import has_full_access, in_dept_scope, require_full_access, require_manageable_login, why_cannot_manage_login
from ..entitlements import require_module
from ..face import FaceServiceUnavailable
from ..services import employees as employees_service
from ..services import orgtime

router = APIRouter(prefix="/settings", tags=["settings"])


#: Settings sections (ui-ux.md 9.3): each has its own address, and saving comes back to it.
#: (slug, label, icon, what it holds)
SETTINGS_SECTIONS = (
    ("organisation", "Organisation", "building", "Company name, currency, notice period"),
    ("attendance", "Attendance", "clock-edit", "Office hours, weekly offs, late rules"),
    ("leave", "Leave", "leave", "Quotas, carry forward, holidays"),
    ("payroll", "Payroll", "coins", "Pay days, statutory deductions, payslip delivery"),
    ("shifts", "Shifts", "clock", "Named shifts and the default shift"),
    ("logins", "Logins", "key", "HR, staff and kiosk logins"),
    ("permissions", "Permissions", "shield", "What each staff login can see and do"),
    ("kiosk", "Kiosk & face", "scan", "Gate scanner, self-punch, face service"),
    ("messaging", "Messaging", "message", "Email and WhatsApp delivery"),
    ("integrations", "Integrations", "plug", "Cloud database mirror"),
    ("data", "Data & audit", "file", "Audit trail, backups, housekeeping"),
)
SECTION_SLUGS = {slug for slug, *_ in SETTINGS_SECTIONS}

#: Old ``/settings#anchor`` links and where that anchor lives now.
ANCHOR_SECTIONS = {
    "settings-form": "organisation", "logins": "logins", "add-login": "logins", "team": "permissions",
    "face": "kiosk", "email": "messaging", "whatsapp": "messaging", "supabase": "integrations",
    "shifts": "shifts", "holidays": "leave", "server-notes": "data", "audit": "data",
}


def _visible_sections(storage, settings, request: Request, user: SessionUser) -> list[tuple]:
    from ..entitlements import ALL_MODULES, effective_modules

    tenant = getattr(request.state, "tenant", None)
    mods = (effective_modules(tenant) if getattr(settings, "saas_mode", False) and tenant is not None
            else set(ALL_MODULES))
    hidden = set()
    if "biometric_kiosk" not in mods:
        hidden.add("kiosk")
    if getattr(settings, "saas_mode", False) or not has_full_access(storage, user):
        hidden.add("integrations")  # managed by the platform, or a copy of every salary: full access only
    return [s for s in SETTINGS_SECTIONS if s[0] not in hidden]


@router.get("")
def settings_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
):
    """``/settings``: the section list on phones; Organisation beside it on wider screens."""
    return _settings_section(request, user, storage, settings, face, "organisation", explicit=False)


@router.get("/otps")
def tenant_otps_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    from datetime import datetime, timezone
    from ..platform.auth import decrypt_secret

    if user.role == "staff" or user.support_mode:
        raise HTTPException(status_code=403, detail="Only HR and Admin can view pending login codes.")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    storage.execute("DELETE FROM otp_codes WHERE expires_at <= ? OR used_at IS NOT NULL", (now_iso,))
    rows = storage.query(
        """
        SELECT o.id, u.id AS user_id, e.department, o.code_encrypted, o.target_email, o.created_at, o.expires_at,
               u.username, u.role, COALESCE(e.name, u.username) AS full_name
        FROM otp_codes o
        JOIN users u ON u.id = o.user_id
        LEFT JOIN employees e ON e.id = u.employee_id
        WHERE o.used_at IS NULL AND o.expires_at > ?
        ORDER BY o.id DESC
        LIMIT 200
        """,
        (now_iso,),
    )
    otps = []
    for r in rows:
        if not in_dept_scope(storage, user, r["department"]):
            continue
        # Reading a code is as good as signing in, so office logins never show theirs here.
        code = None
        if r["role"] in ("employee", "kiosk") and r["code_encrypted"]:
            try:
                code = decrypt_secret(settings, r["code_encrypted"])
            except Exception:
                code = None
        if code:
            storage.audit(actor=user.username, action="login_code_viewed", entity="user",
                          entity_id=r["user_id"], ip=get_client_ip(request))
        otps.append(
            {
                "id": r["id"],
                "username": r["username"],
                "full_name": r["full_name"],
                "role": r["role"],
                "target_email": r["target_email"],
                "code": code,
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
            }
        )
    return render(request, "settings_otps.html", active="otps", user=user, otps=otps)


@router.get("/{section}")
def settings_section(
    request: Request,
    section: str,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
):
    sections = _visible_sections(storage, settings, request, user)
    if section not in {s[0] for s in sections}:
        raise HTTPException(status_code=404, detail="No such settings section.")
    return _settings_section(request, user, storage, settings, face, section, explicit=True)


def _settings_section(request, user, storage, settings, face, section: str, *, explicit: bool):
    health = face.health()
    collection = None
    if health.get("ok"):
        try:
            collection = face.collection_stats()
        except FaceServiceUnavailable as exc:
            collection = {"error": str(exc)}

    from ..services import sync_supabase
    supabase_worker = getattr(request.app.state, "supabase_sync", None)
    supabase_status = sync_supabase.get_sync_status(storage, settings, worker=supabase_worker)

    from ..rbac import PERMISSION_DEFS, get_user_rbac

    all_users = list_users(storage)
    users_rbac = {str(u["id"]): get_user_rbac(storage, u["id"]) for u in all_users}

    is_saas = bool(getattr(settings, "saas_mode", False))
    visible_defs = [
        d for d in SETTING_DEFS
        if d[0] not in MIRROR_SETTING_KEYS  # they have their own form, which never shows the saved password
        and not (is_saas and d[0] in LOCKED_SAAS_SETTING_KEYS)
    ]
    sections = _visible_sections(storage, settings, request, user)
    current = next(s for s in sections if s[0] == section) if section in {s[0] for s in sections} else sections[0]
    return render(
        request,
        "settings.html",
        active="settings",
        user=user,
        sections=sections,
        section=current[0],
        section_label=current[1],
        section_hint=current[3],
        explicit=explicit,
        anchor_sections=ANCHOR_SECTIONS,
        defs=visible_defs,
        saas_mode=is_saas,
        permission_defs=PERMISSION_DEFS,
        users_rbac=users_rbac,
        departments=[r["department"] for r in storage.query("SELECT DISTINCT department FROM employees WHERE department IS NOT NULL AND department != '' ORDER BY department")],
        values={k: v for k, v in storage.all_settings().items() if k != "supabase_db_url"},
        weekday_names=orgtime.WEEKDAY_NAMES,
        week_off_label=orgtime.week_off_label(storage),
        shifts=storage.query("SELECT * FROM shifts ORDER BY is_default DESC, name ASC"),
        users=list_users(storage),
        holidays=storage.query("SELECT * FROM holidays ORDER BY day"),
        health=health,
        collection=collection,
        employee_stats=employees_service.stats(storage),
        credentials_file="" if getattr(settings, "saas_mode", False) else str(settings.data_dir / auth.CREDENTIALS_FILE),
        faceapi_url=settings.faceapi_url,
        collection_name=settings.face_collection,
        whatsapp_info=notify.get_waha_session_info(settings),
        supabase_status=supabase_status,
    )


LOCKED_SAAS_SETTING_KEYS = frozenset(
    {
        "secret_key",
        "faceapi_key",
        "waha_api_key",
        "supabase_db_url",
        "supabase_sync_enabled",
        "supabase_sync_interval",
        "meta_access_token",
        "meta_phone_number_id",
        "meta_waba_id",
        "firebase_credentials",
    }
)


#: Where the mirror goes, and whether it runs: changing these can copy the database to someone else.
MIRROR_SETTING_KEYS = frozenset({"supabase_db_url", "supabase_sync_enabled", "supabase_sync_interval"})


def _refuse_admin_grant(storage, user: SessionUser, role: str) -> None:
    """Only an admin makes another admin. A workspace that has none yet may create its first."""
    if role == "admin" and user.role != "admin" and storage.query_one(
            "SELECT 1 AS ok FROM users WHERE role = 'admin' AND active = 1"):
        raise HTTPException(status_code=403, detail="Only an admin can give someone the Admin role.")


@router.post("/users/{user_id}/rbac")
def update_user_rbac(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    role: str = Form("staff"),
    permissions: list[str] = Form(default=[]),
    dept_scope: list[str] = Form(default=[]),
    login_otp_mode: str = Form("off"),
    login_otp_approver_id: str = Form(""),
):
    import json
    from ..rbac import ALL_PERMISSION_KEYS, user_has_permission

    verify_form_csrf(user, csrf)
    if not user_has_permission(storage, user, "settings.manage"):
        raise HTTPException(status_code=403, detail="Permission 'settings.manage' is required.")
    if role not in ("admin", "hr", "staff"):
        raise HTTPException(status_code=400, detail="Invalid staff role.")
    if user_id == user.id:
        raise HTTPException(status_code=403, detail="You cannot modify your own role or permissions.")
    if user.role == "staff" and role in ("admin", "hr"):
        raise HTTPException(status_code=403, detail="Staff users cannot grant Admin or HR roles.")
    _refuse_admin_grant(storage, user, role)
    require_manageable_login(storage, user, user_id)
    if login_otp_mode not in ("off", "self", "approver"):
        raise HTTPException(status_code=400, detail="Invalid OTP mode.")

    approver_id: int | None = None
    raw_approver = (login_otp_approver_id or "").strip()
    if raw_approver:
        if not raw_approver.isdigit():
            raise HTTPException(status_code=400, detail="Invalid OTP approver ID.")
        approver_id = int(raw_approver)

    clean_perms = ["*"] if role == "admin" else sorted(p for p in permissions if p in ALL_PERMISSION_KEYS)
    if user.is_limited:
        # Nobody can hand out access they do not hold themselves.
        from ..rbac import get_user_rbac, holds, user_dept_scope

        actor_perms = get_user_rbac(storage, user.id)["permissions"]
        mine = {d.strip().lower() for d in user_dept_scope(storage, user)}
        wanted = {d.strip().lower() for d in dept_scope if d and d.strip()}
        if mine and (not wanted or not wanted <= mine):
            raise HTTPException(status_code=403, detail="Choose departments from your own: you cannot grant access to others.")
        if "*" not in actor_perms:
            if role == "hr" and not clean_perms:  # an empty list on an HR login means full access
                raise HTTPException(status_code=403, detail="Choose the permissions this HR login should have.")
            beyond = sorted(p for p in clean_perms if not holds(actor_perms, p))
            if beyond:
                raise HTTPException(
                    status_code=403,
                    detail="You cannot grant permissions you do not have: " + ", ".join(beyond) + ".",
                )
    clean_depts = sorted({d.strip() for d in dept_scope if d and d.strip()})
    effective_approver = approver_id if login_otp_mode == "approver" else None
    storage.execute(
        """
        UPDATE users
        SET role = ?, permissions_json = ?, dept_scope_json = ?,
            login_otp_mode = ?, login_otp_approver_id = ?,
            session_version = session_version + 1
        WHERE id = ?
        """,
        (
            role,
            json.dumps(clean_perms),
            json.dumps(clean_depts),
            login_otp_mode,
            effective_approver,
            user_id,
        ),
    )
    storage.audit(actor=user.username, action="update_staff_rbac", entity="user", entity_id=user_id)
    return JSONResponse({
        "ok": True,
        "user_id": user_id,
        "role": role,
        "permissions": clean_perms,
        "dept_scope": clean_depts,
        "login_otp_mode": login_otp_mode,
        "login_otp_approver_id": effective_approver,
    })


@router.post("/value")
def save_value(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    key: str = Form(...),
    value: str = Form(""),
    value_multi: list[str] = Form([]),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/settings")
    key = key.strip()
    if getattr(settings, "saas_mode", False) and key in LOCKED_SAAS_SETTING_KEYS:
        raise HTTPException(status_code=403, detail="Platform-level infrastructure keys cannot be modified by tenants.")
    if key == "support_access" and user.support_mode:
        raise HTTPException(status_code=403, detail="Support cannot change its own access.")
    if key in MIRROR_SETTING_KEYS and not has_full_access(storage, user):
        raise HTTPException(status_code=403, detail="Only a company admin, or an HR login with full access, can change this.")
    kinds = {definition[0]: definition[3] for definition in SETTING_DEFS}
    if key not in kinds:
        return redirect(back, err=f"Unknown setting '{key}'.")
    if kinds[key] == "weekdays":
        # checkboxes: an unticked box is simply absent, so "none ticked" is valid
        value = ",".join(str(day) for day in sorted(orgtime.parse_weekdays(",".join(value_multi))))
    elif key == "saturday_off_weeks":
        weeks = sorted(w for w in orgtime.parse_weekdays(value) if 1 <= w <= 5)
        value = ",".join(str(week) for week in weeks)
    else:
        problem = setting_problem(key, value)
        if problem:
            return redirect(back, err=problem)
    storage.set_setting(key, value.strip())
    storage.audit(actor=user.username, action="update_setting", entity="settings", entity_id=key,
                  detail="(hidden)" if key == "supabase_db_url" else value.strip()[:120])
    return redirect(back, ok=f"Setting saved: {key}.")


@router.post("/values")
def save_values(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    form=Depends(form_body),
):
    """Save the whole rules form at once (only keys that actually changed)."""
    verify_form_csrf(user, str(form.get("_csrf") or ""))
    back = return_target(str(form.get("return_to") or ""), "/settings")
    current = storage.all_settings()
    pending: list[tuple[str, str]] = []
    may_mirror = has_full_access(storage, user)
    for key, default, _label, kind, _help in SETTING_DEFS:
        if getattr(settings, "saas_mode", False) and key in LOCKED_SAAS_SETTING_KEYS:
            continue
        if key == "support_access" and user.support_mode:
            continue
        if key in MIRROR_SETTING_KEYS and (not may_mirror or not str(form.get(key) or "").strip()):
            continue  # the page never shows the saved address, so an empty box means "unchanged"
        if kind == "weekdays":
            if not form.get(f"{key}__present"):
                continue
            value = ",".join(str(d) for d in sorted(orgtime.parse_weekdays(",".join(form.getlist(key)))))
        elif key in form:
            value = str(form.get(key) or "").strip()
            if key == "saturday_off_weeks":
                value = ",".join(str(w) for w in sorted(w for w in orgtime.parse_weekdays(value) if 1 <= w <= 5))
        else:
            continue
        if value != current.get(key, default):
            problem = setting_problem(key, value)  # only what changed, so an old odd value never blocks the form
            if problem:
                return redirect(back, err=f"{problem} Nothing was saved.")
            pending.append((key, value))
    for key, value in pending:
        storage.set_setting(key, value)
    changed = [key for key, _value in pending]
    if changed:
        # If shift timing or grace/half-day rules changed, keep the default shift in sync
        if any(k in changed for k in ("shift_start", "shift_end", "late_grace_minutes", "half_day_min_minutes")):
            default_shift = storage.query_one("SELECT id FROM shifts WHERE is_default = 1")
            if default_shift:
                updates = []
                params = []
                if "shift_start" in changed:
                    updates.append("start_time = ?")
                    params.append(storage.get_setting("shift_start", "09:30"))
                if "shift_end" in changed:
                    updates.append("end_time = ?")
                    params.append(storage.get_setting("shift_end", "18:30"))
                if "late_grace_minutes" in changed:
                    updates.append("grace_minutes = ?")
                    params.append(storage.get_int("late_grace_minutes", 15))
                if "half_day_min_minutes" in changed:
                    updates.append("half_day_minutes = ?")
                    params.append(storage.get_int("half_day_min_minutes", 240))
                if updates:
                    params.append(default_shift["id"])
                    storage.execute(f"UPDATE shifts SET {', '.join(updates)} WHERE id = ?", tuple(params))
        from ..services import recognition as recognition_service
        recognition_service.clear_cache(storage, settings)
        storage.audit(actor=user.username, action="update_settings", entity="settings",
                      detail=", ".join(changed)[:200])
        return redirect(back, ok=f"Saved {len(changed)} setting(s).")
    return redirect(back, ok="No changes to save.")


@router.post("/users")
def add_user(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form("hr"),
    display_name: str = Form(""),
    device_label: str = Form(""),
    email: str = Form(""),
):
    verify_form_csrf(user, csrf)
    if role not in (auth.ROLE_HR, auth.ROLE_ADMIN, auth.ROLE_STAFF, auth.ROLE_KIOSK):
        return redirect("/settings/logins#add-login", err="Role must be hr, admin, staff, or kiosk.")
    if user.role == "staff" and role in (auth.ROLE_ADMIN, auth.ROLE_HR):
        raise HTTPException(status_code=403, detail="Staff users cannot create Admin or HR accounts.")
    _refuse_admin_grant(storage, user, role)
    if role == auth.ROLE_HR and user.is_limited:
        from ..rbac import get_user_rbac

        if "*" not in get_user_rbac(storage, user.id)["permissions"]:
            raise HTTPException(status_code=403, detail="A new HR login has full access, so only a full-access login can create one.")
    tenant = getattr(request.state, "tenant", None)
    if role == auth.ROLE_KIOSK and tenant is not None and not tenant.get("is_primary"):
        active_kiosks = int((storage.query_one("SELECT COUNT(*) AS n FROM users WHERE role='kiosk' AND active=1") or {}).get("n") or 0)
        if active_kiosks >= int(tenant.get("max_kiosks") or 1):
            return redirect("/settings/logins#add-login", err=f"Kiosk quota reached ({active_kiosks}/{tenant.get('max_kiosks')}). Upgrade plan to add more kiosks.")
    if len(password) < 8:
        return redirect("/settings/logins#add-login", err="Password must be at least 8 characters.")
    if auth.get_user_by_username(storage, username):
        return redirect("/settings/logins#add-login", err=f"Username '{username}' already exists.")
    created = create_user(
        storage, username=username, password=password, role=role,
        display_name=display_name or username, device_label=device_label or None,
    )
    if role == auth.ROLE_STAFF:
        # Staff start with no access; permissions are granted explicitly in Staff Access.
        storage.execute("UPDATE users SET permissions_json = '[]' WHERE id = ?", (created["id"],))
    if email.strip():
        storage.execute("UPDATE users SET email = ? WHERE id = ?", (email.strip().lower(), created["id"]))
    storage.audit(actor=user.username, action="create_user", entity="user", entity_id=username, detail=role)
    if role == auth.ROLE_STAFF:
        return redirect("/settings/logins#logins", ok=f"Staff login created for '{username}'. "
                        "Now choose what they can access under Staff access & permissions.")
    return redirect("/settings/logins#logins", ok=f"{role.upper()} login created for '{username}'.")


@router.post("/users/{user_id}/password")
def reset_password(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    password: str = Form(...),
):
    verify_form_csrf(user, csrf)
    require_manageable_login(storage, user, user_id)
    if len(password) < 8:
        return redirect(f"/settings/logins#user-{user_id}", err="Password must be at least 8 characters.")
    change_password(storage, user_id, password)
    storage.audit(actor=user.username, action="reset_password", entity="user", entity_id=user_id)
    return redirect(f"/settings/logins#user-{user_id}", ok="Password updated.")


@router.post("/users/{user_id}/status")
def toggle_user(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    active: str = Form("1"),
):
    verify_form_csrf(user, csrf)
    target = storage.query_one("SELECT role, active FROM users WHERE id = ?", (user_id,))
    require_manageable_login(storage, user, user_id)
    if active == "1" and target and target["role"] == "kiosk" and not target["active"]:
        tenant = getattr(request.state, "tenant", None)
        if getattr(settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"):
            active_kiosks = int((storage.query_one("SELECT COUNT(*) AS n FROM users WHERE role = 'kiosk' AND active = 1") or {}).get("n") or 0)
            max_kiosks = int(tenant.get("max_kiosks") or 1)
            if active_kiosks >= max_kiosks:
                return redirect(f"/settings/logins#user-{user_id}", err=f"Kiosk quota reached ({active_kiosks}/{max_kiosks}). Upgrade your SaaS plan to re-enable.")
    if user_id == user.id and active != "1":
        return redirect(f"/settings/logins#user-{user_id}", err="You cannot disable your own account.")
    set_user_active(storage, user_id, active == "1")
    storage.audit(actor=user.username, action="set_user_active", entity="user", entity_id=user_id, detail=active)
    return redirect(f"/settings/logins#user-{user_id}", ok="User updated.")


@router.post("/users/{user_id}/email")
def set_email(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    email: str = Form(""),
):
    verify_form_csrf(user, csrf)
    require_manageable_login(storage, user, user_id)
    value = email.strip().lower()
    if value and ("@" not in value or "." not in value.split("@")[-1]):
        return redirect(f"/settings/logins#user-{user_id}", err="Enter a valid email address.")
    storage.execute("UPDATE users SET email = ? WHERE id = ?", (value or None, user_id))
    storage.audit(actor=user.username, action="set_user_email", entity="user", entity_id=user_id, detail=value)
    return redirect(f"/settings/logins#user-{user_id}", ok="Email saved." if value else "Email removed.")


@router.post("/users/{user_id}/signout")
def sign_out_everywhere(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    reason = why_cannot_manage_login(storage, user, user_id)
    if reason:
        return redirect(f"/settings/logins#user-{user_id}", err=reason)
    auth.revoke_sessions(storage, user_id)
    storage.audit(actor=user.username, action="revoke_sessions", entity="user", entity_id=user_id)
    if user_id == user.id:
        return redirect("/login", ok="Signed out on every device.")
    return redirect(f"/settings/logins#user-{user_id}", ok="That login was signed out on every device.")


@router.post("/users/{user_id}/delete")
def remove_user(
    request: Request,
    user_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    require_manageable_login(storage, user, user_id)
    if user_id == user.id:
        return redirect(f"/settings/logins#user-{user_id}", err="You cannot delete your own account.")
    delete_user(storage, user_id)
    storage.audit(actor=user.username, action="delete_user", entity="user", entity_id=user_id)
    return redirect("/settings/logins#logins", ok="Login deleted.")


@router.post("/shifts")
def create_shift(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    name: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    grace_minutes: int = Form(15),
    half_day_minutes: int = Form(240),
):
    verify_form_csrf(user, csrf)
    clean_name = name.strip()
    if not clean_name:
        return redirect("/settings/shifts#shifts", err="Shift name is required.")
    existing = storage.query_one("SELECT id FROM shifts WHERE lower(name) = lower(?)", (clean_name,))
    if existing:
        return redirect("/settings/shifts#shifts", err=f"Shift '{clean_name}' already exists.")
    now = utcnow_iso()
    storage.execute(
        "INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_minutes, overtime_min_minutes, is_default, created_at) "
        "VALUES (?, ?, ?, ?, ?, 60, 0, ?)",
        (clean_name, start_time.strip(), end_time.strip(), grace_minutes, half_day_minutes, now),
    )
    storage.audit(actor=user.username, action="create_shift", detail=f"Created shift '{clean_name}' ({start_time} - {end_time})")
    return redirect("/settings/shifts#shifts", ok=f"Shift '{clean_name}' created.")


@router.post("/shifts/{shift_id}/default")
def set_default_shift(
    request: Request,
    shift_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    shift = storage.query_one("SELECT * FROM shifts WHERE id = ?", (shift_id,))
    if not shift:
        return redirect("/settings/shifts#shifts", err="Shift not found.")
    with storage.transaction():
        storage.execute_tx("UPDATE shifts SET is_default = 0")
        storage.execute_tx("UPDATE shifts SET is_default = 1 WHERE id = ?", (shift_id,))
        # Keep app_settings in sync with the new default shift
        storage.set_setting("shift_start", shift["start_time"])
        storage.set_setting("shift_end", shift["end_time"])
        storage.set_setting("late_grace_minutes", str(shift["grace_minutes"]))
        storage.set_setting("half_day_min_minutes", str(shift["half_day_minutes"]))
    storage.audit(actor=user.username, action="set_default_shift", detail=f"Set shift '{shift['name']}' as default")
    return redirect(f"/settings/shifts#shift-{shift_id}", ok=f"Default shift set to '{shift['name']}' ({shift['start_time']} - {shift['end_time']}).")


@router.post("/shifts/{shift_id}/edit")
def edit_shift(
    request: Request,
    shift_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    name: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    grace_minutes: int = Form(15),
    half_day_minutes: int = Form(240),
):
    verify_form_csrf(user, csrf)
    shift = storage.query_one("SELECT * FROM shifts WHERE id = ?", (shift_id,))
    if not shift:
        return redirect("/settings/shifts#shifts", err="Shift not found.")
    clean_name = name.strip()
    if not clean_name:
        return redirect("/settings/shifts#shifts", err="Shift name is required.")
    existing = storage.query_one("SELECT id FROM shifts WHERE lower(name) = lower(?) AND id != ?", (clean_name, shift_id))
    if existing:
        return redirect("/settings/shifts#shifts", err=f"Another shift with name '{clean_name}' already exists.")

    storage.execute(
        "UPDATE shifts SET name = ?, start_time = ?, end_time = ?, grace_minutes = ?, half_day_minutes = ? WHERE id = ?",
        (clean_name, start_time.strip(), end_time.strip(), grace_minutes, half_day_minutes, shift_id),
    )
    if shift["is_default"]:
        storage.set_setting("shift_start", start_time.strip())
        storage.set_setting("shift_end", end_time.strip())
        storage.set_setting("late_grace_minutes", str(grace_minutes))
        storage.set_setting("half_day_min_minutes", str(half_day_minutes))

    storage.audit(actor=user.username, action="edit_shift", detail=f"Updated shift '{clean_name}' ({start_time} - {end_time})")
    return redirect(f"/settings/shifts#shift-{shift_id}", ok=f"Shift '{clean_name}' saved.")


@router.post("/shifts/{shift_id}/delete")
def delete_shift(
    request: Request,
    shift_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    shift = storage.query_one("SELECT * FROM shifts WHERE id = ?", (shift_id,))
    if not shift:
        return redirect("/settings/shifts#shifts", err="Shift not found.")
    if shift["is_default"]:
        return redirect("/settings/shifts#shifts", err="Cannot delete the default shift.")
    assigned = storage.scalar("SELECT COUNT(*) FROM employees WHERE shift_id = ?", (shift_id,))
    if assigned and assigned > 0:
        return redirect("/settings/shifts#shifts", err=f"Cannot delete: {assigned} employee(s) are assigned to '{shift['name']}'.")
    storage.execute("DELETE FROM shifts WHERE id = ?", (shift_id,))
    storage.audit(actor=user.username, action="delete_shift", detail=f"Deleted shift '{shift['name']}'")
    return redirect("/settings/shifts#shifts", ok=f"Shift '{shift['name']}' deleted.")


# --------------------------------------------------------------------- WhatsApp (WAHA) Gateway
@router.get("/whatsapp/status", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_status(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
):
    info = notify.get_waha_session_info(settings)
    return JSONResponse(info)


@router.get("/whatsapp/qr", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_qr(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
):
    png_bytes = notify.get_waha_qr_image(settings)
    if png_bytes:
        return Response(content=png_bytes, media_type="image/png")
    return Response(status_code=204)


@router.post("/whatsapp/start", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_start(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    res = notify.start_or_restart_waha(settings)
    if res.get("ok"):
        return redirect("/settings/messaging#whatsapp", ok="WhatsApp session started. Scan the QR code with the phone that will send messages.")
    return redirect("/settings/messaging#whatsapp", err=f"Failed to start WhatsApp: {res.get('error')}")


@router.post("/whatsapp/pair-code", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_pair_code(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    phone: str = Form(...),
):
    verify_form_csrf(user, csrf)
    res = notify.request_waha_pairing_code(settings, phone)
    if res.get("ok"):
        return JSONResponse({"ok": True, "code": res.get("code"), "phone": res.get("phone")})
    return JSONResponse({"ok": False, "error": res.get("error") or "Failed to generate pairing code"}, status_code=400)


@router.post("/whatsapp/logout", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_logout(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    notify.logout_waha(settings)
    return redirect("/settings/messaging#whatsapp", ok="WhatsApp disconnected.")


@router.post("/whatsapp/test", dependencies=[Depends(require_module("omnichannel_apk"))])
def whatsapp_test(
    user: SessionUser = Depends(require_hr),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    phone: str = Form(...),
    message: str = Form(""),
):
    verify_form_csrf(user, csrf)
    try:
        res = notify.send_test_whatsapp(settings, phone, message)
    except ValueError as exc:
        return redirect("/settings/messaging#whatsapp", err=f"Failed to send test message: {exc}")
    if res.get("ok"):
        return redirect("/settings/messaging#whatsapp", ok=f"Test message sent to {phone}.")
    return redirect("/settings/messaging#whatsapp", err=f"Failed to send test message: {res.get('error')}")


@router.post("/supabase/config")
def save_supabase_config(
    request: Request,
    user: SessionUser = Depends(require_full_access),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    enabled: str = Form("0"),
    db_url: str = Form(""),
    interval: str = Form("60"),
):
    verify_form_csrf(user, csrf)
    settings = get_settings_dep(request)
    if getattr(settings, "saas_mode", False):
        raise HTTPException(status_code=403, detail="Cloud sync configuration is managed by Platform Owner.")
    is_enabled = "1" if enabled in ("1", "true", "on", "yes") else "0"
    storage.set_setting("supabase_sync_enabled", is_enabled)
    if db_url.strip():
        storage.set_setting("supabase_db_url", db_url.strip())
    try:
        sec = max(15, int(interval.strip()))
        storage.set_setting("supabase_sync_interval", str(sec))
    except ValueError:
        pass

    worker = getattr(request.app.state, "supabase_sync", None)
    if worker:
        if is_enabled == "1":
            worker.start()
            worker.trigger()
        else:
            worker.stop()

    return redirect("/settings/integrations#supabase", ok="Supabase cloud sync settings saved.")


@router.post("/supabase/test")
def test_supabase_endpoint(
    user: SessionUser = Depends(require_full_access),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    db_url: str = Form(""),
):
    from ..services import sync_supabase

    verify_form_csrf(user, csrf)
    if getattr(settings, "saas_mode", False):
        raise HTTPException(status_code=403, detail="Cloud sync configuration is managed by Platform Owner.")
    target_url = db_url.strip() or storage.get_setting("supabase_db_url", settings.supabase_db_url)
    if not target_url:
        return redirect("/settings/integrations#supabase", err="Enter the Supabase PostgreSQL database URL (it starts with postgresql://) before testing.")

    ok, message = sync_supabase.test_connection(target_url)
    if ok:
        return redirect("/settings/integrations#supabase", ok=message)
    return redirect("/settings/integrations#supabase", err=message)


@router.post("/supabase/sync")
def manual_supabase_sync(
    request: Request,
    user: SessionUser = Depends(require_full_access),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    from ..services import sync_supabase

    verify_form_csrf(user, csrf)
    if getattr(settings, "saas_mode", False):
        raise HTTPException(status_code=403, detail="Cloud sync configuration is managed by Platform Owner.")
    ok, msg, stats = sync_supabase.sync_database(storage, settings, force=True)
    worker = getattr(request.app.state, "supabase_sync", None)
    if worker:
        if ok:
            worker._last_synced = time.time()
            worker._last_error = None
            worker._last_stats = stats
        else:
            worker._last_error = msg

    if ok:
        total_rows = sum(stats.values())
        return redirect("/settings/integrations#supabase", ok=f"Cloud sync finished: {total_rows} rows copied across {len(stats)} tables.")
    return redirect("/settings/integrations#supabase", err=msg)


@router.post("/housekeeping/run")
def manual_housekeeping(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    from ..auth import verify_form_csrf
    from ..services import alerts, orgtime

    verify_form_csrf(user, csrf)
    today = orgtime.today(settings)
    purged = alerts._housekeeping(storage, today)
    msg = (
        f"Housekeeping complete: Purged {purged.get('notifications', 0)} notifications (>30d), "
        f"{purged.get('password_tokens', 0) + purged.get('otp_codes', 0)} expired tokens, "
        f"{purged.get('punch_photos', 0)} gate photos (>180d)."
    )
    return redirect("/settings/data#server-notes", ok=msg)



