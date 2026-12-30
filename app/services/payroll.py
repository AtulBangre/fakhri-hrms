"""Payroll: monthly runs, loss-of-pay maths, payslips and CSV export.

The model is deliberately the familiar Indian payroll shape:

    per_day      = monthly_gross / basis_days        (calendar days, or a fixed 26)
    base_gross   = monthly_gross x employed_days / calendar_days   (joined / left mid-month)
    lop_days     = absent + unpaid leave + 0.5 x half days without paid leave + late penalty
    earned_gross = base_gross - lop_days x per_day
    net_pay      = earned_gross + bonus - (pf + esi + professional tax + tds + advance + other)

Attendance drives everything: any unmarked working day in the past counts as
absent (see ``attendance.effective_status``), which is why HR must close the
month's exceptions before finalising a run.

Lateness follows ``late_policy_mode``: tiered fines per late day (a payslip
deduction line), an automatic half day for very late arrivals, and/or the older
"every N late marks = half a day of LOP" rule (``lop_count_only`` / ``hybrid_both``).

Salary components come from ``salary_revisions`` — the row effective for the
period is used, so a mid-month raise is picked up the month it starts.

Income tax (TDS) comes from the employee's ``tax_profiles`` row for the financial
year (see ``services/tax.py``). Once HR/the CA confirms the annual figure, each
month deducts what is still outstanding divided by the months left, so a figure
confirmed in October is still fully recovered by March.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
from typing import Any

from ..config import Settings
from ..db import Storage, utcnow_iso
from .. import numfmt
from . import attendance as attendance_service
from . import employees as employees_service
from . import orgtime
from .csvsafe import csv_cell

RUN_STATUSES = ("draft", "finalized", "paid")


# --------------------------------------------------------------------- runs
def list_runs(storage: Storage) -> list[dict[str, Any]]:
    runs = storage.query(
        """
        SELECT r.*, COALESCE(p.slip_count, 0) AS slip_count
        FROM payroll_runs r
        LEFT JOIN (
            SELECT run_id, COUNT(*) AS slip_count
            FROM payslips
            GROUP BY run_id
        ) p ON p.run_id = r.id
        ORDER BY r.period DESC
        """
    )
    for run in runs:
        run["label"] = orgtime.month_label(run["period"])
        run["slip_count"] = int(run["slip_count"])
    return runs


def get_run(storage: Storage, period: str) -> dict[str, Any] | None:
    run = storage.query_one("SELECT * FROM payroll_runs WHERE period = ?", (period,))
    if run:
        run["label"] = orgtime.month_label(run["period"])
    return run


def basis_days_for(storage: Storage, period: str) -> int:
    basis = storage.get_setting("payroll_basis_days", "calendar")
    if basis.strip() == "26":
        return 26
    return orgtime.month_days(period)


#: Adjustments HR types onto a draft payslip; they survive a recalculation.
#: ``other_override`` / ``advance_override`` hold HR's own figure; NULL means the line
#: follows the deductions ledger / the loan EMI, so new ledger entries are picked up.
ADJUSTMENT_FIELDS = ("bonus", "other_override", "advance_override", "tds_override", "note",
                     "bonus_note", "advance_note", "other_deduction_note", "tds_note")


def _require_started(settings: Settings, period: str) -> None:
    """A month that has not begun has no attendance to pay for (PAY-04)."""
    if period > orgtime.period_of(orgtime.today(settings)):
        raise employees_service.ValidationError(
            f"Cannot generate payroll for {orgtime.month_label(period)} — that month has not started. "
            "Payroll can only be run for the current or a past month."
        )


def _require_closable(storage: Storage, settings: Settings, period: str) -> None:
    """Finalising/paying the current month waits for its last day (configurable)."""
    today = orgtime.today(settings)
    if period > orgtime.period_of(today):
        _require_started(settings, period)
    if period < orgtime.period_of(today):
        return
    last_day = orgtime.month_bounds(period)[1].day
    from_day = storage.get_int("payroll_finalise_from_day", 0) or last_day
    if today.day < min(from_day, last_day):
        raise employees_service.ValidationError(
            f"{orgtime.month_label(period)} is still running — it can be finalised from day "
            f"{min(from_day, last_day)} of the month. Keep it as a draft until then."
        )


def period_state(storage: Storage, settings: Settings, period: str) -> dict[str, Any]:
    """What the payroll screen may offer for a month: future, still running, or closable."""
    today = orgtime.today(settings)
    current = orgtime.period_of(today)
    last_day = orgtime.month_bounds(period)[1]
    from_day = min(storage.get_int("payroll_finalise_from_day", 0) or last_day.day, last_day.day)
    running = period == current
    return {
        "future": period > current,
        "running": running,
        "days_left": (last_day - today).days if running else 0,
        "closable": period < current or (running and today.day >= from_day),
        "closable_from": last_day.replace(day=from_day) if running else None,
    }


def _require_draft(run: dict[str, Any]) -> None:
    if run["status"] != "draft":
        raise employees_service.ValidationError(
            f"The {orgtime.month_label(run['period'])} run is {run['status']} and can no longer be recalculated."
        )


def salary_for_period(storage: Storage, employee_id: int, period: str) -> dict[str, Any]:
    """The salary revision in force for the month, with a safe fallback."""
    _, month_end = orgtime.month_bounds(period)
    revision = storage.query_one(
        """
        SELECT * FROM salary_revisions
        WHERE employee_id = ? AND effective_from <= ?
        ORDER BY effective_from DESC, id DESC LIMIT 1
        """,
        (employee_id, month_end.isoformat()),
    )
    if revision:
        month_start, _ = orgtime.month_bounds(period)
        if revision["effective_from"] > month_start.isoformat():
            # A raise that starts mid-month: weight each structure by its own days (PAY-12).
            return _blend_revisions(storage, employee_id, revision, period)
        return revision
    employee = employees_service.require_employee(storage, employee_id)
    return {
        "monthly_gross": float(employee.get("monthly_gross") or 0),
        "basic": 0.0, "hra": 0.0, "other_allowances": 0.0,
        "pf": 0.0, "esi": 0.0, "professional_tax": 0.0,
        "statutory_mode": "fixed",
        "effective_from": employee.get("joined_on"),
    }


def tds_for_period(storage: Storage, employee_id: int, period: str) -> float:
    """Income tax to deduct this month, from the FY tax profile (0 without one)."""
    fy = orgtime.fiscal_year(period)
    profile = storage.query_one(
        "SELECT confirmed_tds, monthly_tds FROM tax_profiles WHERE employee_id = ? AND fiscal_year = ?",
        (employee_id, fy),
    )
    if not profile:
        return 0.0
    if profile["confirmed_tds"] is None:
        return max(0.0, float(profile["monthly_tds"] or 0))

    months = orgtime.fiscal_year_months(fy)
    earlier = months[: months.index(period)]
    already = 0.0
    if earlier:
        marks = ",".join("?" for _ in earlier)
        already = float(storage.scalar(
            f"SELECT COALESCE(SUM(tds), 0) AS t FROM payslips WHERE employee_id = ? AND period IN ({marks})",
            (employee_id, *earlier),
        ))
    remaining_months = len(months) - len(earlier)
    return max(0.0, (float(profile["confirmed_tds"]) - already) / remaining_months)


#: Statutory limits used in "auto" mode (PAY-08).
PF_RATE, PF_WAGE_CEILING = 0.12, 15_000.0
ESI_RATE, ESI_GROSS_LIMIT = 0.0075, 21_000.0


def statutory_deductions(
    salary: dict[str, Any],
    monthly_gross: float,
    earned_gross: float,
    storage: Storage | None = None,
    *,
    esi_extra_wages: float = 0.0,
) -> tuple[float, float, float]:
    """PF, ESI and professional tax for the month, following the *earned* wages.

    If statutory deductions are disabled in company settings (default 'no'), returns (0.0, 0.0, 0.0).
    ``fixed`` mode pro-rates the amounts on the salary structure by the share of
    the month actually earned; ``auto`` mode computes 12% PF on earned basic (wage
    ceiling ₹15,000) and 0.75% ESI on earned gross while gross is within ₹21,000.
    Professional tax is a flat slab and is only charged when something was earned.
    """
    if storage is not None and storage.get_setting("statutory_deductions_enabled", "no") == "no":
        return 0.0, 0.0, 0.0

    share = (earned_gross / monthly_gross) if monthly_gross else 0.0
    professional_tax = float(salary.get("professional_tax") or 0) if earned_gross > 0 else 0.0
    if salary.get("statutory_mode") == "auto":
        basic = float(salary.get("basic") or 0) or monthly_gross * 0.5
        pf = PF_RATE * min(basic * share, PF_WAGE_CEILING)
        # ESI counts overtime as wages (PF does not); eligibility follows the contracted monthly gross.
        esi = ESI_RATE * (earned_gross + max(0.0, esi_extra_wages)) if monthly_gross <= ESI_GROSS_LIMIT else 0.0
    else:
        pf = float(salary.get("pf") or 0) * share
        esi = float(salary.get("esi") or 0) * share
    # never deduct more than was earned
    payable = earned_gross + max(0.0, esi_extra_wages)
    pf = min(pf, earned_gross)
    esi = min(esi, max(0.0, payable - pf))
    professional_tax = min(professional_tax, max(0.0, payable - pf - esi))
    return round(pf, 2), round(esi, 2), round(professional_tax, 2)


def approved_claims(storage: Storage, employee_id: int, period: str) -> list[dict[str, Any]]:
    """Approved, not-yet-paid expense claims dated up to the end of the period (PAY-14)."""
    _, month_end = orgtime.month_bounds(period)
    run = get_run(storage, period)
    return storage.query(
        "SELECT id, amount FROM expense_claims WHERE employee_id = ? AND status = 'approved' "
        "AND expense_date <= ? AND (payroll_run_id IS NULL OR payroll_run_id = ?) ORDER BY id",
        (employee_id, month_end.isoformat(), run["id"] if run else -1),
    )


def _settle(earned: float, bonus: float, reimbursement: float, deductions: float,
            arrears: float = 0.0) -> dict[str, float]:
    """Net pay rounded to the rupee, keeping the rounding so totals reconcile (PAY-09)."""
    raw = earned + bonus + float(arrears or 0) + reimbursement - deductions
    net = float(round(raw))
    return {"net_pay": net, "rounding": round(net - raw, 2)}


def _blend_revisions(storage: Storage, employee_id: int, latest: dict[str, Any], period: str) -> dict[str, Any]:
    month_start, month_end = orgtime.month_bounds(period)
    month_days = (month_end - month_start).days + 1
    revisions = storage.query(
        "SELECT * FROM salary_revisions WHERE employee_id = ? AND effective_from <= ? "
        "ORDER BY effective_from, id",
        (employee_id, month_end.isoformat()),
    )
    # one structure per day: the latest revision effective on or before it
    weights: dict[int, int] = {}
    by_id = {rev["id"]: rev for rev in revisions}
    for offset in range(month_days):
        day = (month_start + timedelta(days=offset)).isoformat()
        active = [rev for rev in revisions if rev["effective_from"] <= day]
        if active:
            weights[active[-1]["id"]] = weights.get(active[-1]["id"], 0) + 1
    covered = sum(weights.values())
    if covered == 0 or len(weights) == 1:
        return latest
    blended = dict(latest)
    for field in ("monthly_gross", "basic", "hra", "other_allowances", "pf", "esi", "professional_tax"):
        blended[field] = sum(float(by_id[rid][field] or 0) * days for rid, days in weights.items()) / covered
    blended["split_note"] = ", ".join(
        f"{orgtime.human_date(by_id[rid]['effective_from'])}: {days} day(s) at {numfmt.group(float(by_id[rid]['monthly_gross']))}"
        for rid, days in weights.items()
    )
    return blended


def _setting_or_default(value: Any, default: float) -> float:
    """``0`` is a real choice (no retention), so only a missing value falls back to the default."""
    if value is None or str(value).strip() == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _shift_minutes(storage: Storage, employee: dict[str, Any]) -> int:
    """Length of the employee's shift in minutes (overnight shifts handled; 8 h if unknown)."""
    shift = orgtime.shift_for(storage, employee)
    s_in = orgtime.parse_clock(shift.get("start_time"))
    s_out = orgtime.parse_clock(shift.get("end_time"))
    if not (s_in and s_out):
        return 480
    minutes = (s_out.hour * 60 + s_out.minute) - (s_in.hour * 60 + s_in.minute)
    return minutes + 1440 if minutes <= 0 else minutes


def _overtime(storage: Storage, employee: dict[str, Any], period: str, wage_type: str,
              per_day: float, shift_minutes: int) -> tuple[float, int]:
    """Overtime pay and minutes for the month.

    * Only minutes beyond the shift plus the threshold count, capped per day
      (``overtime_max_hours_per_day``, default 4) and per month
      (``overtime_max_hours_per_month``, 0 = no cap), so a forgotten punch-out
      cannot turn into a night of paid overtime.
    * Hourly workers are already paid for every worked minute, so they get only the
      premium part (multiplier minus 1), never the hour twice.
    """
    if storage.get_setting("overtime_enabled", "no") != "yes" or per_day <= 0 or shift_minutes <= 0:
        return 0.0, 0
    ot_mult = max(1.0, _setting_or_default(storage.get_setting("overtime_rate_multiplier", "1.5"), 1.5))
    day_cap = max(0.0, _setting_or_default(storage.get_setting("overtime_max_hours_per_day", "4"), 4.0)) * 60
    month_cap = max(0.0, _setting_or_default(storage.get_setting("overtime_max_hours_per_month", "0"), 0.0)) * 60
    shift = orgtime.shift_for(storage, employee)
    threshold = int(shift.get("overtime_min_minutes") or 30)
    m_start, m_end = orgtime.month_bounds(period)
    rows = storage.query(
        "SELECT worked_minutes FROM attendance WHERE employee_id = ? AND work_date BETWEEN ? AND ? AND worked_minutes > ?",
        (employee["id"], m_start.isoformat(), m_end.isoformat(), shift_minutes + threshold),
    )
    minutes = 0.0
    for r in rows:
        extra = float(r["worked_minutes"]) - shift_minutes
        minutes += min(extra, day_cap) if day_cap else extra
    if month_cap:
        minutes = min(minutes, month_cap)
    if minutes <= 0:
        return 0.0, 0
    hourly_rate = per_day / (shift_minutes / 60.0)
    multiplier = (ot_mult - 1.0) if wage_type == "hourly" else ot_mult
    return round((minutes / 60.0) * hourly_rate * multiplier, 2), int(minutes)


def compute_slip(storage: Storage, settings: Settings, employee: dict[str, Any], period: str) -> dict[str, Any]:
    """Pure calculation for one employee-month (no writes)."""
    basis_days = basis_days_for(storage, period)
    summary = attendance_service.employee_month_summary(storage, settings, employee["id"], period)
    salary = salary_for_period(storage, employee["id"], period)
    monthly_gross = float(salary.get("monthly_gross") or 0)
    per_day = monthly_gross / basis_days if basis_days else 0.0

    figures = attendance_service.pay_figures(
        summary, int(summary["late_marks"]), orgtime.late_marks_rule(storage)
    )
    present_days = figures["present_days"]
    paid_leave_days = figures["paid_leave_days"]
    late_lop_days = figures["late_lop_days"]
    lop_days = figures["lop_days"]
    # Joined or left mid-month: pay only the employed share of the month (PAY-03).
    month_days = orgtime.month_days(period)
    wage_type = str(employee.get("wage_type") or "monthly").strip().lower()
    shift_minutes = _shift_minutes(storage, employee)
    # For daily and hourly workers the salary field holds the *rate*. Statutory rules
    # (ESI eligibility, PT slab, PF basic fallback) need a monthly figure, so they get
    # the full-month equivalent, never the raw rate.
    statutory_monthly = monthly_gross
    if wage_type == "daily":
        per_day = monthly_gross
        # present_days already counts each half day as 0.5 and paid_leave_days adds the paid
        # half of a half-day leave, so half days must not be added again here.
        paid_units = max(0.0, present_days + paid_leave_days - late_lop_days)
        base_gross = round(per_day * paid_units, 2)
        earned_gross = base_gross
        statutory_monthly = monthly_gross * basis_days
    elif wage_type == "hourly":
        per_day = monthly_gross * (shift_minutes / 60.0)
        base_gross = round(monthly_gross * (float(summary["worked_minutes"]) / 60.0), 2)
        earned_gross = base_gross
        statutory_monthly = per_day * basis_days
    else:
        employed_share = min(1.0, summary["employed_days"] / month_days) if month_days else 0.0
        base_gross = monthly_gross * employed_share
        earned_gross = max(0.0, base_gross - lop_days * per_day)

    overtime_pay, overtime_minutes = _overtime(storage, employee, period, wage_type, per_day, shift_minutes)
    stat_salary = salary if wage_type == "monthly" else {**salary, "monthly_gross": statutory_monthly}
    pf, esi, professional_tax = statutory_deductions(
        stat_salary, statutory_monthly, earned_gross, storage=storage, esi_extra_wages=overtime_pay
    )
    # Tax can only come out of pay that was actually earned this month.
    tds = min(tds_for_period(storage, employee["id"], period),
              max(0.0, earned_gross - pf - esi - professional_tax))

    # Active deductions from the monthly deductions ledger
    from . import deductions as deductions_service
    active_deductions = deductions_service.employee_deductions_for_period(storage, employee["id"], period)
    ledger_late_fines = sum(float(d["amount"]) for d in active_deductions if d["category"] == "late_fine")
    has_ledger_late = int(storage.scalar(
        "SELECT COUNT(*) FROM monthly_deductions WHERE employee_id = ? AND period = ? AND category = 'late_fine'",
        (employee["id"], period),
        0,
    ) or 0) > 0
    effective_late_fine = ledger_late_fines if has_ledger_late else float(summary.get("late_fines") or 0)

    ledger_other_deductions = sum(float(d["amount"]) for d in active_deductions if d["category"] != "late_fine")
    other_notes = "; ".join(f"{d['category'].replace('_', ' ').title()}: {d['reason']}" for d in active_deductions if d["category"] != "late_fine")

    # late-arrival fines, never more than the month can carry
    late_fine = min(effective_late_fine, max(0.0, earned_gross - pf - esi - professional_tax - tds))
    other_deduction = min(ledger_other_deductions, max(0.0, earned_gross - pf - esi - professional_tax - tds - late_fine))

    # Salary Retention Fund (Monthly Gross based fixed deduction for initial X months)
    retention_amount = 0.0
    retention_month_num = 0
    if employee.get("retention_enabled"):
        percent = _setting_or_default(employee.get("retention_percent"), 20.0)
        max_months = int(_setting_or_default(employee.get("retention_months"), 3))
        prev_slips = storage.query(
            """
            SELECT COUNT(*) AS count
            FROM payslips p
            WHERE p.employee_id = ?
              AND p.retention_amount > 0
              AND p.period < ?
              AND p.status != 'on_hold'
            """,
            (employee["id"], period),
        )
        months_done = prev_slips[0]["count"] if prev_slips else 0
        if months_done < max_months:
            retention_month_num = months_done + 1
            fixed_deduct = round(monthly_gross * (percent / 100.0), 2)
            retention_amount = min(fixed_deduct, max(0.0, earned_gross - pf - esi - professional_tax - tds - late_fine - other_deduction))

    total_deductions = pf + esi + professional_tax + tds + late_fine + other_deduction + retention_amount
    claims = approved_claims(storage, employee["id"], period)

    return {
        "period": period,
        "basis_days": basis_days,
        "present_days": round(present_days, 2),
        "half_days": round(float(summary["half_days"]), 2),
        "paid_leave_days": round(paid_leave_days, 2),
        "unpaid_leave_days": round(float(summary["unpaid_leave"]), 2),
        "absent_days": round(float(summary["absent"]), 2),
        "late_marks": int(summary["late_marks"]),
        "employed_days": int(summary["employed_days"]),
        "not_employed_days": month_days - int(summary["employed_days"]),
        "late_lop_days": round(late_lop_days, 2),
        "lop_days": round(lop_days, 2),
        "monthly_gross": round(monthly_gross, 2),
        "per_day_rate": round(per_day, 2),
        "earned_gross": round(earned_gross, 2),
        "pf": round(pf, 2),
        "esi": round(esi, 2),
        "professional_tax": round(professional_tax, 2),
        "tds": round(tds, 2),
        "late_fine": round(late_fine, 2),
        "other_deduction": round(other_deduction, 2),
        "other_deduction_note": other_notes or None,
        "retention_amount": round(retention_amount, 2),
        "retention_month_num": retention_month_num,
        "total_deductions": round(total_deductions, 2),
        "reimbursement": round(sum(float(c["amount"]) for c in claims), 2),
        "overtime_pay": round(overtime_pay, 2),
        "overtime_minutes": int(overtime_minutes),
        "claim_ids": [c["id"] for c in claims],
        **_settle(earned_gross, overtime_pay, sum(float(c["amount"]) for c in claims), total_deductions),
        "worked_minutes": int(summary["worked_minutes"]),
        "salary_effective_from": salary.get("effective_from"),
    }


HISTORICAL_RUN_NOTE = "Historical payroll import"


def calculate_arrears_for_period(
    storage: Storage, settings: Settings, employee_id: int, current_period: str
) -> tuple[float, list[dict[str, Any]]]:
    """Back-dated raise differences still owed for finalised months before ``current_period``.

    A month owes arrears only when a salary revision covering it was **saved after that
    month's run was finalised** (a genuine back-dated raise). Historical-import runs are
    never considered, and whatever earlier runs already paid for a month (the
    ``salary_arrears_paid`` ledger) is subtracted, so the amount is the same however
    often a draft is recalculated, and a second raise pays only the new difference.

    Returns ``(total, [{"period", "amount", "label"}, ...])``.
    """
    slips = storage.query(
        """
        SELECT p.period, p.earned_gross, p.basis_days, p.lop_days, p.monthly_gross,
               COALESCE(r.finalized_at, r.paid_at, r.generated_at) AS closed_at
        FROM payslips p JOIN payroll_runs r ON r.id = p.run_id
        WHERE p.employee_id = ? AND p.period < ? AND r.status IN ('finalized', 'paid')
          AND COALESCE(r.note, '') != ?
        ORDER BY p.period ASC
        """,
        (employee_id, current_period, HISTORICAL_RUN_NOTE),
    )
    total = 0.0
    lines: list[dict[str, Any]] = []
    for slip in slips:
        period = slip["period"]
        month_start, month_end = orgtime.month_bounds(period)
        backdated = storage.query_one(
            "SELECT 1 AS ok FROM salary_revisions WHERE employee_id = ? AND effective_from <= ? "
            "AND created_at >= ? LIMIT 1",  # same-second saves count as "after" (timestamps are to the second)
            (employee_id, month_end.isoformat(), slip["closed_at"] or ""),
        )
        if backdated is None:
            continue
        salary = salary_for_period(storage, employee_id, period)
        new_monthly = float(salary.get("monthly_gross") or 0)
        if new_monthly <= float(slip["monthly_gross"] or 0):
            continue
        basis_days = slip["basis_days"] or basis_days_for(storage, period)
        per_day = new_monthly / basis_days if basis_days else 0.0
        summary = attendance_service.employee_month_summary(storage, settings, employee_id, period)
        month_days = orgtime.month_days(period)
        employed_share = min(1.0, summary["employed_days"] / month_days) if month_days else 0.0
        new_earned = max(0.0, new_monthly * employed_share - float(slip["lop_days"] or 0) * per_day)
        already = float(storage.scalar(
            "SELECT COALESCE(SUM(amount), 0) AS t FROM salary_arrears_paid WHERE employee_id = ? AND for_period = ?",
            (employee_id, period), 0,
        ) or 0)
        due = round(new_earned - float(slip["earned_gross"] or 0) - already, 2)
        if due >= 1.0:
            total += due
            lines.append({"period": period, "amount": due,
                          "label": f"Arrears ({orgtime.month_label(period)}) ₹{numfmt.group(due)}"})
    return round(total, 2), lines


_LEGACY_ARREARS_LABEL = re.compile(r"Arrears \(([A-Za-z]+ \d{4})\) ₹([\d,]+)")


def repair_legacy_arrears(storage: Storage) -> dict[str, int]:
    """One-time, idempotent clean-up of arrears written by the release before the ledger.

    That release added arrears into ``bonus`` and appended "Arrears (October 2026) ₹10,000"
    to ``bonus_note`` on **every** recalculation, so one label stands for each addition.

    * Draft runs: take exactly the labelled amounts back out of the bonus, drop the labels and
      recompute net pay. The next recalculation then shows arrears on their own line, once.
    * Finalised / paid runs: that money was really paid, so book it in
      ``salary_arrears_paid``; otherwise the next payroll would pay it again.
    """
    from datetime import datetime as _dt

    fixed = {"drafts": 0, "booked": 0}
    rows = storage.query(
        "SELECT p.*, r.status AS run_status FROM payslips p JOIN payroll_runs r ON r.id = p.run_id "
        "WHERE p.bonus_note LIKE '%Arrears (%'"
    )
    for slip in rows:
        labels = _LEGACY_ARREARS_LABEL.findall(slip["bonus_note"] or "")
        if not labels:
            continue
        per_period: dict[str, float] = {}
        for month_label, amount in labels:
            try:
                period = _dt.strptime(month_label, "%B %Y").strftime("%Y-%m")
            except ValueError:
                continue
            per_period[period] = per_period.get(period, 0.0) + float(amount.replace(",", ""))
        total = round(sum(per_period.values()), 2)
        if slip["run_status"] == "draft":
            def strip(text: str | None) -> str | None:
                parts = [part for part in (text or "").split(" · ") if part and not _LEGACY_ARREARS_LABEL.fullmatch(part.strip())]
                return " · ".join(parts) or None
            bonus = max(0.0, round(float(slip["bonus"] or 0) - total, 2))
            settled = _settle(float(slip["earned_gross"] or 0), bonus, float(slip.get("reimbursement") or 0),
                              float(slip["total_deductions"] or 0), float(slip.get("arrears") or 0))
            storage.execute(
                "UPDATE payslips SET bonus = ?, bonus_note = ?, note = ?, net_pay = ?, rounding = ?, updated_at = ? "
                "WHERE id = ?",
                (bonus, strip(slip["bonus_note"]), strip(slip["note"]), settled["net_pay"], settled["rounding"],
                 utcnow_iso(), slip["id"]),
            )
            _recompute_totals(storage, slip["run_id"])
            fixed["drafts"] += 1
        elif not storage.query_one("SELECT 1 AS ok FROM salary_arrears_paid WHERE paid_slip_id = ? LIMIT 1",
                                   (slip["id"],)):
            now = utcnow_iso()
            for period, amount in per_period.items():
                storage.execute(
                    "INSERT INTO salary_arrears_paid (employee_id, for_period, amount, paid_run_id, paid_slip_id, "
                    "created_at) VALUES (?,?,?,?,?,?)",
                    (slip["employee_id"], period, amount, slip["run_id"], slip["id"], now),
                )
            fixed["booked"] += 1
    if fixed["drafts"] or fixed["booked"]:
        storage.audit(actor="system", action="repair_legacy_arrears", entity="payroll",
                      detail=f"drafts cleaned={fixed['drafts']} finalised slips booked={fixed['booked']}")
    return fixed


def _record_arrears(storage: Storage, run_id: int, slip: dict[str, Any], *, in_tx: bool = False) -> None:
    """Book the arrears a finalised payslip pays, so later runs never pay them again."""
    if not float(slip.get("arrears") or 0):
        return
    if storage.query_one("SELECT 1 AS ok FROM salary_arrears_paid WHERE paid_slip_id = ? LIMIT 1", (slip["id"],)):
        return
    try:
        detail = json.loads(slip.get("arrears_detail") or "[]")
    except ValueError:
        detail = []
    now = utcnow_iso()
    exec_fn = storage.execute_tx if in_tx else storage.execute
    for item in detail:
        exec_fn(
            "INSERT INTO salary_arrears_paid (employee_id, for_period, amount, paid_run_id, paid_slip_id, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (slip["employee_id"], item["period"], float(item["amount"]), run_id, slip["id"], now),
        )


def _reverse_arrears(storage: Storage, run_id: int, slip_id: int | None = None) -> None:
    """Forget arrears a run (or one payslip) booked; joins the caller's transaction."""
    if slip_id is None:
        storage.execute_tx("DELETE FROM salary_arrears_paid WHERE paid_run_id = ?", (run_id,))
    else:
        storage.execute_tx("DELETE FROM salary_arrears_paid WHERE paid_run_id = ? AND paid_slip_id = ?",
                           (run_id, slip_id))


def is_intern_or_trainee(employment_type: str | None) -> bool:
    return (employment_type or "").strip().lower() in ("intern", "trainee")


def intern_payslip_mode(storage: Storage) -> str:
    mode = (storage.get_setting("intern_payslip_mode", "off") or "off").strip().lower()
    return mode if mode in ("off", "stipend_statement", "full_payslip") else "off"


def intern_payslip_allowed(storage: Storage, employment_type: str | None) -> bool:
    if not is_intern_or_trainee(employment_type):
        return True
    return intern_payslip_mode(storage) != "off"


def fnf_paid_months(storage: Storage) -> dict[int, set[str]]:
    """Months whose salary was already paid in a settled full & final statement, per employee."""
    paid: dict[int, set[str]] = {}
    for row in storage.query(
        "SELECT employee_id, fnf_snapshot FROM employee_exits WHERE status = 'settled' AND fnf_snapshot IS NOT NULL"
    ):
        try:
            snapshot = json.loads(row["fnf_snapshot"])
        except (TypeError, ValueError):
            continue
        months = paid.setdefault(row["employee_id"], set())
        if snapshot.get("salary_months") is not None:
            months.update(snapshot["salary_months"])
            continue
        # statements settled before salary_months existed: read the "Salary March 2026" lines
        for line in snapshot.get("earnings") or []:
            label = str(line.get("label") or "")
            if label.startswith("Salary "):
                try:
                    months.add(datetime.strptime(label[7:], "%B %Y").strftime("%Y-%m"))
                except ValueError:
                    continue
    return paid


def _require_not_paid_in_fnf(storage: Storage, slips: list[dict[str, Any]]) -> None:
    """Refuse to release a payslip for a month the full & final statement already paid."""
    paid = fnf_paid_months(storage)
    clash = [slip["employee_id"] for slip in slips if slip["period"] in paid.get(slip["employee_id"], ())]
    if not clash:
        return
    marks = ",".join("?" for _ in clash)
    names = ", ".join(row["name"] for row in storage.query(
        f"SELECT name FROM employees WHERE id IN ({marks}) ORDER BY name", clash))
    raise employees_service.ValidationError(
        f"{names}: this month's salary was already paid in the full & final settlement. "
        "Recalculate the payroll to remove the duplicate payslip."
    )


def generate_run(
    storage: Storage,
    settings: Settings,
    period: str,
    *,
    actor: str | None = None,
    include_inactive: bool = False,
    reset_adjustments: bool = False,
) -> dict[str, Any]:
    """Create or refresh the draft run for a month, recomputing every payslip.

    Recalculating keeps HR's adjustments (bonus, advance, other deduction, TDS
    override, note) unless ``reset_adjustments`` is set.
    """
    try:
        orgtime.month_bounds(period)  # validates the period string
    except (ValueError, TypeError) as exc:
        raise employees_service.ValidationError("Period must look like 2026-10.") from exc
    _require_started(settings, period)

    month_bounds = orgtime.month_bounds(period)
    month_start, month_end = month_bounds[0].isoformat(), month_bounds[1].isoformat()
    if include_inactive:
        staff = storage.query("SELECT * FROM employees ORDER BY name COLLATE NOCASE")
    else:
        # B13: Include all active employees plus inactive employees who worked during this month
        staff = storage.query(
            "SELECT * FROM employees WHERE (status = 'active' OR joined_on <= ?) "
            "AND (status = 'active' OR id IN (SELECT DISTINCT employee_id FROM attendance WHERE work_date BETWEEN ? AND ?)) "
            "ORDER BY name COLLATE NOCASE",
            (month_end, month_start, month_end),
        )
    # Someone settled through F&F before this month started is never paid again (EXIT-02).
    settled = {
        row["employee_id"] for row in storage.query(
            "SELECT employee_id FROM employee_exits WHERE status = 'settled' AND last_working_day < ?",
            (month_start,),
        )
    }
    # ... nor for a month (usually the leaving month) that the F&F statement itself paid.
    in_fnf = fnf_paid_months(storage)
    staff = [person for person in staff
             if person["id"] not in settled and period not in in_fnf.get(person["id"], ())]

    existing_run = get_run(storage, period)
    if existing_run:
        _require_draft(existing_run)
    from . import deductions as deductions_service
    deductions_service.sync_attendance_fines(storage, period, actor=actor)

    # Pre-compute read-only slips, loans, and arrears outside Storage._lock so
    # concurrent web requests are never blocked while payroll runs.
    month_end = orgtime.month_bounds(period)[1].isoformat()
    precomputed: list[tuple[dict[str, Any], dict[str, Any], int | None, float, str | None]] = []
    for employee in staff:
        calc = compute_slip(storage, settings, employee, period)
        active_loans = storage.query(
            "SELECT * FROM employee_loans WHERE employee_id = ? AND status = 'active' AND remaining_balance > 0 "
            "AND (disbursed_on IS NULL OR disbursed_on <= ?) ORDER BY id ASC",
            (employee["id"], month_end),
        )
        loan_id = None
        loan_emi = 0.0
        loan_note = None
        if active_loans:
            loan_id = active_loans[0]["id"]
            note_parts: list[str] = []
            for l_row in active_loans:
                emi = round(min(float(l_row["monthly_emi"]), float(l_row["remaining_balance"])), 2)
                if emi > 0:
                    loan_emi = round(loan_emi + emi, 2)
                    note_parts.append(
                        f"Loan #{l_row['id']} ({l_row['loan_type'].replace('_', ' ').title()}) EMI: ₹{numfmt.group(emi)}"
                    )
            loan_note = " · ".join(note_parts) or None
        arrears_amt, arrears_lines = calculate_arrears_for_period(storage, settings, employee["id"], period)
        calc["arrears"] = arrears_amt
        calc["arrears_note"] = " · ".join(line["label"] for line in arrears_lines) or None
        calc["arrears_detail"] = json.dumps(
            [{"period": line["period"], "amount": line["amount"]} for line in arrears_lines]
        ) if arrears_lines else None
        precomputed.append((employee, calc, loan_id, loan_emi, loan_note))

    with storage.transaction():
        from . import payslip_templates as tpl_service
        default_tpl = tpl_service.get_default_template(storage)
        default_tpl_id = default_tpl["id"] if default_tpl else None
        run = get_run(storage, period)
        kept: dict[int, dict[str, Any]] = {}
        holds: dict[int, dict[str, Any]] = {}
        if run:
            _require_draft(run)
            rows = storage.query(
                f"SELECT employee_id, status, hold_reason, payslip_number, template_id, {', '.join(ADJUSTMENT_FIELDS)} FROM payslips WHERE run_id = ?",
                (run["id"],),
            )
            # a hold is a decision about the person, not an amount: it survives a reset too
            holds = {row["employee_id"]: row for row in rows}
            if not reset_adjustments:
                kept = {row["employee_id"]: row for row in rows}
            # repayments / arrears recorded by an earlier finalisation point at these payslips
            _reverse_loan_recoveries(storage, run["id"])
            _reverse_arrears(storage, run["id"])
            storage.execute_tx("DELETE FROM payslips WHERE run_id = ?", (run["id"],))
            storage.execute_tx(
                "UPDATE expense_claims SET payroll_run_id = NULL WHERE payroll_run_id = ? AND status = 'approved'",
                (run["id"],),
            )
            storage.execute_tx(
                "UPDATE payroll_runs SET basis_days = ?, generated_at = ?, note = NULL WHERE id = ?",
                (basis_days_for(storage, period), utcnow_iso(), run["id"]),
            )
        else:
            cursor = storage.execute_tx(
                "INSERT INTO payroll_runs (period, status, basis_days, generated_at) VALUES (?, 'draft', ?, ?)",
                (period, basis_days_for(storage, period), utcnow_iso()),
            )
            run = {"id": int(cursor.lastrowid), "period": period, "status": "draft",
                   "basis_days": basis_days_for(storage, period)}

        now = utcnow_iso()
        for employee, calc, loan_id, loan_emi, loan_note in precomputed:

            _apply_adjustments(calc, kept.get(employee["id"]), loan_emi=loan_emi, loan_note=loan_note)
            emp_hold_row = holds.get(employee["id"]) or {}
            emp_status = "on_hold" if emp_hold_row.get("status") == "on_hold" else "draft"
            emp_hold = emp_hold_row.get("hold_reason") if emp_status == "on_hold" else None
            slip_number = (
                (emp_hold_row.get("payslip_number") or tpl_service.allocate_payslip_number(
                    storage, period=period, emp_code=employee.get("code") or "", in_tx=True
                ))
                if intern_payslip_allowed(storage, employee.get("employment_type"))
                else None
            )
            slip_tpl_id = emp_hold_row.get("template_id") or default_tpl_id

            storage.execute_tx(
                """
                INSERT INTO payslips (run_id, employee_id, period, basis_days, present_days, paid_leave_days,
                                      lop_days, monthly_gross, per_day_rate, earned_gross, pf, esi,
                                      professional_tax, tds, total_deductions, net_pay, created_at, updated_at,
                                      bonus, advance, other_deduction, tds_override, note, reimbursement, rounding,
                                      late_fine, status, hold_reason, loan_id, loan_emi, advance_note, other_deduction_note,
                                      retention_amount, retention_month_num, other_override, advance_override,
                                      bonus_note, tds_note, arrears, arrears_note, arrears_detail, employed_days,
                                      template_id, payslip_number, overtime_pay)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    run["id"], employee["id"], period, calc["basis_days"], calc["present_days"],
                    calc["paid_leave_days"], calc["lop_days"], calc["monthly_gross"], calc["per_day_rate"],
                    calc["earned_gross"], calc["pf"], calc["esi"], calc["professional_tax"],
                    calc["tds"], calc["total_deductions"], calc["net_pay"], now, now,
                    calc["bonus"], calc["advance"], calc["other_deduction"], calc["tds_override"], calc["note"],
                    calc["reimbursement"], calc["rounding"], calc["late_fine"],
                    emp_status, emp_hold, loan_id, loan_emi, calc.get("advance_note"), calc.get("other_deduction_note"),
                    calc.get("retention_amount", 0.0), calc.get("retention_month_num", 0),
                    calc.get("other_override"), calc.get("advance_override"),
                    calc.get("bonus_note"), calc.get("tds_note"),
                    calc.get("arrears", 0.0), calc.get("arrears_note"), calc.get("arrears_detail"),
                    calc.get("employed_days"),
                    slip_tpl_id, slip_number, calc.get("overtime_pay", 0.0),
                ),
            )
            if calc["claim_ids"]:
                marks = ",".join("?" for _ in calc["claim_ids"])
                storage.execute_tx(
                    f"UPDATE expense_claims SET payroll_run_id = ? WHERE id IN ({marks})",
                    (run["id"], *calc["claim_ids"]),
                )

        row = storage.query_one(
            """
            SELECT COALESCE(SUM(earned_gross),0) AS gross, COALESCE(SUM(total_deductions),0) AS deductions,
                   COALESCE(SUM(net_pay),0) AS net, COUNT(*) AS n
            FROM payslips WHERE run_id = ?
            """,
            (run["id"],),
        ) or {}
        storage.execute_tx(
            "UPDATE payroll_runs SET total_gross = ?, total_deductions = ?, total_net = ? WHERE id = ?",
            (round(row.get("gross", 0), 2), round(row.get("deductions", 0), 2), round(row.get("net", 0), 2), run["id"]),
        )

    kept_count = sum(
        1 for row in kept.values()
        if row.get("bonus") or row.get("note")
        or any(row.get(f) is not None for f in ("other_override", "advance_override", "tds_override"))
    )
    storage.audit(actor=actor, action="generate_payroll", entity="payroll_run", entity_id=run["id"],
                  detail=f"{period}: {len(staff)} payslip(s), {kept_count} kept adjustments")
    refreshed = get_run(storage, period)
    assert refreshed is not None
    refreshed["kept_adjustments"] = kept_count
    return refreshed


REDUCED_NOTE = "recovery reduced to fit this month's pay"


def _apply_adjustments(calc: dict[str, Any], kept: dict[str, Any] | None, *,
                       loan_emi: float = 0.0, loan_note: str | None = None) -> None:
    """Fold HR's saved adjustments into a freshly computed slip.

    * other deduction: HR's override if set, else the deductions ledger (``calc``).
    * advance: HR's override if set, else the loan EMI for the month.
    Both are cut back so the slip never pays out less than zero.
    """
    kept = kept or {}
    bonus = float(kept.get("bonus") or 0)

    other_override = kept.get("other_override")
    if other_override is not None:
        other = float(other_override)
        other_note = kept.get("other_deduction_note") or calc.get("other_deduction_note")
    else:
        other = float(calc.get("other_deduction") or 0)
        other_note = calc.get("other_deduction_note")

    advance_override = kept.get("advance_override")
    if advance_override is not None:
        advance = float(advance_override)
        advance_note = kept.get("advance_note") or (loan_note if advance else None)
    else:
        advance = float(loan_emi or 0)
        advance_note = loan_note if advance else None

    override = kept.get("tds_override")
    tds = float(override) if override is not None else calc["tds"]
    # never stack the automatic "reduced" remark on every recalculation
    note = kept.get("note")
    if note:
        note = note.replace(" · " + REDUCED_NOTE, "").replace(REDUCED_NOTE, "").strip() or None
    arrears = float(calc.get("arrears") or 0)
    overtime = float(calc.get("overtime_pay") or 0)
    statutory = calc["pf"] + calc["esi"] + calc["professional_tax"] + tds + calc.get("late_fine", 0.0) + calc.get("retention_amount", 0.0)
    available = calc["earned_gross"] + overtime + bonus + arrears + calc["reimbursement"] - statutory
    if advance + other > max(0.0, available) + 0.005:
        # attendance changed since HR typed these: recover only what this month can carry
        excess = advance + other - max(0.0, available)
        cut_other = min(other, excess)
        other -= cut_other
        advance = max(0.0, advance - (excess - cut_other))
        note = ((note + " · ") if note else "") + REDUCED_NOTE
    total = statutory + advance + other
    calc.update(
        bonus=bonus, advance=round(advance, 2), other_deduction=round(other, 2),
        other_deduction_note=other_note, advance_note=advance_note, tds=round(tds, 2),
        tds_override=override, note=note, total_deductions=round(total, 2),
        other_override=other_override, advance_override=advance_override,
        bonus_note=kept.get("bonus_note"), tds_note=kept.get("tds_note"),
        **_settle(calc["earned_gross"], overtime + bonus, calc["reimbursement"], total, arrears),
    )


def _recompute_totals(storage: Storage, run_id: int) -> None:
    row = storage.query_one(
        """
        SELECT COALESCE(SUM(earned_gross),0) AS gross, COALESCE(SUM(total_deductions),0) AS deductions,
               COALESCE(SUM(net_pay),0) AS net, COUNT(*) AS n
        FROM payslips WHERE run_id = ?
        """,
        (run_id,),
    ) or {}
    storage.execute(
        "UPDATE payroll_runs SET total_gross = ?, total_deductions = ?, total_net = ? WHERE id = ?",
        (round(row.get("gross", 0), 2), round(row.get("deductions", 0), 2), round(row.get("net", 0), 2), run_id),
    )


def update_slip(
    storage: Storage,
    slip_id: int,
    *,
    bonus: float = 0.0,
    advance: float = 0.0,
    other_deduction: float = 0.0,
    tds: float | None = None,
    note: str | None = None,
    bonus_note: str | None = None,
    advance_note: str | None = None,
    other_deduction_note: str | None = None,
    tds_note: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Apply HR adjustments (bonus, advance, other deduction, TDS and individual notes) to a payslip.

    ``tds=None`` keeps the computed income tax as it is.
    """
    slip = storage.query_one("SELECT * FROM payslips WHERE id = ?", (slip_id,))
    if slip is None:
        raise employees_service.ValidationError(f"Payslip #{slip_id} not found.")
    run = storage.query_one("SELECT * FROM payroll_runs WHERE id = ?", (slip["run_id"],))
    assert run is not None
    _require_draft(run)

    tds_override = slip.get("tds_override") if tds is None else round(tds, 2)
    tds = float(slip.get("tds") or 0) if tds is None else tds
    for label, value in (("bonus", bonus), ("advance", advance), ("other_deduction", other_deduction),
                         ("TDS", tds)):
        if value < 0:
            raise employees_service.ValidationError(f"{label.replace('_', ' ').title()} cannot be negative.")

    total_deductions = (slip["pf"] + slip["esi"] + slip["professional_tax"] + tds + advance + other_deduction
                        + float(slip.get("late_fine") or 0) + float(slip.get("retention_amount") or 0))
    reimbursement = float(slip.get("reimbursement") or 0)
    arrears = float(slip.get("arrears") or 0)
    overtime = float(slip.get("overtime_pay") or 0)
    shortfall = total_deductions - (slip["earned_gross"] + overtime + bonus + arrears + reimbursement)
    if shortfall > 0.005:
        raise employees_service.ValidationError(
            f"Deductions exceed earnings by ₹{numfmt.group(shortfall, 2)} — reduce the advance recovery or other deduction."
        )
    settled = _settle(slip["earned_gross"], overtime + bonus, reimbursement, total_deductions, arrears)

    # An amount equal to what the system would put there (ledger total / loan EMI) is not
    # an override; anything else is HR's figure and survives a recalculation.
    from . import deductions as deductions_service
    ledger_other = round(sum(
        float(d["amount"]) for d in deductions_service.employee_deductions_for_period(
            storage, slip["employee_id"], slip["period"])
        if d["category"] != "late_fine"
    ), 2)
    other_override = slip.get("other_override")
    if abs(other_deduction - float(slip.get("other_deduction") or 0)) > 0.005 or other_override is not None:
        other_override = None if abs(other_deduction - ledger_other) <= 0.005 else round(other_deduction, 2)
    advance_override = slip.get("advance_override")
    if abs(advance - float(slip.get("advance") or 0)) > 0.005 or advance_override is not None:
        loan_emi = float(slip.get("loan_emi") or 0)
        advance_override = None if abs(advance - loan_emi) <= 0.005 else round(advance, 2)

    storage.execute(
        """
        UPDATE payslips SET bonus = ?, advance = ?, other_deduction = ?, tds = ?, total_deductions = ?,
                            net_pay = ?, rounding = ?, note = ?, tds_override = ?,
                            bonus_note = ?, advance_note = ?, other_deduction_note = ?, tds_note = ?,
                            other_override = ?, advance_override = ?, updated_at = ?
        WHERE id = ?
        """,
        (bonus, advance, other_deduction, round(tds, 2), round(total_deductions, 2), settled["net_pay"],
         settled["rounding"], note, tds_override,
         bonus_note, advance_note, other_deduction_note, tds_note,
         other_override, advance_override, utcnow_iso(), slip_id),
    )
    _recompute_totals(storage, slip["run_id"])
    storage.audit(actor=actor, action="update_payslip", entity="payslip", entity_id=slip_id,
                  detail=f"bonus={bonus} advance={advance} deduction={other_deduction} tds={tds}")
    updated = storage.query_one("SELECT * FROM payslips WHERE id = ?", (slip_id,))
    assert updated is not None
    return updated


def _record_loan_recovery(
    storage: Storage, run_id: int, slip: dict[str, Any], *, actor: str | None, in_tx: bool = False
) -> None:
    """Book the EMI actually taken from one finalised payslip against its active loan(s) (once)."""
    if not slip.get("loan_id"):
        return
    already = storage.query_one(
        "SELECT id FROM loan_repayments WHERE payroll_run_id = ? AND payslip_id = ?", (run_id, slip["id"])
    )
    if already:
        return
    to_recover = min(float(slip.get("advance") or 0), float(slip.get("loan_emi") or 0))
    if to_recover <= 0:
        return
    month_end = orgtime.month_bounds(slip["period"])[1].isoformat()
    active_loans = storage.query(
        "SELECT * FROM employee_loans WHERE employee_id = ? AND status = 'active' AND remaining_balance > 0 "
        "AND (disbursed_on IS NULL OR disbursed_on <= ?) ORDER BY id ASC",
        (slip["employee_id"], month_end),
    )
    if not active_loans:
        fallback = storage.query_one("SELECT * FROM employee_loans WHERE id = ?", (slip["loan_id"],))
        active_loans = [fallback] if fallback else []
    from . import loans as loans_service
    remaining_to_book = round(to_recover, 2)
    for loan in active_loans:
        if remaining_to_book <= 0:
            break
        cap = round(min(float(loan["monthly_emi"] or 0), float(loan["remaining_balance"] or 0)), 2)
        if cap <= 0:
            cap = round(float(loan["remaining_balance"] or 0), 2)
        chunk = round(min(remaining_to_book, cap), 2)
        if chunk <= 0:
            continue
        loans_service.record_repayment(
            storage, loan_id=loan["id"], amount=chunk, payroll_run_id=run_id, payslip_id=slip["id"],
            period=slip["period"], note=f"Payroll deduction for {slip['period']}", actor=actor, in_tx=in_tx,
        )
        remaining_to_book = round(remaining_to_book - chunk, 2)


def _reverse_loan_recoveries(storage: Storage, run_id: int, slip_id: int | None = None) -> int:
    """Undo repayments a run (or one of its payslips) booked, restoring each loan's balance.

    Uses ``execute_tx`` so it joins the caller's transaction.
    """
    clause, params = ("AND payslip_id = ?", (run_id, slip_id)) if slip_id is not None else ("", (run_id,))
    rows = storage.query(f"SELECT * FROM loan_repayments WHERE payroll_run_id = ? {clause}", params)
    now = utcnow_iso()
    for row in rows:
        loan = storage.query_one("SELECT * FROM employee_loans WHERE id = ?", (row["loan_id"],))
        if loan:
            amount = float(row["amount"] or 0)
            repaid = max(0.0, round(float(loan["total_repaid"] or 0) - amount, 2))
            principal = float(loan["principal_amount"] or 0)
            status = loan["status"]
            remaining = float(loan["remaining_balance"] or 0)
            closed_by_repayment = status == "closed" and float(loan["total_repaid"] or 0) >= principal - 0.005
            if status == "active" or closed_by_repayment:
                remaining = round(min(principal, remaining + amount), 2)
                status = "active" if remaining > 0 else status
            # a loan HR closed by hand (written off) stays closed; only the repaid total changes
            storage.execute_tx(
                "UPDATE employee_loans SET total_repaid = ?, remaining_balance = ?, status = ?, updated_at = ? "
                "WHERE id = ?",
                (repaid, remaining, status, now, loan["id"]),
            )
        storage.execute_tx("DELETE FROM loan_repayments WHERE id = ?", (row["id"],))
    return len(rows)


def set_run_status(storage: Storage, period: str, status: str, *, actor: str | None = None) -> dict[str, Any]:
    if status not in RUN_STATUSES:
        raise employees_service.ValidationError(f"Unknown payroll status '{status}'.")
    run = get_run(storage, period)
    if run is None:
        raise employees_service.ValidationError(f"No payroll run found for {period}.")
    if run["status"] == "paid":
        raise employees_service.ValidationError("A paid run cannot be changed.")
    if status == "draft":
        return reopen_run(storage, period, actor=actor)
    if status == "paid" and run["status"] != "finalized":
        raise employees_service.ValidationError("Finalise the run before marking it paid.")
    if status == "finalized" and run["status"] == "finalized":
        return run  # already final: nothing to do (and nothing is booked twice)
    _require_closable(storage, storage.settings, period)
    if status == "finalized":
        _require_not_paid_in_fnf(storage, storage.query(
            "SELECT employee_id, period FROM payslips WHERE run_id = ? AND status != 'on_hold'", (run["id"],)))

    column = "finalized_at" if status == "finalized" else "paid_at"
    now_ts = utcnow_iso()
    with storage.transaction():
        storage.execute_tx(
            f"UPDATE payroll_runs SET status = ?, {column} = ? WHERE id = ?", (status, now_ts, run["id"])
        )
        if status == "finalized":
            storage.execute_tx(
                "UPDATE payslips SET status = 'finalized', finalized_at = ?, finalized_by = ? "
                "WHERE run_id = ? AND status != 'on_hold'",
                (now_ts, actor, run["id"]),
            )
            for slip in storage.query(
                "SELECT * FROM payslips WHERE run_id = ? AND loan_id IS NOT NULL AND status = 'finalized'", (run["id"],)
            ):
                _record_loan_recovery(storage, run["id"], slip, actor=actor, in_tx=True)
            for slip in storage.query(
                "SELECT * FROM payslips WHERE run_id = ? AND arrears > 0 AND status = 'finalized'", (run["id"],)
            ):
                _record_arrears(storage, run["id"], slip, in_tx=True)
        elif status == "paid":
            storage.execute_tx(
                "UPDATE payslips SET status = 'paid' WHERE run_id = ? AND status = 'finalized'",
                (run["id"],),
            )
        # a reimbursement only counts as paid once its payslip is actually released
        storage.execute_tx(
            "UPDATE expense_claims SET status = 'paid', note = COALESCE(note, ?) "
            "WHERE payroll_run_id = ? AND status = 'approved' AND employee_id IN "
            "(SELECT employee_id FROM payslips WHERE run_id = ? AND status IN ('finalized','paid'))",
            (f"reimbursed in {orgtime.month_label(period)} payroll", run["id"], run["id"]),
        )
    storage.audit(actor=actor, action=f"payroll_{status}", entity="payroll_run", entity_id=run["id"],
                  detail=period)
    refreshed = get_run(storage, period)
    assert refreshed is not None
    return refreshed


def reopen_run(storage: Storage, period: str, *, actor: str | None = None) -> dict[str, Any]:
    """Push a finalised run back to draft so a mistake can be corrected.

    Loan repayments the finalisation booked are reversed, so the loan balances are
    back where they were and the run can be recalculated or deleted.
    """
    run = get_run(storage, period)
    if run is None:
        raise employees_service.ValidationError(f"No payroll run found for {period}.")
    if run["status"] == "paid":
        raise employees_service.ValidationError("A paid run cannot be reopened.")
    with storage.transaction():
        reversed_count = _reverse_loan_recoveries(storage, run["id"])
        _reverse_arrears(storage, run["id"])
        storage.execute_tx(
            "UPDATE payroll_runs SET status = 'draft', finalized_at = NULL WHERE id = ?", (run["id"],)
        )
        storage.execute_tx(
            "UPDATE payslips SET status = 'draft', finalized_at = NULL, finalized_by = NULL "
            "WHERE run_id = ? AND status != 'on_hold'",
            (run["id"],),
        )
        storage.execute_tx(
            "UPDATE expense_claims SET status = 'approved' WHERE payroll_run_id = ? AND status = 'paid'", (run["id"],)
        )
    storage.audit(actor=actor, action="payroll_reopen", entity="payroll_run", entity_id=run["id"],
                  detail=period + (f" ({reversed_count} loan repayment(s) reversed)" if reversed_count else ""))
    refreshed = get_run(storage, period)
    assert refreshed is not None
    return refreshed


def delete_run(storage: Storage, period: str, *, actor: str | None = None) -> None:
    run = get_run(storage, period)
    if run is None:
        return
    if run["status"] != "draft":
        raise employees_service.ValidationError(
            "Only a draft run can be deleted — a paid run is a permanent record."
            if run["status"] == "paid" else "Reopen the run first; only a draft run can be deleted."
        )
    with storage.transaction():
        _reverse_loan_recoveries(storage, run["id"])  # leftovers from before reopen reversed them
        _reverse_arrears(storage, run["id"])
        storage.execute_tx("DELETE FROM payslips WHERE run_id = ?", (run["id"],))
        storage.execute_tx("UPDATE expense_claims SET payroll_run_id = NULL WHERE payroll_run_id = ?", (run["id"],))
        storage.execute_tx("DELETE FROM payroll_runs WHERE id = ?", (run["id"],))
    storage.audit(actor=actor, action="delete_payroll", entity="payroll_run", entity_id=run["id"], detail=period)


# ------------------------------------------------------------------- read
SLIP_STATUSES = ("draft", "finalized", "on_hold", "paid")


def set_slip_status(
    storage: Storage, slip_id: int, status: str, *, actor: str | None = None, reason: str = ""
) -> None:
    if status not in SLIP_STATUSES:
        raise employees_service.ValidationError(f"Unknown payslip status '{status}'.")
    slip = get_slip(storage, slip_id)
    if not slip:
        raise employees_service.ValidationError(f"Payslip #{slip_id} not found.")
    run = get_run(storage, slip["period"])
    if run and run["status"] == "paid":
        raise employees_service.ValidationError("Cannot change payslips in a paid payroll run.")
    run_final = bool(run and run["status"] == "finalized")
    if status == "paid":
        raise employees_service.ValidationError("Mark the whole run paid instead of a single payslip.")
    if status == "draft" and run_final:
        status = "finalized"  # "release" inside a finalised run means: release to the employee
    if status == "finalized":
        _require_not_paid_in_fnf(storage, [slip])

    now = utcnow_iso()
    finalized_at = now if status == "finalized" else (slip.get("finalized_at") if status == "paid" else None)
    finalized_by = actor if status == "finalized" else (slip.get("finalized_by") if status == "paid" else None)
    hold_reason = reason if status == "on_hold" else (slip.get("hold_reason") if status == "on_hold" else None)

    with storage.transaction():
        storage.execute_tx(
            """
            UPDATE payslips
            SET status = ?, finalized_at = ?, finalized_by = ?, hold_reason = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, finalized_at, finalized_by, hold_reason, now, slip_id),
        )
        if run_final:
            if status == "finalized":
                refreshed_slip = storage.query_one("SELECT * FROM payslips WHERE id = ?", (slip_id,))
                _record_arrears(storage, run["id"], refreshed_slip, in_tx=True)
                _record_loan_recovery(storage, run["id"], refreshed_slip, actor=actor, in_tx=True)
                storage.execute_tx(
                    "UPDATE expense_claims SET status = 'paid', note = COALESCE(note, ?) "
                    "WHERE payroll_run_id = ? AND employee_id = ? AND status = 'approved'",
                    (f"reimbursed in {orgtime.month_label(slip['period'])} payroll", run["id"], slip["employee_id"]),
                )
            elif status == "on_hold":
                _reverse_loan_recoveries(storage, run["id"], slip_id)
                _reverse_arrears(storage, run["id"], slip_id)
                storage.execute_tx(
                    "UPDATE expense_claims SET status = 'approved' "
                    "WHERE payroll_run_id = ? AND employee_id = ? AND status = 'paid'",
                    (run["id"], slip["employee_id"]),
                )
    storage.audit(
        actor=actor,
        action="payslip_status",
        entity="payslip",
        entity_id=slip_id,
        detail=f"{slip['code']} status set to {status}" + (f": {reason}" if reason else ""),
    )


def bulk_set_slip_status(
    storage: Storage,
    period: str,
    slip_ids: list[int],
    status: str,
    *,
    actor: str | None = None,
    reason: str = "",
) -> int:
    if status not in SLIP_STATUSES:
        raise employees_service.ValidationError(f"Unknown payslip status '{status}'.")
    run = get_run(storage, period)
    if run and run["status"] == "paid":
        raise employees_service.ValidationError("Cannot change payslips in a paid payroll run.")
    if not slip_ids:
        return 0

    count = 0
    for sid in slip_ids:
        set_slip_status(storage, sid, status, actor=actor, reason=reason)
        count += 1
    return count


def slips_for_run(storage: Storage, run_id: int) -> list[dict[str, Any]]:
    rows = storage.query(
        """
        SELECT p.*, e.code, e.name, e.department, e.designation, e.joined_on,
               e.bank_name, e.account_number, e.ifsc, e.account_holder
        FROM payslips p JOIN employees e ON e.id = p.employee_id
        WHERE p.run_id = ? ORDER BY e.name COLLATE NOCASE
        """,
        (run_id,),
    )
    return rows


def list_slips(storage: Storage, period: str) -> list[dict[str, Any]]:
    run = get_run(storage, period)
    return slips_for_run(storage, run["id"]) if run else []


def get_slip(storage: Storage, slip_id: int) -> dict[str, Any] | None:
    return storage.query_one(
        """
        SELECT p.*, e.code, e.name, e.department, e.designation, e.employment_type, e.joined_on, e.email, e.phone, e.id AS employee_id,
               e.bank_name, e.account_number, e.ifsc, e.account_holder
        FROM payslips p JOIN employees e ON e.id = p.employee_id WHERE p.id = ?
        """,
        (slip_id,),
    )


def slip_totals(slips: list[dict[str, Any]]) -> dict[str, Any]:
    """Column totals for a list of payslips (no extra queries)."""
    return {
        "employees": len(slips),
        "gross": round(sum(s["earned_gross"] for s in slips), 2),
        "bonus": round(sum(s["bonus"] for s in slips), 2),
        "deductions": round(sum(s["total_deductions"] for s in slips), 2),
        "tds": round(sum(float(s.get("tds") or 0) for s in slips), 2),
        "net": round(sum(s["net_pay"] for s in slips), 2),
        "lop_days": round(sum(s["lop_days"] for s in slips), 2),
        "present_days": round(sum(s["present_days"] for s in slips), 2),
        "paid_leave_days": round(sum(s["paid_leave_days"] for s in slips), 2),
    }


def period_summary(storage: Storage, period: str) -> dict[str, Any]:
    run = get_run(storage, period)
    if not run:
        return {"run": None, "slips": [], "totals": {}, "attendance": {}}
    slips = slips_for_run(storage, run["id"])
    totals = slip_totals(slips)
    return {
        "run": run,
        "slips": slips,
        "totals": totals,
        "attendance": attendance_service.monthly_register(
            storage, storage.settings, period
        ),
    }


def payroll_csv(storage: Storage, period: str) -> str:
    """Detailed payroll register CSV: one row per employee, ready for internal audit/CA."""
    slips = list_slips(storage, period)
    header = (
        "Employee Code,Employee Name,Department,Designation,Status,Bank Name,Account Number,IFSC,"
        "Monthly Gross,Basis Days,Present Days,Paid Leave Days,LOP Days,Earned Gross,Bonus,Advance,Other Deduction,PF,ESI,Professional Tax,"
        "TDS,Late Fines,Total Deductions,Reimbursement,Rounding,Net Pay,Note"
    )
    lines = [header]
    for slip in slips:
        fields = [
            slip["code"], slip["name"], slip.get("department") or "", slip.get("designation") or "",
            slip.get("status") or "draft", slip.get("bank_name") or "", slip.get("account_number") or "", slip.get("ifsc") or "",
            f"{slip['monthly_gross']:.2f}", slip["basis_days"], f"{slip['present_days']:g}",
            f"{slip['paid_leave_days']:g}", f"{slip['lop_days']:g}", f"{slip['earned_gross']:.2f}",
            f"{slip['bonus']:.2f}", f"{slip['advance']:.2f}", f"{slip['other_deduction']:.2f}",
            f"{slip['pf']:.2f}", f"{slip['esi']:.2f}", f"{slip['professional_tax']:.2f}",
            f"{float(slip.get('tds') or 0):.2f}", f"{float(slip.get('late_fine') or 0):.2f}",
            f"{slip['total_deductions']:.2f}",
            f"{float(slip.get('reimbursement') or 0):.2f}", f"{float(slip.get('rounding') or 0):.2f}", f"{slip['net_pay']:.2f}", (slip.get("note") or "").replace(",", ";"),
        ]
        lines.append(",".join(_csv_safe(value) for value in fields))
    return "\n".join(lines) + "\n"


def export_bank_payout_csv(storage: Storage, period: str) -> str:
    """Corporate NetBanking bulk disbursal CSV (NEFT/RTGS).
    
    Columns:
    Beneficiary Account Number,Beneficiary Name,IFSC Code,Amount,Narration,Employee Code,Bank Name
    
    Automatically excludes slips marked 'on_hold'.
    """
    slips = list_slips(storage, period)
    month_name = orgtime.month_label(period)
    header = "Beneficiary Account Number,Beneficiary Name,IFSC Code,Amount,Narration,Employee Code,Bank Name"
    lines = [header]
    for slip in slips:
        if slip.get("status") == "on_hold":
            continue
        account_no = str(slip.get("account_number") or "").strip()
        beneficiary = str(slip.get("account_holder") or slip.get("name") or "").strip()
        ifsc = str(slip.get("ifsc") or "").strip()
        amount = f"{slip['net_pay']:.2f}"
        narration = f"Salary {month_name}"
        code = slip["code"]
        bank = str(slip.get("bank_name") or "").strip()

        fields = [account_no, beneficiary, ifsc, amount, narration, code, bank]
        lines.append(",".join(_csv_safe(v) for v in fields))
    return "\n".join(lines) + "\n"


def _csv_safe(value: object) -> str:
    return csv_cell(value)  # formula-safe; see services/csvsafe.py


def export_payslips_zip(storage: Storage, settings: Settings, period: str) -> bytes:
    """Pack all employee payslips for a period into a single ZIP file containing PDFs (skipping on-hold)."""
    import io
    import zipfile
    from .. import pdf

    slips = list_slips(storage, period)
    run = get_run(storage, period)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for slip_summary in slips:
            if slip_summary.get("status") == "on_hold":
                continue
            full_slip = get_slip(storage, slip_summary["id"])
            if not full_slip or not intern_payslip_allowed(storage, full_slip.get("employment_type")):
                continue
            pdf_bytes = pdf.render_payslip(
                full_slip,
                settings=settings,
                org_name=storage.get_setting("org_name", settings.org_name),
                period_label=orgtime.month_label(period),
                storage=storage,
                run_status=run["status"] if run else None,
            )
            filename = pdf.filename_for(full_slip)
            zf.writestr(filename, pdf_bytes)
    buf.seek(0)
    return buf.getvalue()


def export_epfo_ecr(storage: Storage, period: str) -> str:
    """Generate standard EPFO Electronic Challan cum Return (ECR) text format.
    
    Fields separated by '#~#':
    UAN (12 digits), Member Name, Gross Wages, EPF Wages, EPS Wages, EDLI Wages,
    EE Share (12%), EPS Share (8.33%), ER Share (3.67%), NCP Days (LOP), Refund
    """
    slips = list_slips(storage, period)
    lines: list[str] = []
    period_start = orgtime.month_bounds(period)[0]
    for slip in slips:
        if slip.get("status") == "on_hold":
            continue
        emp = employees_service.require_employee(storage, slip["employee_id"])
        # Must be 12-digit UAN. Do not put alphabetic employee codes (e.g. FSPL...) as UAN!
        raw_uan = str(emp.get("pf_uan") or emp.get("uan") or "").strip()
        uan = re.sub(r"\D", "", raw_uan) if raw_uan else ""

        pf = float(slip.get("pf") or 0)
        # B1: EPFO ECR is strictly for employees with actual PF deducted and a valid 12-digit UAN
        if pf <= 0 or not uan or len(uan) != 12:
            continue

        name = slip["name"].replace("#", "").replace("~", "")
        gross = int(round(float(slip.get("earned_gross") or 0)))

        # B2: EPF wages come from earned Basic (+ DA), capped at 15000 standard ceiling
        salary = salary_for_period(storage, slip["employee_id"], period)
        basic = float(salary.get("basic") or 0) or float(slip.get("monthly_gross") or 0) * 0.5
        share = (float(slip.get("earned_gross") or 0) / float(slip.get("monthly_gross") or 1.0)) if float(slip.get("monthly_gross") or 0) else 0.0
        earned_basic = basic * share
        epf_wages = int(round(min(earned_basic, 15000)))
        ee_share = int(round(pf))
        # Ensure mathematical consistency for portal validation: EE share = round(12% * EPF wages)
        if epf_wages > 0 and ee_share != int(round(epf_wages * 0.12)):
            epf_wages = min(int(round(ee_share / 0.12)), 15000)

        # Age check: members aged 58 and over do not contribute to EPS (EPS share = 0, ER share = EE share)
        is_senior = False
        dob_str = emp.get("date_of_birth")
        if dob_str:
            try:
                dob = orgtime.parse_date(dob_str)
                age = (period_start.year - dob.year) - ((period_start.month, period_start.day) < (dob.month, dob.day))
                if age >= 58:
                    is_senior = True
            except Exception:
                pass

        if is_senior:
            eps_wages = 0
            eps_share = 0
            er_share = ee_share
        else:
            eps_wages = epf_wages
            eps_share = int(round(min(eps_wages * (8.33 / 100.0), 1250)))
            er_share = max(ee_share - eps_share, 0)

        edli_wages = epf_wages
        ncp_days = int(round(float(slip.get("lop_days") or 0)))
        fields = [
            uan,
            name,
            str(gross),
            str(epf_wages),
            str(eps_wages),
            str(edli_wages),
            str(ee_share),
            str(eps_share),
            str(er_share),
            str(ncp_days),
            "0",  # Refund of advances
        ]
        lines.append("#~#".join(fields))
    return "\n".join(lines) + ("\n" if lines else "")


def export_esic_return(storage: Storage, period: str) -> str:
    """Generate standard ESIC Monthly Contribution Return CSV format.
    
    Columns:
    IP Number, IP Name, No of Days Worked, Total Monthly Wages, Reason Code for Zero Working Days, Last Working Day
    """
    slips = list_slips(storage, period)
    header = "IP Number,IP Name,No of Days Worked,Total Monthly Wages,Reason Code for Zero Working Days,Last Working Day"
    lines = [header]
    month_days = orgtime.month_days(period)
    for slip in slips:
        if slip.get("status") == "on_hold":
            continue
        esi = float(slip.get("esi") or 0)
        emp = employees_service.require_employee(storage, slip["employee_id"])
        raw_ip = str(emp.get("esic_ip") or "").strip()
        ip_number = re.sub(r"\D", "", raw_ip) if raw_ip else ""
        # B17: Only include employees with actual ESI deducted (> 0) and a valid IP number.
        if esi <= 0 or not ip_number:
            continue

        name = slip["name"].replace(",", " ")
        # B18: Days for which wages were paid: employed days minus LOP days (including paid weekly offs & holidays)
        lop_days = float(slip.get("lop_days") or 0)
        # older slips (before employed_days was stored) fall back to the employment window
        employed_days = float(slip["employed_days"]) if slip.get("employed_days") is not None else float(
            attendance_service.employee_month_summary(storage, storage.settings, slip["employee_id"], period)["employed_days"]
        )
        worked_days = max(0, int(round(employed_days - lop_days)))
        gross = f"{float(slip.get('earned_gross') or 0):.2f}"
        
        reason_code = ""
        lwd = ""
        if worked_days == 0:
            if emp.get("status") != "active":
                reason_code = "2"  # Left service
                exit_row = storage.query_one("SELECT last_working_day FROM employee_exits WHERE employee_id = ?", (emp["id"],))
                if exit_row and exit_row.get("last_working_day"):
                    lwd = exit_row["last_working_day"]
            else:
                reason_code = "1"  # On Leave Without Pay
                
        fields = [ip_number, name, str(worked_days), gross, reason_code, lwd]
        lines.append(",".join(_csv_safe(v) for v in fields))
    return "\n".join(lines) + "\n"


def retention_fund_analytics(storage: Storage) -> dict[str, Any]:
    """Compile company-wide analytics and individual ledger for Salary Retention Funds."""
    rows = storage.query(
        """
        SELECT e.id, e.code, e.name, e.department, e.designation, e.monthly_gross, e.status, e.joined_on,
               e.retention_enabled, e.retention_percent, e.retention_months
        FROM employees e
        WHERE e.retention_enabled = 1
           OR e.id IN (
               SELECT DISTINCT p.employee_id
               FROM payslips p
               JOIN payroll_runs r ON p.run_id = r.id
               WHERE p.retention_amount > 0 AND r.status IN ('finalized', 'paid')
           )
        ORDER BY e.name COLLATE NOCASE
        """
    )

    slips_by_emp: dict[int, list[dict[str, Any]]] = {}
    exit_by_emp: dict[int, dict[str, Any]] = {}
    if rows:
        for s in storage.query(
            """
            SELECT p.id, p.employee_id, p.period, p.retention_amount, p.retention_month_num, r.status AS run_status
            FROM payslips p
            JOIN payroll_runs r ON p.run_id = r.id
            WHERE p.retention_amount > 0 AND r.status IN ('finalized', 'paid')
            ORDER BY p.period ASC
            """
        ):
            slips_by_emp.setdefault(s["employee_id"], []).append(s)
        for ex in storage.query(
            "SELECT employee_id, status, last_working_day, resignation_date FROM employee_exits ORDER BY id DESC"
        ):
            exit_by_emp.setdefault(ex["employee_id"], ex)

    records = []
    total_currently_held = 0.0
    total_upcoming_held = 0.0
    total_upcoming_disbursement = 0.0
    total_disbursed = 0.0
    active_plans_count = 0
    matured_plans_count = 0
    exiting_plans_count = 0

    for emp in rows:
        gross = float(emp.get("monthly_gross") or 0.0)
        percent = _setting_or_default(emp.get("retention_percent"), 20.0)
        months_cfg = int(_setting_or_default(emp.get("retention_months"), 3))
        monthly_deduct = round(gross * (percent / 100.0), 2)
        target_total = round(monthly_deduct * months_cfg, 2)

        slips = slips_by_emp.get(emp["id"], [])

        held_so_far = round(sum(float(s["retention_amount"]) for s in slips), 2)
        months_completed = len(slips)

        # Check exit / F&F status
        exit_row = exit_by_emp.get(emp["id"])
        is_exiting = False
        is_settled = False
        lwd = None
        if exit_row:
            lwd = exit_row.get("last_working_day")
            if exit_row.get("status") == "settled":
                is_settled = True
            elif exit_row.get("status") in ("requested", "pending", "approved"):
                is_exiting = True

        # Calculate upcoming held (future scheduled deductions)
        upcoming_held = 0.0
        if emp.get("retention_enabled") and emp.get("status") == "active" and not is_settled and not is_exiting:
            if months_completed < months_cfg:
                rem_months = months_cfg - months_completed
                upcoming_held = round(monthly_deduct * rem_months, 2)

        # Status & categorization
        if is_settled:
            status_label = "Refunded at F&F"
            status_chip = "chip-ghost"
            total_disbursed += held_so_far
        elif is_exiting:
            status_label = "Upcoming F&F Refund"
            status_chip = "chip-danger"
            total_currently_held += held_so_far
            total_upcoming_disbursement += held_so_far
            exiting_plans_count += 1
        elif months_completed >= months_cfg:
            status_label = "Fully Matured (Safe)"
            status_chip = "chip-ok"
            total_currently_held += held_so_far
            matured_plans_count += 1
        elif emp.get("retention_enabled"):
            status_label = f"Month {months_completed + 1} of {months_cfg} (Active)"
            status_chip = "chip-primary"
            total_currently_held += held_so_far
            total_upcoming_held += upcoming_held
            active_plans_count += 1
        else:
            status_label = "Paused / Inactive"
            status_chip = "chip-warn"
            total_currently_held += held_so_far

        pct_progress = min(100, int(round((months_completed / months_cfg * 100)))) if months_cfg else 100

        records.append({
            "employee_id": emp["id"],
            "code": emp["code"],
            "name": emp["name"],
            "department": emp.get("department") or "—",
            "monthly_gross": gross,
            "retention_percent": percent,
            "retention_months": months_cfg,
            "monthly_deduct": monthly_deduct,
            "target_total": target_total,
            "held_so_far": held_so_far,
            "upcoming_held": upcoming_held,
            "months_completed": months_completed,
            "progress_percent": pct_progress,
            "status_label": status_label,
            "status_chip": status_chip,
            "is_exiting": is_exiting,
            "is_settled": is_settled,
            "last_working_day": lwd,
            "history": slips,
        })

    return {
        "records": records,
        "total_currently_held": round(total_currently_held, 2),
        "total_upcoming_held": round(total_upcoming_held, 2),
        "total_target_pool": round(total_currently_held + total_upcoming_held, 2),
        "total_upcoming_disbursement": round(total_upcoming_disbursement, 2),
        "total_disbursed": round(total_disbursed, 2),
        "active_plans_count": active_plans_count,
        "matured_plans_count": matured_plans_count,
        "exiting_plans_count": exiting_plans_count,
        "total_enrolled": len(records),
    }


