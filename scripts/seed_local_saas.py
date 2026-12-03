"""Seed an isolated local SaaS test environment (never touches production data/)."""

from __future__ import annotations

import argparse
from pathlib import Path

from app.auth import ensure_default_users, hash_password
from app.config import Settings
from app.db import Storage, utcnow_iso
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant


def seed_local(data_dir: Path, admin_password: str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=data_dir,
        secret_key="local-dev-secret-key",
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
        secure_cookies=False,
    )

    bootstrap_saas(
        data_dir,
        admin_email="kuldeepmaurya4296@gmail.com",
        admin_password=admin_password,
        org_name="Fakhri IT Services",
    )

    master = MasterStorage(data_dir / "master.db")
    try:
        # Ensure primary tenant ('fakhri') has default HR + sample employees
        fakhri = master.get_tenant_by_slug("fakhri")
        assert fakhri is not None
        f_storage = Storage(
            Settings(data_dir=Path(fakhri["db_path"]).parent, db_filename="hrms.db", saas_mode=True)
        )
        try:
            ensure_default_users(f_storage, settings)
            if not f_storage.query_one("SELECT id FROM employees LIMIT 1"):
                now = utcnow_iso()
                f_storage.execute(
                    "INSERT INTO employees (code, name, email, department, designation, status, created_at, updated_at) "
                    "VALUES ('FITS001', 'Aarav Sharma', 'aarav@fakhri.in', 'Engineering', 'Senior Engineer', 'active', ?, ?)",
                    (now, now),
                )
                f_storage.execute(
                    "INSERT INTO employees (code, name, email, department, designation, status, created_at, updated_at) "
                    "VALUES ('FITS002', 'Isha Verma', 'isha@fakhri.in', 'HR', 'HR Executive', 'active', ?, ?)",
                    (now, now),
                )
        finally:
            f_storage.close()

        # Provision second tenant ('acme') if missing
        if master.get_tenant_by_slug("acme") is None:
            growth = master.query_one("SELECT id FROM plans WHERE slug = 'growth'")
            assert growth is not None
            res = provision_tenant(
                master,
                settings,
                slug="acme",
                org_name="Acme Technologies",
                plan_id=growth["id"],
                status="active",
                admin_name="Acme Admin",
                admin_email="admin@acme.in",
                admin_password="Acme@123",
            )
            a_storage = Storage(
                Settings(data_dir=Path(res["tenant"]["db_path"]).parent, db_filename="hrms.db", saas_mode=True)
            )
            try:
                now = utcnow_iso()
                pw_h, pw_s = hash_password("Staff@123")
                a_storage.execute(
                    """
                    INSERT INTO users (
                        username, password_hash, salt, role, display_name, email,
                        active, created_at, permissions_json, dept_scope_json, login_otp_mode
                    ) VALUES ('payroll@acme.in', ?, ?, 'staff', 'Acme Payroll Officer', 'payroll@acme.in',
                              1, ?, '["payroll.manage","salary.view_edit","payslips.release"]', '["Engineering"]', 'off')
                    """,
                    (pw_h, pw_s, now),
                )
                a_storage.execute(
                    "INSERT INTO employees (code, name, email, department, designation, status, created_at, updated_at) "
                    "VALUES ('ACME01', 'Rohan Mehta', 'rohan@acme.in', 'Engineering', 'Developer', 'active', ?, ?)",
                    (now, now),
                )
            finally:
                a_storage.close()

        # Seed a pending trial lead if none exist
        if not master.query_one("SELECT id FROM trial_leads LIMIT 1"):
            master.execute(
                """
                INSERT INTO trial_leads (company_name, requested_slug, contact_name, email, phone, employee_count_est, plan_slug, status)
                VALUES ('Nova Retail Pvt Ltd', 'nova-retail', 'Priya Nair', 'priya@novaretail.in', '9876543210', 75, 'growth', 'pending')
                """
            )
    finally:
        master.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="/tmp/fakhri-saas-local")
    parser.add_argument("--admin-password", default="Kuldeep@123")
    args = parser.parse_args()
    seed_local(Path(args.data_dir), args.admin_password)
    print(f"Seeded isolated local SaaS data at {args.data_dir}")
