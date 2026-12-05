"""Tests for SaaS security/isolation/backup fixes, industry presets, academic cycle, and OT."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from app.config import Settings
from app.db import Storage
from app.platform.backup_offsite import create_encrypted_snapshot, restore_encrypted_snapshot
from app.platform.master_db import MasterStorage
from app.platform.provisioning import provision_tenant
from app.services import attendance as attendance_service
from app.services import employees as employees_service
from app.services import orgtime, payroll
from app.tenant_pool import TenantStoragePool


def _seed_plan(master: MasterStorage) -> int:
    return master.execute(
        """
        INSERT INTO plans (slug, name, tagline, monthly_base_inr, yearly_base_inr, per_employee_inr, max_employees, max_kiosks, max_storage_mb, modules_json, whatsapp_tier)
        VALUES ('growth', 'Growth', 'Test', 1999, 19990, 49, 250, 3, 2048, '["core","attendance","biometric_kiosk","payroll"]', 'shared')
        """
    )


def test_offsite_backup_includes_uploads_and_requires_secret(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    master = MasterStorage(data_dir / "master.db")
    base = Settings(data_dir=data_dir, secret_key="strong-secret-key-for-test")
    plan_id = _seed_plan(master)

    res = provision_tenant(
        master,
        base,
        slug="acme",
        org_name="Acme Corp",
        plan_id=plan_id,
        admin_name="Alice",
        admin_email="alice@acme.test",
        admin_password="Password123!",
    )
    uploads_dir = Path(res["tenant"]["uploads_dir"])
    (uploads_dir / "avatars").mkdir(parents=True, exist_ok=True)
    (uploads_dir / "avatars" / "emp1.jpg").write_bytes(b"fake-jpeg-bytes")
    master.close()

    out_file = tmp_path / "backups" / "snap.fkhr"
    with pytest.raises(ValueError):
        create_encrypted_snapshot(data_dir, out_file, "")

    stats = create_encrypted_snapshot(data_dir, out_file, "strong-secret-key-for-test")
    assert stats["databases_backed_up"] >= 2

    restore_dir = tmp_path / "restored"
    restore_encrypted_snapshot(out_file, restore_dir, "strong-secret-key-for-test")
    assert (restore_dir / "master.db").is_file()
    assert (restore_dir / "tenants" / "acme" / "hrms.db").is_file()
    assert (restore_dir / "tenants" / "acme" / "uploads" / "avatars" / "emp1.jpg").read_bytes() == b"fake-jpeg-bytes"


def test_tenant_pool_closes_storage_on_eviction_and_invalidate(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    master = MasterStorage(data_dir / "master.db")
    base = Settings(data_dir=data_dir, secret_key="pool-secret")
    plan_id = _seed_plan(master)

    t1 = provision_tenant(
        master, base, slug="org1", org_name="T1", plan_id=plan_id,
        admin_name="A", admin_email="a@t1.test", admin_password="Password123!",
    )["tenant"]
    t2 = provision_tenant(
        master, base, slug="org2", org_name="T2", plan_id=plan_id,
        admin_name="B", admin_email="b@t2.test", admin_password="Password123!",
    )["tenant"]
    master.close()

    import sqlite3

    import app.tenant_pool as tp

    monkeypatch.setattr(tp, "RETIRE_GRACE_SECONDS", 0.0)
    pool = TenantStoragePool(base, max_open_dbs=1)

    # A database in use by a request is never closed under it (N4) ...
    e1 = pool.acquire(t1)
    s2, _ = pool.get(t2)  # evicts org1 from the pool, but a request still holds it
    assert e1.storage._conn.execute("SELECT 1").fetchone()[0] == 1
    pool.release(e1)  # ... and is closed as soon as the last user lets go
    with pytest.raises(sqlite3.ProgrammingError):
        e1.storage._conn.execute("SELECT 1")

    assert s2._conn.execute("SELECT 1").fetchone()[0] == 1
    pool.invalidate("org2")
    with pytest.raises(sqlite3.ProgrammingError):
        s2._conn.execute("SELECT 1")
    # A fresh entry is opened for the next request.
    s2b, _ = pool.get(t2)
    assert s2b is not s2 and s2b._conn.execute("SELECT 1").fetchone()[0] == 1
    pool.close_all()


def test_industry_presets_seed_factory_and_school(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    master = MasterStorage(data_dir / "master.db")
    base = Settings(data_dir=data_dir, secret_key="preset-secret")
    plan_id = _seed_plan(master)

    fac = provision_tenant(
        master, base, slug="plant1", org_name="Plant One", plan_id=plan_id,
        admin_name="Mgr", admin_email="mgr@plant1.test", admin_password="Password123!",
        industry_preset="factory",
    )["tenant"]
    sch = provision_tenant(
        master, base, slug="vidya", org_name="Vidya School", plan_id=plan_id,
        admin_name="Principal", admin_email="p@vidya.test", admin_password="Password123!",
        industry_preset="school",
    )["tenant"]
    master.close()

    fac_storage = Storage(Settings(data_dir=Path(fac["db_path"]).parent, db_filename="hrms.db", saas_mode=True))
    try:
        assert fac_storage.get_setting("payroll_basis_days") == "26"
        assert fac_storage.get_setting("overtime_enabled") == "yes"
        shift_names = {r["name"] for r in fac_storage.query("SELECT name FROM shifts")}
        assert {"General", "Morning", "Afternoon", "Night"}.issubset(shift_names)
    finally:
        fac_storage.close()

    sch_storage = Storage(Settings(data_dir=Path(sch["db_path"]).parent, db_filename="hrms.db", saas_mode=True))
    try:
        assert sch_storage.get_setting("leave_carry_forward_cycle") == "academic_year"
        assert sch_storage.get_setting("shift_start") == "08:00"
    finally:
        sch_storage.close()


def test_academic_year_leave_cycle_and_overtime_pay(storage: Storage, settings: Settings) -> None:
    s1, e1 = orgtime.leave_cycle_bounds(date(2026, 7, 15), "academic_year")
    assert (s1, e1) == (date(2026, 6, 1), date(2027, 5, 31))
    s2, e2 = orgtime.leave_cycle_bounds(date(2026, 3, 10), "academic_year")
    assert (s2, e2) == (date(2025, 6, 1), date(2026, 5, 31))

    storage.set_setting("overtime_enabled", "yes")
    storage.set_setting("overtime_rate_multiplier", "1.5")
    emp_id = employees_service.create_employee(
        storage, {"name": "OT Worker", "code": "OT001", "monthly_gross": 26000, "joined_on": "2026-01-01"}
    )
    employees_service.set_salary(storage, emp_id, monthly_gross=26000, basic=13000, effective_from="2026-11-01")
    # Default shift 09:30-18:30 (540 mins); work 11h (660 mins) -> 120 mins OT
    attendance_service.mark_manual(
        storage, employee_id=emp_id, work_date="2026-11-02", status="present",
        check_in="09:30:00", check_out="20:30:00",
    )
    emp = employees_service.get_employee(storage, emp_id)
    slip = payroll.compute_slip(storage, settings, emp, "2026-11")
    assert slip["overtime_pay"] > 0


def test_multi_loan_recovery_daily_hourly_wage_flexi_and_comp_off(storage: Storage, settings: Settings) -> None:
    from datetime import datetime
    from app.services import leave as leave_service
    from app.services import loans as loans_service

    # 1. Flexi-hours window
    storage.set_setting("flexi_window_minutes", "90")
    flexi = orgtime.late_assessment(storage, datetime(2026, 11, 2, 10, 45))
    assert flexi["late_minutes"] == 0
    assert flexi["fine"] == 0.0
    storage.set_setting("flexi_window_minutes", "0")

    # 2. Multi-loan recovery in payroll
    emp_id = employees_service.create_employee(
        storage, {"name": "Multi Loan", "code": "ML001", "monthly_gross": 40000, "joined_on": "2026-01-01"}
    )
    employees_service.set_salary(storage, emp_id, monthly_gross=40000, basic=20000, effective_from="2026-11-01")
    l1 = loans_service.create_loan(storage, employee_id=emp_id, loan_type="advance", principal_amount=2000, monthly_emi=1000, disbursed_on="2026-11-01")
    l2 = loans_service.create_loan(storage, employee_id=emp_id, loan_type="loan", principal_amount=3000, monthly_emi=1000, disbursed_on="2026-11-01")
    payroll.generate_run(storage, settings, "2026-11", actor="hr")
    slip = next(s for s in payroll.list_slips(storage, "2026-11") if s["employee_id"] == emp_id)
    assert slip["loan_emi"] == 2000.0  # 1000 + 1000
    payroll.set_run_status(storage, "2026-11", "finalized", actor="hr")
    assert loans_service.get_loan(storage, l1)["remaining_balance"] == 1000.0
    assert loans_service.get_loan(storage, l2)["remaining_balance"] == 2000.0

    # 3. Daily & Hourly wage_type (use open period 2026-10)
    d_id = employees_service.create_employee(
        storage, {"name": "Daily Worker", "code": "DW001", "monthly_gross": 800, "joined_on": "2026-01-01"}
    )
    storage.execute("UPDATE employees SET wage_type = 'daily' WHERE id = ?", (d_id,))
    attendance_service.mark_manual(storage, employee_id=d_id, work_date="2026-10-05", status="present", check_in="09:00:00", check_out="18:00:00")
    d_slip = payroll.compute_slip(storage, settings, employees_service.get_employee(storage, d_id), "2026-10")
    assert d_slip["earned_gross"] == 800.0

    h_id = employees_service.create_employee(
        storage, {"name": "Hourly Worker", "code": "HW001", "monthly_gross": 200, "joined_on": "2026-01-01"}
    )
    storage.execute("UPDATE employees SET wage_type = 'hourly' WHERE id = ?", (h_id,))
    attendance_service.mark_manual(storage, employee_id=h_id, work_date="2026-10-05", status="present", check_in="09:00:00", check_out="14:00:00")
    h_slip = payroll.compute_slip(storage, settings, employees_service.get_employee(storage, h_id), "2026-10")
    assert h_slip["earned_gross"] == 1000.0

    # 4. Comp-Off balance & leave application
    storage.execute("UPDATE employees SET comp_off_balance = 2.0 WHERE id = ?", (emp_id,))
    bal = leave_service.balance(storage, settings, emp_id)
    assert bal["comp_off_available"] == 2.0
    res_co = leave_service.apply_leave(
        storage, settings, employee_id=emp_id, leave_type="comp_off", from_date="2026-10-12", to_date="2026-10-12", status="approved"
    )
    assert res_co["leave"]["leave_type"] == "comp_off"
    assert leave_service.balance(storage, settings, emp_id)["comp_off_available"] == 1.0


def test_kiosk_device_registry_lifecycle(hr_client) -> None:
    from tests.helpers import csrf_of

    token = csrf_of(hr_client, "/kiosk")
    reg = hr_client.post(
        "/api/kiosk/devices",
        data={"_csrf": token, "device_name": "Plant Gate 1", "location": "Main Gate"},
    )
    assert reg.status_code == 200
    body = reg.json()
    assert body["ok"] is True
    dev_id = body["id"]
    dev_tok = body["device_token"]

    hb = hr_client.post("/api/kiosk/devices/heartbeat", data={"device_token": dev_tok})
    assert hb.status_code == 200

    lst = hr_client.get("/api/kiosk/devices").json()
    assert any(d["device_name"] == "Plant Gate 1" and d["is_active"] == 1 for d in lst["devices"]), lst

    rev = hr_client.post(f"/api/kiosk/devices/{dev_id}/revoke", data={"_csrf": token})
    assert rev.status_code == 200
    hb2 = hr_client.post("/api/kiosk/devices/heartbeat", data={"device_token": dev_tok})
    assert hb2.status_code == 401
