"""Atomic new-tenant provisioning and trial-lead approval."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..auth import generate_password, hash_password
from ..config import Settings
from ..db import Storage, utcnow_iso
from .master_db import MasterStorage

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
RESERVED_SLUGS = frozenset({"platform", "www", "api", "static", "admin", "root", "demo-reserved"})


def validate_slug(slug: str) -> str:
    clean = slug.strip().lower()
    if clean in RESERVED_SLUGS or not SLUG_RE.match(clean):
        raise ValueError("Slug must be 3-32 lowercase alphanumeric/hyphen characters and not reserved.")
    return clean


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
) -> dict[str, Any]:
    """Create an isolated SQLite DB, uploads folder, and initial Company Admin for a new tenant."""
    clean_slug = validate_slug(slug)
    if master.get_tenant_by_slug(clean_slug) is not None:
        raise ValueError(f"Tenant slug '{clean_slug}' already exists.")
    plan = master.query_one("SELECT * FROM plans WHERE id = ?", (plan_id,))
    if plan is None:
        raise ValueError("Selected plan does not exist.")

    tenant_dir = Path(base_settings.data_dir) / "tenants" / clean_slug
    db_path = tenant_dir / "hrms.db"
    uploads_dir = tenant_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    face_collection = f"tenant_{clean_slug}"

    # Initialize isolated tenant DB and seed ONLY the tenant's chosen admin (never ensure_default_users)
    tenant_settings = replace(
        base_settings,
        saas_mode=True,
        org_name=org_name.strip(),
        data_dir=tenant_dir,
        db_filename="hrms.db",
        face_collection=face_collection,
    )
    storage = Storage(tenant_settings)
    temp_password = admin_password or generate_password()
    try:
        pw_hash, pw_salt = hash_password(temp_password)
        storage.execute(
            """
            INSERT INTO users (
                username, password_hash, salt, role, display_name, email,
                active, created_at, permissions_json, dept_scope_json, login_otp_mode
            ) VALUES (?, ?, ?, 'hr', ?, ?, 1, ?, '["*"]', '[]', 'off')
            """,
            (
                admin_email.strip().lower(),
                pw_hash,
                pw_salt,
                admin_name.strip() or "Company Admin",
                admin_email.strip().lower(),
                utcnow_iso(),
            ),
        )
        storage.set_setting("org_name", org_name.strip())
    finally:
        storage.close()

    trial_ends = (
        (datetime.now(timezone.utc) + timedelta(days=trial_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if status == "trial"
        else None
    )
    master.execute(
        """
        INSERT INTO tenants (
            slug, org_name, status, is_primary, plan_id,
            db_path, uploads_dir, face_collection, trial_ends_at
        ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)
        """,
        (
            clean_slug,
            org_name.strip(),
            status,
            plan_id,
            str(db_path),
            str(uploads_dir),
            face_collection,
            trial_ends,
        ),
    )
    master.log_audit(
        actor_email,
        "PROVISION_TENANT",
        target_tenant_slug=clean_slug,
        details={"org_name": org_name.strip(), "plan_slug": plan["slug"], "status": status},
    )
    return {
        "tenant": master.get_tenant_by_slug(clean_slug),
        "admin_username": admin_email.strip().lower(),
        "temp_password": temp_password,
    }


def approve_trial_lead(
    master: MasterStorage,
    base_settings: Settings,
    lead_id: int,
    *,
    actor_email: str,
    admin_password: str | None = None,
    slug_override: str | None = None,
) -> dict[str, Any]:
    """Convert a pending ``trial_leads`` row into a live trial tenant."""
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
    )
    master.execute(
        "UPDATE trial_leads SET status = 'approved', reviewed_by = ? WHERE id = ?",
        (actor_email, lead_id),
    )
    return result
