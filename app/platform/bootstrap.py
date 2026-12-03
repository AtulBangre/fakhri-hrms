"""Idempotent SaaS bootstrap: initializes ``master.db``, default plans, Super Admin, and Primary Tenant (``fakhri``)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from ..auth import hash_password
from ..config import Settings
from .master_db import MasterStorage


DEFAULT_PLANS: tuple[dict[str, Any], ...] = (
    {
        "slug": "starter",
        "name": "Starter",
        "tagline": "Core HR, Attendance & Leave for small teams",
        "monthly_base_inr": 999.0,
        "yearly_base_inr": 9590.0,
        "per_employee_inr": 49.0,
        "max_employees": 49,
        "max_kiosks": 1,
        "max_storage_mb": 512,
        "modules": ["core", "attendance"],
        "whatsapp_tier": "none",
        "is_popular": 0,
    },
    {
        "slug": "growth",
        "name": "Growth",
        "tagline": "Face Kiosk, Payroll, Payslip Studio & WhatsApp for scaling teams",
        "monthly_base_inr": 2499.0,
        "yearly_base_inr": 23990.0,
        "per_employee_inr": 79.0,
        "max_employees": 250,
        "max_kiosks": 3,
        "max_storage_mb": 2048,
        "modules": ["core", "attendance", "biometric_kiosk", "payroll", "loans_expenses", "performance_docs"],
        "whatsapp_tier": "meta_cloud_50_plus",
        "is_popular": 1,
    },
    {
        "slug": "enterprise",
        "name": "Enterprise",
        "tagline": "Full 8-Module Workforce OS, Android Voice APK, Ask HR AI & Cloud Sync",
        "monthly_base_inr": 4999.0,
        "yearly_base_inr": 47990.0,
        "per_employee_inr": 99.0,
        "max_employees": 10000,
        "max_kiosks": 25,
        "max_storage_mb": 20480,
        "modules": [
            "core",
            "attendance",
            "biometric_kiosk",
            "payroll",
            "loans_expenses",
            "performance_docs",
            "omnichannel_apk",
            "ai_cloud",
        ],
        "whatsapp_tier": "meta_cloud_50_plus",
        "is_popular": 0,
    },
)


def _sqlite_backup_and_verify(src_db: Path, dst_db: Path) -> None:
    """Safely copy SQLite DB via online backup API and verify integrity."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        return
    src_conn = sqlite3.connect(str(src_db))
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
        check = dst_conn.execute("PRAGMA integrity_check;").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"Integrity check failed for {dst_db}: {check}")
    finally:
        dst_conn.close()
        src_conn.close()


def bootstrap_saas(
    data_dir: Path,
    *,
    admin_email: str = "kuldeepmaurya4296@gmail.com",
    admin_password: str | None = None,
    org_name: str = "Fakhri IT Services",
) -> dict[str, Any]:
    """Initialize ``master.db``, seed plans, seed Super Admin, and register primary tenant ``fakhri``."""
    data_dir = Path(data_dir)
    master = MasterStorage(data_dir / "master.db")
    try:
        # 1. Seed default plans idempotently
        for plan in DEFAULT_PLANS:
            existing = master.query_one("SELECT id FROM plans WHERE slug = ?", (plan["slug"],))
            if existing is None:
                master.execute(
                    """
                    INSERT INTO plans (
                        slug, name, tagline, monthly_base_inr, yearly_base_inr,
                        per_employee_inr, max_employees, max_kiosks, max_storage_mb,
                        modules_json, whatsapp_tier, is_popular, is_active
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        plan["slug"],
                        plan["name"],
                        plan["tagline"],
                        plan["monthly_base_inr"],
                        plan["yearly_base_inr"],
                        plan["per_employee_inr"],
                        plan["max_employees"],
                        plan["max_kiosks"],
                        plan["max_storage_mb"],
                        json.dumps(plan["modules"]),
                        plan["whatsapp_tier"],
                        plan["is_popular"],
                    ),
                )

        # 2. Seed Platform Super Admin if table is empty
        existing_admin = master.query_one("SELECT id FROM platform_admins WHERE lower(email) = lower(?)", (admin_email,))
        admin_created = False
        if existing_admin is None:
            pw = admin_password or os.environ.get("HRMS_PLATFORM_ADMIN_PASSWORD", "").strip()
            if not pw:
                raise RuntimeError(
                    "HRMS_PLATFORM_ADMIN_PASSWORD (or --admin-password) is required to seed the initial Platform Super Admin."
                )
            pw_hash, pw_salt = hash_password(pw)
            master.execute(
                """
                INSERT INTO platform_admins (email, full_name, password_hash, password_salt, is_active)
                VALUES (?, ?, ?, ?, 1)
                """,
                (admin_email.lower(), "Platform Owner", pw_hash, pw_salt),
            )
            admin_created = True

        # 3. Register Primary Tenant ('fakhri') with zero data loss
        enterprise = master.query_one("SELECT id FROM plans WHERE slug = 'enterprise'")
        assert enterprise is not None
        fakhri_dir = data_dir / "tenants" / "fakhri"
        fakhri_db = fakhri_dir / "hrms.db"
        fakhri_uploads = fakhri_dir / "uploads"

        legacy_db = data_dir / "hrms.db"
        if legacy_db.exists() and not fakhri_db.exists():
            _sqlite_backup_and_verify(legacy_db, fakhri_db)
        else:
            fakhri_dir.mkdir(parents=True, exist_ok=True)
            if not fakhri_db.exists():
                from ..db import Storage

                Storage(Settings(data_dir=fakhri_dir, db_filename="hrms.db", saas_mode=True)).close()

        legacy_uploads = data_dir / "uploads"
        if legacy_uploads.exists() and not fakhri_uploads.exists():
            shutil.copytree(legacy_uploads, fakhri_uploads)
        else:
            fakhri_uploads.mkdir(parents=True, exist_ok=True)

        existing_primary = master.get_tenant_by_slug("fakhri")
        primary_created = False
        if existing_primary is None:
            master.execute(
                """
                INSERT INTO tenants (
                    slug, org_name, status, is_primary, plan_id,
                    db_path, uploads_dir, face_collection,
                    whatsapp_mode, whatsapp_meta_unlocked
                ) VALUES ('fakhri', ?, 'active', 1, ?, ?, ?, 'employees', 'meta_cloud', 1)
                """,
                (org_name, enterprise["id"], str(fakhri_db), str(fakhri_uploads)),
            )
            primary_created = True

        return {
            "master_db": str(data_dir / "master.db"),
            "admin_email": admin_email.lower(),
            "admin_created": admin_created,
            "primary_slug": "fakhri",
            "primary_created": primary_created,
            "fakhri_db": str(fakhri_db),
        }
    finally:
        master.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap Fakhri HRMS SaaS master.db and primary tenant.")
    parser.add_argument("--data-dir", default=str(Settings().data_dir))
    parser.add_argument("--admin-email", default=Settings().platform_admin_email)
    parser.add_argument("--admin-password", default=None)
    args = parser.parse_args()
    result = bootstrap_saas(
        Path(args.data_dir),
        admin_email=args.admin_email,
        admin_password=args.admin_password,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
