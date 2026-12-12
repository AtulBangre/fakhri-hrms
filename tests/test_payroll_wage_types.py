"""N6: daily/hourly wage types, overtime and statutory deductions."""

from __future__ import annotations

from app.services import attendance as attendance_service
from app.services import employees as employees_service
from app.services import payroll


def _worker(storage, code: str, rate: float, wage_type: str, *, auto: bool = True) -> int:
    emp_id = employees_service.create_employee(
        storage, {"name": f"W {code}", "code": code, "monthly_gross": rate, "joined_on": "2026-01-01"}
    )
    employees_service.set_salary(storage, emp_id, monthly_gross=rate, basic=0, effective_from="2026-01-01",
                                 statutory_mode="auto" if auto else "fixed")
    storage.execute("UPDATE employees SET wage_type = ? WHERE id = ?", (wage_type, emp_id))
    return emp_id


def _slip(storage, settings, emp_id: int, period: str = "2026-10"):
    return payroll.compute_slip(storage, settings, employees_service.get_employee(storage, emp_id), period)


def test_daily_rate_is_not_treated_as_monthly_gross_for_esi(storage, settings):
    storage.set_setting("statutory_deductions_enabled", "yes")
    emp_id = _worker(storage, "D1000", 1000, "daily")
    for day in range(5, 10):
        attendance_service.mark_manual(storage, employee_id=emp_id, work_date=f"2026-10-0{day}", status="present",
                                       check_in="09:30:00", check_out="18:30:00")
    slip = _slip(storage, settings, emp_id)
    assert slip["earned_gross"] == 5000.0
    # Rs 1,000 a day is about Rs 26,000+ a month: above the ESI limit, so no ESI.
    assert slip["esi"] == 0.0

    low = _worker(storage, "D500", 500, "daily")
    attendance_service.mark_manual(storage, employee_id=low, work_date="2026-10-05", status="present",
                                   check_in="09:30:00", check_out="18:30:00")
    assert _slip(storage, settings, low)["esi"] == round(0.0075 * 500, 2)


def test_hourly_overtime_pays_only_the_premium(storage, settings):
    storage.set_setting("overtime_enabled", "yes")
    storage.set_setting("overtime_rate_multiplier", "1.5")
    emp_id = _worker(storage, "H200", 200, "hourly", auto=False)
    # Default shift 09:30-18:30 = 9 h. Work 11 h = 2 h overtime.
    attendance_service.mark_manual(storage, employee_id=emp_id, work_date="2026-10-05", status="present",
                                   check_in="09:30:00", check_out="20:30:00")
    slip = _slip(storage, settings, emp_id)
    assert slip["earned_gross"] == 200 * 11            # every hour paid once
    assert slip["overtime_minutes"] == 120
    assert slip["overtime_pay"] == round(2 * 200 * 0.5, 2)  # premium only: total 1.5x, not 2.5x


def test_overtime_counts_for_esi_and_is_capped_per_day(storage, settings):
    storage.set_setting("statutory_deductions_enabled", "yes")
    storage.set_setting("overtime_enabled", "yes")
    storage.set_setting("overtime_rate_multiplier", "2")
    emp_id = _worker(storage, "M18K", 18000, "monthly")
    # Forgotten punch-out: 09:30 to 23:30 (14 h on a 9 h shift) -> capped at 4 h.
    attendance_service.mark_manual(storage, employee_id=emp_id, work_date="2026-10-05", status="present",
                                   check_in="09:30:00", check_out="23:30:00")
    slip = _slip(storage, settings, emp_id)
    assert slip["overtime_minutes"] == 240
    assert slip["overtime_pay"] > 0
    expected_esi = round(0.0075 * (slip["earned_gross"] + slip["overtime_pay"]), 2)
    assert slip["esi"] == expected_esi


def test_daily_half_day_is_paid_as_half_not_full(storage, settings):
    emp_id = _worker(storage, "DH800", 800, "daily", auto=False)
    attendance_service.mark_manual(storage, employee_id=emp_id, work_date="2026-10-05", status="present",
                                   check_in="09:30:00", check_out="18:30:00")
    attendance_service.mark_manual(storage, employee_id=emp_id, work_date="2026-10-06", status="half_day")
    # One full day plus one unpaid half day = 1.5 days, never 2.
    assert _slip(storage, settings, emp_id)["earned_gross"] == 1200.0


def test_two_way_attendance_fine_sync_on_payroll_and_waive(storage, settings):
    from app.services import deductions as ded_svc, payroll as pay_svc

    emp_id = _worker(storage, "FIN30K", 30000, "monthly")
    # 1. Stale ledger fine (like 19 Nov) that no longer exists in attendance
    ded_svc.add_deduction(
        storage, employee_id=emp_id, period="2026-10", category="late_fine",
        amount=50.0, reason="Old stale fine", work_date="2026-10-05",
    )
    # 2. Direct attendance fines (2 x 50 = 100) added via attendance without manual sync
    attendance_service.mark_manual(
        storage, employee_id=emp_id, work_date="2026-10-06", status="present", late_fine=50.0,
    )
    attendance_service.mark_manual(
        storage, employee_id=emp_id, work_date="2026-10-07", status="present", late_fine=50.0,
    )
    # 3. Waive one of them -> ledger must immediately drop from 100 to 50
    attendance_service.waive_fine(storage, employee_id=emp_id, work_date="2026-10-07", reason="Waived")

    # 4. Generate payroll -> auto-sync cleans stale 2026-10-05 and keeps only 2026-10-06 (50.0)
    pay_svc.generate_run(storage, settings, "2026-10")
    slip = next(s for s in pay_svc.list_slips(storage, "2026-10") if s["employee_id"] == emp_id)
    assert slip["late_fine"] == 50.0
    deds = ded_svc.employee_deductions_for_period(storage, emp_id, "2026-10")
    assert len(deds) == 1 and deds[0]["work_date"] == "2026-10-06" and deds[0]["amount"] == 50.0
