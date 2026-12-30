"""Atomic new-tenant provisioning and trial-lead approval."""

from __future__ import annotations

import io
import os
import re
import secrets
import shutil
import sqlite3
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from ..auth import generate_password, hash_password
from ..config import Settings
from ..db import Storage, utcnow_iso
from .master_db import MasterStorage
from .onboarding_excel import OnboardingPayload

MAX_LOGO_BYTES = 2 * 1024 * 1024
_ALLOWED_LOGO_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
RESERVED_SLUGS = frozenset({
    "platform", "www", "api", "static", "admin", "root", "demo-reserved", "app", "apps", "mail", "email",
    "smtp", "imap", "pop", "ns1", "ns2", "dns", "status", "docs", "help", "support", "billing", "pay",
    "payments", "cdn", "assets", "media", "files", "face", "faceapi", "login", "auth", "sso", "account",
    "accounts", "dashboard", "blog", "dev", "test", "staging", "internal", "system", "hrms", "fakhri-support",
})


def validate_slug(slug: str) -> str:
    clean = slug.strip().lower()
    if clean in RESERVED_SLUGS or not SLUG_RE.match(clean):
        raise ValueError("Slug must be 3-32 lowercase alphanumeric/hyphen characters and not reserved.")
    return clean


def validate_and_reencode_logo(raw_bytes: bytes) -> tuple[bytes, str]:
    """Verify logo image via Pillow, cap at 2 MB, and re-encode cleanly to strip unsafe metadata."""
    if not raw_bytes:
        raise ValueError("Uploaded logo file is empty.")
    if len(raw_bytes) > MAX_LOGO_BYTES:
        raise ValueError("Organization logo must be 2 MB or smaller.")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            fmt = (img.format or "").upper()
            if fmt not in _ALLOWED_LOGO_FORMATS:
                raise ValueError("Logo must be PNG, JPEG, or WebP.")
            img.load()
            if max(img.size) > 1024:
                img.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            save_img = img.convert("RGB") if fmt == "JPEG" and img.mode not in ("RGB", "L") else img
            save_img.save(out, format=fmt)
            return out.getvalue(), _ALLOWED_LOGO_FORMATS[fmt]
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("Invalid image file for Organization Logo.") from exc


def _apply_onboarding_to_storage(
    storage: Storage,
    uploads_dir: Path,
    *,
    settings_map: dict[str, str],
    shifts: list[dict[str, Any]],
    holidays: list[tuple[str, str]],
    employees: list[dict[str, Any]],
    logo_data: tuple[bytes, str] | None,
    max_employees: int | None,
    confirm_admin_rows: bool = True,
) -> dict[str, Any]:
    """Apply settings, shifts, holidays, logo, and bulk employees into tenant DB.

    All-or-nothing: every check runs before the first write, and the writes happen in
    one transaction, so a bad row never leaves the organisation half configured.
    """
    if employees:
        existing_codes_pre = {str(r["code"]).lower() for r in storage.query("SELECT code FROM employees")}
        for emp in employees:
            if emp["code"].lower() in existing_codes_pre:
                raise ValueError(f"Employee code '{emp['code']}' already exists in this organization.")
        admin_rows = [e["code"] for e in employees
                      if e.get("create_portal_login") and (e.get("portal_role") or "") in ("hr", "admin")]
        if admin_rows and not confirm_admin_rows:
            raise ValueError(
                f"The sheet creates {len(admin_rows)} HR/Admin login(s) ({', '.join(admin_rows[:5])}). "
                "Tick 'I confirm the HR/Admin logins in this sheet' to continue."
            )
    with storage.transaction():
        return _apply_onboarding_tx(
            storage, uploads_dir, settings_map=settings_map, shifts=shifts, holidays=holidays,
            employees=employees, logo_data=logo_data, max_employees=max_employees,
        )


def _apply_onboarding_tx(
    storage: Storage,
    uploads_dir: Path,
    *,
    settings_map: dict[str, str],
    shifts: list[dict[str, Any]],
    holidays: list[tuple[str, str]],
    employees: list[dict[str, Any]],
    logo_data: tuple[bytes, str] | None,
    max_employees: int | None,
) -> dict[str, Any]:
    if max_employees and max_employees > 0 and employees:
        row = storage.query_one("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'")
        existing_active = int(row["n"] if row else 0)
        incoming_active = sum(1 for e in employees if e.get("status", "active") == "active")
        if existing_active + incoming_active > max_employees:
            raise ValueError(
                f"Plan limit exceeded: {existing_active} existing + {incoming_active} new active employees "
                f"exceeds plan cap of {max_employees}."
            )

    now = utcnow_iso()
    settings_applied = 0
    for k, v in settings_map.items():
        if v == "" and k != "week_off_days":
            continue
        storage.set_setting(k, v)
        settings_applied += 1

    shift_specs = list(shifts)
    if not shift_specs and settings_map.get("shift_start") and settings_map.get("shift_end"):
        shift_specs.append(
            {
                "name": "General Shift",
                "start_time": settings_map["shift_start"],
                "end_time": settings_map["shift_end"],
                "grace_minutes": int(settings_map.get("late_grace_minutes") or 15),
                "half_day_minutes": int(settings_map.get("half_day_min_minutes") or 240),
                "is_default": 1,
            }
        )

    for sh in shift_specs:
        if sh.get("is_default"):
            storage.execute("UPDATE shifts SET is_default = 0")
        existing_shift = storage.query_one("SELECT id FROM shifts WHERE lower(name) = lower(?)", (sh["name"],))
        if existing_shift is None:
            storage.execute(
                """
                INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_minutes, is_default, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sh["name"],
                    sh["start_time"],
                    sh["end_time"],
                    sh["grace_minutes"],
                    sh["half_day_minutes"],
                    sh["is_default"],
                    now,
                ),
            )
        else:
            storage.execute(
                """
                UPDATE shifts SET start_time = ?, end_time = ?, grace_minutes = ?, half_day_minutes = ?, is_default = ?
                WHERE id = ?
                """,
                (
                    sh["start_time"],
                    sh["end_time"],
                    sh["grace_minutes"],
                    sh["half_day_minutes"],
                    sh["is_default"],
                    existing_shift["id"],
                ),
            )

    shift_id_by_name = {
        str(r["name"]).strip().lower(): int(r["id"])
        for r in storage.query("SELECT id, name FROM shifts")
    }

    holidays_added = 0
    for day_str, h_name in holidays:
        cur = storage.execute(
            "INSERT OR IGNORE INTO holidays (day, name, created_at) VALUES (?, ?, ?)",
            (day_str, h_name, now),
        )
        if cur.rowcount:
            holidays_added += 1

    logo_saved = False
    if logo_data is not None:
        logo_bytes, ext = logo_data
        branding_dir = uploads_dir / "branding"
        branding_dir.mkdir(parents=True, exist_ok=True)
        logo_fname = f"org_logo{ext}"
        (branding_dir / logo_fname).write_bytes(logo_bytes)
        storage.set_setting("org_logo_filename", logo_fname)
        storage.execute(
            "UPDATE payslip_templates SET logo_filename = ?, show_logo = 1 WHERE is_default = 1 AND (logo_filename IS NULL OR logo_filename = '')",
            (logo_fname,),
        )
        logo_saved = True

    employees_created = 0
    portal_credentials: list[dict[str, str]] = []
    if employees:
        existing_codes = {
            str(r["code"]).lower(): int(r["id"]) for r in storage.query("SELECT id, code FROM employees")
        }
        for emp in employees:
            if emp["code"].lower() in existing_codes:
                raise ValueError(f"Employee code '{emp['code']}' already exists in this organization.")

        pending_managers: list[tuple[int, str]] = []
        for emp in employees:
            shift_id = None
            if emp.get("shift_name"):
                shift_id = shift_id_by_name.get(emp["shift_name"].strip().lower())

            cur = storage.execute(
                """
                INSERT INTO employees (
                    code, name, email, phone, department, designation,
                    joined_on, date_of_birth, anniversary, employment_type, status,
                    shift_id, monthly_gross, bank_name, account_holder, account_number, ifsc,
                    pan, aadhaar_last4, uan, esic_ip, address, emergency_contact,
                    self_punch_mode, remote_work_enabled,
                    custom_pl_accrual, custom_sl_quota, custom_cl_quota,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    emp["code"],
                    emp["name"],
                    emp["email"],
                    emp["phone"],
                    emp["department"],
                    emp["designation"],
                    emp["joined_on"],
                    emp["date_of_birth"],
                    emp["anniversary"],
                    emp["employment_type"],
                    emp["status"],
                    shift_id,
                    emp["monthly_gross"],
                    emp.get("bank_name"),
                    emp.get("account_holder"),
                    emp.get("account_number"),
                    emp.get("ifsc"),
                    emp.get("pan"),
                    emp.get("aadhaar_last4"),
                    emp.get("uan"),
                    emp.get("esic_ip"),
                    emp.get("address"),
                    emp.get("emergency_contact"),
                    emp.get("self_punch_mode", "inherit"),
                    emp.get("remote_work_enabled", 0),
                    emp.get("custom_pl_accrual"),
                    emp.get("custom_sl_quota"),
                    emp.get("custom_cl_quota"),
                    emp["notes"],
                    now,
                    now,
                ),
            )
            emp_id = cur.lastrowid
            existing_codes[emp["code"].lower()] = emp_id
            if emp.get("manager_code"):
                pending_managers.append((emp_id, emp["manager_code"].strip().lower()))
            employees_created += 1

            if emp.get("create_portal_login"):
                uname = (emp["email"] or emp["code"]).strip().lower()
                exists_user = storage.query_one(
                    "SELECT id FROM users WHERE lower(username) = lower(?)", (uname,)
                )
                if exists_user is None:
                    raw_pw = generate_password()
                    pw_h, pw_s = hash_password(raw_pw)
                    role = emp.get("portal_role") or "employee"
                    is_active = 1 if emp["status"] == "active" else 0
                    storage.execute(
                        """
                        INSERT INTO users (
                            username, password_hash, salt, role, employee_id, display_name,
                            email, active, created_at, permissions_json, dept_scope_json, login_otp_mode,
                            must_change_password
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', 'off', 1)
                        """,
                        (
                            uname,
                            pw_h,
                            pw_s,
                            role,
                            emp_id,
                            emp["name"],
                            emp["email"],
                            is_active,
                            now,
                        ),
                    )
                    portal_credentials.append(
                        {
                            "emp_code": emp["code"],
                            "name": emp["name"],
                            "username": uname,
                            "role": role,
                            "temp_password": raw_pw,
                        }
                    )

        for emp_id, mgr_code_lower in pending_managers:
            mgr_id = existing_codes.get(mgr_code_lower)
            if mgr_id and mgr_id != emp_id:
                storage.execute("UPDATE employees SET manager_id = ? WHERE id = ?", (mgr_id, emp_id))

    return {
        "settings_applied": settings_applied,
        "holidays_added": holidays_added,
        "logo_saved": logo_saved,
        "employees_created": employees_created,
        "portal_credentials": portal_credentials,
    }


def provision_tenant(
    master: MasterStorage,
    base_settings: Settings,
    *,
    slug: str,
    org_name: str,
    plan_id: int,
    status: str = "trial",
    admin_name: str,
    admin_email: str,
    admin_password: str | None = None,
    trial_days: int = 14,
    actor_email: str = "platform",
    logo_bytes: bytes | None = None,
    settings_overrides: dict[str, str] | None = None,
    onboarding_payload: OnboardingPayload | None = None,
    industry_preset: str = "generic",
    send_welcome: bool = False,
    confirm_admin_rows: bool = True,
) -> dict[str, Any]:
    """Create an isolated SQLite DB, uploads folder, Company Admin, and optional bulk onboarding.

    Safe against double submission: the master row is reserved first (``status =
    'provisioning'``), the database is built in a staging folder and moved into place,
    and a failure removes only what this call created.
    """
    clean_slug = validate_slug(slug)
    if master.get_tenant_by_slug(clean_slug) is not None:
        raise ValueError(f"Tenant slug '{clean_slug}' already exists.")
    if status not in ("trial", "active", "suspended"):
        raise ValueError("Initial status must be 'trial', 'active' or 'suspended'.")
    plan = master.query_one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if plan is None:
        raise ValueError("Selected plan does not exist.")

    logo_data = validate_and_reencode_logo(logo_bytes) if logo_bytes else None

    from .presets import get_industry_preset

    preset = get_industry_preset(industry_preset)
    merged_settings: dict[str, str] = dict(preset.get("settings") or {})
    shifts: list[dict[str, Any]] = list(preset.get("shifts") or [])
    holidays: list[tuple[str, str]] = []
    employees: list[dict[str, Any]] = []
    if onboarding_payload is not None:
        merged_settings.update(onboarding_payload.settings)
        if onboarding_payload.shifts:
            shifts = list(onboarding_payload.shifts)
        holidays = list(onboarding_payload.holidays)
        employees = list(onboarding_payload.employees)
    if settings_overrides:
        for k, v in settings_overrides.items():
            if v is not None and str(v).strip() != "":
                merged_settings[k] = str(v).strip()

    max_emp = int(plan["max_employees"] or 0)
    if max_emp > 0 and employees:
        active_incoming = sum(1 for e in employees if e.get("status", "active") == "active")
        if active_incoming > max_emp:
            raise ValueError(
                f"Excel contains {active_incoming} active employees, which exceeds {plan['name']} plan limit ({max_emp})."
            )

    tenants_root = Path(base_settings.data_dir) / "tenants"
    tenant_dir = tenants_root / clean_slug
    db_path = tenant_dir / "hrms.db"
    uploads_dir = tenant_dir / "uploads"
    face_collection = f"tenant_{clean_slug}"
    temp_password = admin_password or generate_password()
    clean_admin_email = admin_email.strip().lower()
    onboard_summary: dict[str, Any] = {
        "settings_applied": 0,
        "holidays_added": 0,
        "logo_saved": False,
        "employees_created": 0,
        "portal_credentials": [],
    }

    # 1. Reserve the slug. UNIQUE(slug) makes this the lock: a double-clicked "Create",
    #    or the same lead approved in two tabs, fails here before touching any file.
    try:
        tenant_id = master.execute(
            """
            INSERT INTO tenants (
                slug, org_name, status, is_primary, plan_id,
                db_path, uploads_dir, face_collection, trial_ends_at
            ) VALUES (?, ?, 'provisioning', 0, ?, ?, ?, ?, NULL)
            """,
            (clean_slug, org_name.strip(), plan_id, str(db_path), str(uploads_dir), face_collection),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Tenant slug '{clean_slug}' already exists.") from exc

    # 2. Build the organisation in a private staging folder, then move it into place.
    staging = tenants_root / ".staging" / f"{clean_slug}-{secrets.token_hex(4)}"
    welcome_link = None
    try:
        if tenant_dir.exists():
            # Left behind by a crash before this release; we hold the slug, so park it safely.
            orphan = tenants_root / ".orphaned" / f"{clean_slug}-{int(time.time())}"
            orphan.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tenant_dir, orphan)
        (staging / "uploads").mkdir(parents=True, exist_ok=True)
        tenant_settings = replace(
            base_settings,
            saas_mode=True,
            org_name=org_name.strip(),
            data_dir=staging,
            db_filename="hrms.db",
            face_collection=face_collection,
        )
        storage = Storage(tenant_settings)
        try:
            pw_hash, pw_salt = hash_password(temp_password)
            cur = storage.execute(
                """
                INSERT INTO users (
                    username, password_hash, salt, role, display_name, email,
                    active, created_at, permissions_json, dept_scope_json, login_otp_mode
                ) VALUES (?, ?, ?, 'admin', ?, ?, 1, ?, '["*"]', '[]', 'off')
                """,
                (
                    clean_admin_email,
                    pw_hash,
                    pw_salt,
                    admin_name.strip() or "Company Admin",
                    clean_admin_email,
                    utcnow_iso(),
                ),
            )
            admin_id = int(cur.lastrowid)
            storage.set_setting("org_name", org_name.strip())
            if merged_settings or shifts or holidays or employees or logo_data is not None:
                onboard_summary = _apply_onboarding_to_storage(
                    storage,
                    staging / "uploads",
                    settings_map=merged_settings,
                    shifts=shifts,
                    holidays=holidays,
                    employees=employees,
                    logo_data=logo_data,
                    max_employees=max_emp,
                    confirm_admin_rows=confirm_admin_rows,
                )
            if send_welcome:
                welcome_link = _queue_welcome_email(
                    storage, base_settings, clean_slug, org_name.strip(), admin_id,
                    admin_name.strip() or "there", clean_admin_email,
                )
        finally:
            storage.close()
        os.replace(staging, tenant_dir)

        trial_ends = (
            (datetime.now(timezone.utc) + timedelta(days=trial_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if status == "trial"
            else None
        )
        master.execute(
            "UPDATE tenants SET status = ?, trial_ends_at = ?, billing_email = ? WHERE id = ?",
            (status, trial_ends, clean_admin_email, tenant_id),
        )
    except Exception:
        # Undo only what this request created: its staging folder and its own master row.
        shutil.rmtree(staging, ignore_errors=True)
        if not (db_path.exists() and master.query_one(
            "SELECT 1 AS ok FROM tenants WHERE id = ? AND status != 'provisioning'", (tenant_id,)
        )):
            master.execute("DELETE FROM tenants WHERE id = ? AND status = 'provisioning'", (tenant_id,))
        raise

    from .login_directory import remember

    remember(master, base_settings, clean_slug,
             [clean_admin_email] + [c.get("username") for c in onboard_summary.get("portal_credentials") or []])
    master.log_audit(
        actor_email,
        "PROVISION_TENANT",
        target_tenant_slug=clean_slug,
        details={
            "org_name": org_name.strip(),
            "plan_slug": plan["slug"],
            "status": status,
            "employees_onboarded": onboard_summary["employees_created"],
            "logo_saved": onboard_summary["logo_saved"],
            "welcome_email": bool(welcome_link),
        },
    )
    return {
        "tenant": master.get_tenant_by_slug(clean_slug),
        "admin_username": clean_admin_email,
        "temp_password": temp_password,
        "welcome_link": welcome_link,
        "onboarding": onboard_summary,
    }


def workspace_url(base_settings: Settings, slug: str, custom_domain: str | None = None) -> str:
    base_dom = base_settings.base_domain or "hrms.fakhriitservices.com"
    host = custom_domain or f"{slug}.{base_dom}"
    scheme = "http" if base_dom == "localhost" or base_dom.endswith(".localhost") else "https"
    return f"{scheme}://{host}"


def _queue_welcome_email(
    storage: Storage,
    base_settings: Settings,
    slug: str,
    org_name: str,
    admin_id: int,
    admin_name: str,
    admin_email: str,
) -> str:
    """Queue (in the tenant's own outbox) a welcome email with a one-time set-password link."""
    import html as _html

    from ..auth import PASSWORD_LINK_HOURS, issue_password_link
    from .. import notify

    token = issue_password_link(storage, admin_id)
    url = workspace_url(base_settings, slug)
    link = f"{url}/set-password?token={token}"
    body = (
        f"<p>Hello {_html.escape(admin_name)},</p>"
        f"<p>Your Fakhri HRMS workspace for <strong>{_html.escape(org_name)}</strong> is ready at "
        f"<a href=\"{_html.escape(url)}\">{_html.escape(url)}</a>.</p>"
        f"<p>Your sign-in username is <strong>{_html.escape(admin_email)}</strong>. "
        f"Set your password using this secure link (valid for {PASSWORD_LINK_HOURS} hours, single use):</p>"
        f"<p><a href=\"{_html.escape(link)}\">Set my password</a></p>"
        "<p>Next steps: add your employees (or upload the onboarding sheet), set up shifts and holidays, "
        "and register your attendance kiosk.</p>"
    )
    notify.queue(storage, channel="email", recipient=admin_email,
                 subject=f"Welcome to Fakhri HRMS — {org_name}", body=body, category="welcome")
    return link


def onboard_excel_into_tenant(
    master: MasterStorage,
    base_settings: Settings,
    *,
    slug: str,
    onboarding_payload: OnboardingPayload,
    logo_bytes: bytes | None = None,
    actor_email: str = "platform",
    confirm_admin_rows: bool = True,
) -> dict[str, Any]:
    """Apply Excel settings/employees and optional logo into an already-provisioned tenant."""
    tenant = master.get_tenant_by_slug(slug)
    if tenant is None:
        raise ValueError(f"Tenant '{slug}' not found.")
    plan = master.query_one("SELECT * FROM plans WHERE id = ?", (tenant["plan_id"],))
    max_emp = int(plan["max_employees"] or 0) if plan else 0
    logo_data = validate_and_reencode_logo(logo_bytes) if logo_bytes else None

    db_path = Path(tenant["db_path"])
    uploads_dir = Path(tenant["uploads_dir"])
    t_settings = replace(
        base_settings,
        saas_mode=True,
        org_name=tenant["org_name"],
        data_dir=db_path.parent,
        db_filename=db_path.name,
        face_collection=tenant["face_collection"],
    )
    storage = Storage(t_settings)
    try:
        summary = _apply_onboarding_to_storage(
            storage,
            uploads_dir,
            settings_map=onboarding_payload.settings,
            shifts=onboarding_payload.shifts,
            holidays=onboarding_payload.holidays,
            employees=onboarding_payload.employees,
            logo_data=logo_data,
            max_employees=None if tenant.get("is_primary") else max_emp,
            confirm_admin_rows=confirm_admin_rows,
        )
    finally:
        storage.close()

    from .login_directory import remember

    remember(master, base_settings, slug, [c.get("username") for c in summary.get("portal_credentials") or []])

    master.log_audit(
        actor_email,
        "BULK_ONBOARD_EXCEL",
        target_tenant_slug=slug,
        details={
            "employees_created": summary["employees_created"],
            "settings_applied": summary["settings_applied"],
            "holidays_added": summary["holidays_added"],
            "logo_saved": summary["logo_saved"],
        },
    )
    return summary


def pending_onboarding_file(base_settings: Settings, lead_id: int) -> Path:
    return Path(base_settings.data_dir) / "pending_onboarding" / f"lead-{int(lead_id)}.xlsx"


def remove_stale_onboarding_files(master: MasterStorage, base_settings: Settings) -> None:
    """Uploaded staff lists hold personal data: drop them once their request can no longer be used."""
    folder = Path(base_settings.data_dir) / "pending_onboarding"
    for path in folder.glob("lead-*.xlsx"):
        number = path.stem.removeprefix("lead-")
        if not number.isdigit():
            continue
        if master.query_one(
            "SELECT id FROM trial_leads WHERE id = ? AND (status = 'pending' "
            "OR (status = 'unverified' AND created_at > datetime('now', '-7 days')))", (int(number),)
        ) is None:
            path.unlink(missing_ok=True)


def approve_trial_lead(
    master: MasterStorage,
    base_settings: Settings,
    lead_id: int,
    *,
    actor_email: str,
    admin_password: str | None = None,
    slug_override: str | None = None,
    send_welcome: bool = True,
) -> dict[str, Any]:
    """Convert a pending ``trial_leads`` row into a live trial tenant (and email the admin)."""
    lead = master.query_one("SELECT * FROM trial_leads WHERE id = ?", (lead_id,))
    if lead is None:
        raise ValueError("Trial lead not found.")
    if lead["status"] != "pending":
        raise ValueError(f"Lead is already '{lead['status']}'.")
    plan = master.query_one("SELECT id FROM plans WHERE slug = ? AND is_active = 1", (lead["plan_slug"],))
    if plan is None:
        plan = master.query_one("SELECT id FROM plans WHERE is_active = 1 ORDER BY id ASC LIMIT 1")
    if plan is None:
        raise ValueError("No active subscription plan exists to provision this lead.")

    target_slug = (slug_override or "").strip() or lead["requested_slug"]
    onboarding_payload = None
    pending_xlsx = pending_onboarding_file(base_settings, lead_id)
    if not pending_xlsx.is_file():  # requests made before files were named by request
        pending_xlsx = pending_xlsx.with_name(f"{lead['requested_slug']}.xlsx")
    if pending_xlsx.is_file():
        from .onboarding_excel import parse_and_validate_onboarding_xlsx

        onboarding_payload = parse_and_validate_onboarding_xlsx(pending_xlsx.read_bytes())

    result = provision_tenant(
        master,
        base_settings,
        slug=target_slug,
        org_name=lead["company_name"],
        plan_id=plan["id"],
        status="trial",
        admin_name=lead["contact_name"],
        admin_email=lead["email"],
        admin_password=admin_password,
        actor_email=actor_email,
        send_welcome=send_welcome,
        onboarding_payload=onboarding_payload,
    )
    if pending_xlsx.is_file():
        pending_xlsx.unlink(missing_ok=True)
    master.execute(
        "UPDATE trial_leads SET status = 'approved', reviewed_by = ?, tenant_slug = ? WHERE id = ?",
        (actor_email, result["tenant"]["slug"], lead_id),
    )
    return result
