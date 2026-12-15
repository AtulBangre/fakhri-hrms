"""Tests for Attendance Reliability scoring with approved paid leave vs LOP and settings toggle."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi.testclient import TestClient

from app.services import employees as employees_service
from app.services import recognition
from tests.conftest import HR_PASSWORD, HR_USERNAME
from tests.helpers import csrf_of


def _seed_month_attendance(storage, emp_id: int, *, period: str, skip_dates: set[str]):
    year, month = map(int, period.split("-"))
    d = date(year, month, 1)
    while d.month == month:
        d_iso = d.isoformat()
        # Default week off is Sunday (weekday == 6)
        if d.weekday() != 6 and d_iso not in skip_dates:
            storage.execute(
                """
                INSERT INTO attendance (
                    employee_id, work_date, status, check_in, check_out,
                    worked_minutes, late_minutes, source, created_at, updated_at
                ) VALUES (?, ?, 'present', '09:30', '18:30', 480, 0, 'face', ?, ?)
                """,
                (emp_id, d_iso, f"{d_iso}T09:30:00", f"{d_iso}T18:30:00"),
            )
        d += timedelta(days=1)


def test_paid_leave_excused_by_default_lop_deducted_and_tie_breaker(app, storage, settings):
    period = "2026-11"
    # Employee C: present every working day
    emp_c = employees_service.create_employee(storage, {"code": "EMP001", "name": "Perfect Presence", "monthly_gross": 40000})
    # Employee A: approved paid leave Fri 2026-11-06 to Mon 2026-11-09 (includes Sunday 2026-11-08 -> 3 working days excused)
    emp_a = employees_service.create_employee(storage, {"code": "EMP002", "name": "Paid Leave User", "monthly_gross": 40000})
    # Employee B: approved unpaid (LOP) leave for 2 working days
    emp_b = employees_service.create_employee(storage, {"code": "EMP003", "name": "Unpaid LOP User", "monthly_gross": 40000})

    _seed_month_attendance(storage, emp_c, period=period, skip_dates=set())
    _seed_month_attendance(storage, emp_a, period=period, skip_dates={"2026-11-06", "2026-11-07", "2026-11-09"})
    _seed_month_attendance(storage, emp_b, period=period, skip_dates={"2026-11-10", "2026-11-11"})

    storage.execute(
        """
        INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at)
        VALUES (?, 'paid', '2026-11-06', '2026-11-09', 4, 'Family function', 'approved', '2026-11-01T10:00:00')
        """,
        (emp_a,),
    )
    storage.execute(
        """
        INSERT INTO leave_requests (employee_id, leave_type, from_date, to_date, days, reason, status, created_at)
        VALUES (?, 'unpaid', '2026-11-10', '2026-11-11', 2, 'Personal LOP', 'approved', '2026-11-01T10:00:00')
        """,
        (emp_b,),
    )

    rec = recognition.get_monthly_recognition(storage, settings, period=period, use_cache=False)
    by_id = rec["_candidates_by_id"]

    # Default setting ('no'): Paid leave does NOT reduce Attendance Reliability (35/35)
    assert by_id[emp_a]["breakdown"]["attendance"] == 35.0
    assert by_id[emp_a]["stats"]["paid_leave_days"] == 3
    assert by_id[emp_a]["stats"]["deduct_on_paid_leave"] is False

    # Unpaid (LOP) DOES reduce Attendance Reliability
    assert by_id[emp_b]["breakdown"]["attendance"] < 35.0

    # Tie-breaker: Employee C (more actual present days) ranks above Employee A
    assert by_id[emp_c]["score"] == by_id[emp_a]["score"] == 100.0
    assert by_id[emp_c]["rank"] < by_id[emp_a]["rank"]

    # Toggle setting to 'yes' via /settings -> cache clears and paid leave is deducted
    hr_client = TestClient(app)
    assert hr_client.post("/login", data={"username": HR_USERNAME, "password": HR_PASSWORD}, follow_redirects=False).status_code == 303
    csrf = csrf_of(hr_client, "/settings")
    save_res = hr_client.post(
        "/settings/values",
        data={"_csrf": csrf, "deduct_score_on_paid_leave": "yes"},
        follow_redirects=False,
    )
    assert save_res.status_code == 303

    rec_after = recognition.get_monthly_recognition(storage, settings, period=period, use_cache=True)
    assert rec_after["_candidates_by_id"][emp_a]["breakdown"]["attendance"] < 35.0
    assert rec_after["_candidates_by_id"][emp_a]["stats"]["deduct_on_paid_leave"] is True
