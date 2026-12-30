"""Attendance: face-driven marking, manual corrections, registers and stats.

The rules implemented here (and asserted in the test suite):

* One row per employee per day (``UNIQUE(employee_id, work_date)``).
* The **first** scan of the day is a check-in. A scan after the configured grace
  period records ``late_minutes``.
* The **next** scan closes the day (check-out) and computes ``worked_minutes``, but
  only once ``min_checkout_minutes`` have passed since check-in. An earlier scan is
  refused and changes nothing; HR corrections are not limited by this. Working less
  than the half-day threshold turns the day into a half day.
* Further scans the same day are refused as duplicates, so a queue at the gate
  cannot rewrite somebody's hours.
* A day covered by approved leave, a holiday or a weekly off is never overwritten
  by a scan — except that a scan *on a week off* is recorded (that is comp-off or
  overtime evidence, and HR needs to see it).
* Payroll never has to guess: an unmarked day in the past is treated as **absent**.
"""

from __future__ import annotations

from .csvsafe import csv_cell

import sqlite3

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from ..config import Settings

logger = logging.getLogger("hrms.attendance")
from ..db import Storage, utcnow_iso
from . import employees as employees_service
from . import locks, orgtime

# Statuses that say what happened on a day, so they cannot be entered before the day comes.
FUTURE_BLOCKED_STATUSES = (orgtime.STATUS_PRESENT, orgtime.STATUS_ABSENT, orgtime.STATUS_HALF_DAY)
CHECKOUT_ONLY_NOTE = "check-out without a check-in"


@dataclass(slots=True)
class MarkOutcome:
    """Result of a kiosk scan, shaped for the screen at the gate."""

    ok: bool
    action: str
    message: str
    kind: str = "info"  # success | warning | error
    employee: dict | None = None
    attendance: dict | None = None
    similarity: float | None = None
    late_minutes: int = 0
    worked_minutes: int | None = None
    status: str | None = None
    check_in: str | None = None
    check_out: str | None = None
    late_fine: float = 0.0
    late_half_day: bool = False
    checkout_after: str | None = None

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "action": self.action,
            "kind": self.kind,
            "message": self.message,
            "similarity": self.similarity,
            "late_minutes": self.late_minutes,
            "late_fine": self.late_fine,
            "late_half_day": self.late_half_day,
            "worked_minutes": self.worked_minutes,
            "status": self.status,
            "check_in": self.check_in,
            "check_out": self.check_out,
            "checkout_after": self.checkout_after,
            "employee": (
                {
                    "id": self.employee["id"],
                    "code": self.employee["code"],
                    "name": self.employee["name"],
                    "department": self.employee.get("department"),
                    "designation": self.employee.get("designation"),
                }
                if self.employee
                else None
            ),
            "attendance": (
                {
                    "work_date": self.attendance.get("work_date"),
                    "check_in": self.attendance.get("check_in"),
                    "check_out": self.attendance.get("check_out"),
                    "status": self.attendance.get("status"),
                }
                if self.attendance
                else None
            ),
        }


# ------------------------------------------------------------------- queries
def get_row(storage: Storage, employee_id: int, day: date | str) -> dict | None:
    value = day.isoformat() if isinstance(day, date) else day[:10]
    return storage.query_one(
        "SELECT * FROM attendance WHERE employee_id = ? AND work_date = ?", (employee_id, value)
    )


def daily_rows(storage: Storage, settings: Settings, day: date | None = None) -> list[dict]:
    """Every active employee with their attendance for one day."""
    day = day or orgtime.today(settings)
    rows = storage.query(
        """
        SELECT e.id AS employee_id, e.code, e.name, e.department, e.designation, e.face_id, e.photo_filename,
               e.shift_id, e.remote_work_enabled, a.id AS attendance_id, a.status, a.check_in, a.check_out, a.late_minutes,
               a.worked_minutes, a.leave_type, a.source, a.device_label, a.note, a.late_fine,
               a.punch_in_photo, a.punch_out_photo
        FROM employees e
        LEFT JOIN attendance a ON a.employee_id = e.id AND a.work_date = ?
        WHERE e.status = 'active'
        ORDER BY e.name COLLATE NOCASE
        """,
        (day.isoformat(),),
    )
    kind = orgtime.day_kind(storage, day)
    joined = {r["id"]: r["joined_on"] for r in storage.query("SELECT id, joined_on FROM employees WHERE status = 'active'")}
    shifts = orgtime.shifts_by_id(storage)
    for row in rows:
        shift = orgtime.shift_for(storage, row, shifts)
        row["shift_start"], row["shift_end"] = shift["start_time"], shift["end_time"]
        if (joined.get(row["employee_id"]) or "") > day.isoformat():
            effective = orgtime.STATUS_NOT_EMPLOYED
        elif row["status"]:
            effective = row["status"]
            if day < orgtime.today(settings) and row["status"] == orgtime.STATUS_PRESENT:
                has_in = bool(row.get("check_in") and str(row.get("check_in")).strip())
                has_out = bool(row.get("check_out") and str(row.get("check_out")).strip())
                if has_in != has_out:
                    policy = storage.get_setting("missing_punch_policy", "absent")
                    if policy == "absent":
                        effective = orgtime.STATUS_ABSENT
                    elif policy == "half_day_lop":
                        effective = orgtime.STATUS_HALF_DAY
        elif kind in (orgtime.STATUS_HOLIDAY, orgtime.STATUS_WEEK_OFF):
            effective = kind
        elif day < orgtime.today(settings):
            effective = orgtime.STATUS_ABSENT
        else:
            effective = orgtime.STATUS_PENDING
        row["effective_status"] = effective
        row["status_label"] = orgtime.STATUS_LABELS.get(effective, effective)
        row["check_in_label"] = orgtime.format_clock(row["check_in"])
        row["check_out_label"] = orgtime.format_clock(row["check_out"])
        row["worked_label"] = orgtime.format_minutes(row["worked_minutes"])
        row["is_late"] = bool(row["late_minutes"])
        row["source_label"] = orgtime.source_label(row)
        row["user_note"] = orgtime.user_note(row)
        row["remote_work_enabled"] = bool(row.get("remote_work_enabled"))
        row["is_remote_punch"] = bool((row.get("device_label") or "").startswith("Remote")) or (bool(row.get("check_in")) and bool(row.get("remote_work_enabled")))
    return rows


def month_rows(storage: Storage, period: str, *, department: str | None = None) -> list[dict]:
    """Raw attendance rows for a whole month (optionally one department)."""
    start, end = orgtime.month_bounds(period)
    params: list = [start.isoformat(), end.isoformat()]
    clause = ""
    if department:
        clause = "AND e.department = ? COLLATE NOCASE"
        params.append(department.strip())
    return storage.query(
        f"""
        SELECT a.*, e.code, e.name, e.department
        FROM attendance a
        JOIN employees e ON e.id = a.employee_id
        WHERE a.work_date BETWEEN ? AND ? {clause}
        ORDER BY a.work_date
        """,
        params,
    )


# ------------------------------------------------------------ day classifier
#: Tally keys produced by :func:`classify_day`. Payroll, the register and the ESS
#: views all count with these, so they can never disagree about a day.
DAY_CLASSES = (
    "present", "half_paid", "half_unpaid", "leave_paid", "leave_unpaid", "absent",
    "week_off", "holiday", "pending", "future", "not_employed",
)


def employment_window(storage: Storage, employee: dict, start: date, end: date) -> tuple[date, date] | None:
    """The part of ``start..end`` the person was employed: joining date to last working day.

    The last working day comes from an approved or settled exit. ``None`` when the
    whole range falls outside their employment.
    """
    lo, hi = start, end
    if employee.get("joined_on"):
        lo = max(lo, orgtime.parse_date(employee["joined_on"]))
    exit_row = storage.query_one(
        "SELECT last_working_day FROM employee_exits WHERE employee_id = ? AND status IN ('approved','settled') "
        "ORDER BY id DESC LIMIT 1",
        (employee["id"],),
    )
    if exit_row:
        hi = min(hi, orgtime.parse_date(exit_row["last_working_day"]))
    return (lo, hi) if lo <= hi else None


def classify_day(record: dict | None, kind: str, day: date, today: date,
                 window: tuple[date, date] | None,
                 missing_punch_policy: str = "none") -> str:
    """One of :data:`DAY_CLASSES` for an employee-day.

    * outside the employment window → ``not_employed`` (never paid, never absent)
    * a half day is paid when it carries a paid leave type, otherwise it costs 0.5 LOP
    * an unmarked working day is ``absent`` only once it has passed — today is ``pending``
    * an incomplete punch (punched in but forgot to punch out, or vice versa) on a past day
      follows missing_punch_policy
    """
    if window is None or day < window[0] or day > window[1]:
        return "not_employed"
    if record:
        status, leave_type = record["status"], record.get("leave_type")
        if status == orgtime.STATUS_PRESENT:
            if day < today and missing_punch_policy != "none":
                has_in = bool(record.get("check_in") and str(record.get("check_in")).strip())
                has_out = bool(record.get("check_out") and str(record.get("check_out")).strip())
                # Incomplete punch: employee punched in but forgot to punch out, or only punched out
                if has_in != has_out:
                    if missing_punch_policy == "absent":
                        return "absent"
                    if missing_punch_policy == "half_day_lop":
                        return "half_unpaid"
            return "present"
        if status == orgtime.STATUS_HALF_DAY:
            return "half_paid" if leave_type in orgtime.PAID_LEAVE_TYPES else "half_unpaid"
        if status == orgtime.STATUS_LEAVE:
            return "leave_paid" if leave_type in orgtime.PAID_LEAVE_TYPES else "leave_unpaid"
        if status in (orgtime.STATUS_ABSENT, orgtime.STATUS_WEEK_OFF, orgtime.STATUS_HOLIDAY):
            return status
    if kind in (orgtime.STATUS_WEEK_OFF, orgtime.STATUS_HOLIDAY):
        return kind
    if day < today:
        return "absent"
    return "pending" if day == today else "future"


def pay_figures(tally: dict, late_marks: int, marks_per_half_lop: int) -> dict:
    """Payable and loss-of-pay days from a tally — the one formula payroll and the register share."""
    late_lop = (late_marks // marks_per_half_lop) * 0.5 if marks_per_half_lop > 0 else 0.0
    present_days = tally["present"] + 0.5 * (tally["half_paid"] + tally["half_unpaid"])
    paid_leave = tally["leave_paid"] + 0.5 * tally["half_paid"]
    lop = tally["absent"] + tally["leave_unpaid"] + 0.5 * tally["half_unpaid"] + late_lop
    return {"present_days": present_days, "paid_leave_days": paid_leave,
            "late_lop_days": late_lop, "lop_days": lop}


def employee_month_summary(storage: Storage, settings: Settings, employee_id: int, period: str) -> dict:
    """Present / half / leave / absent / late tallies for one employee-month."""
    start, end = orgtime.month_bounds(period)
    summary = employee_range_summary(storage, employee_id, start, end, today=orgtime.today(settings))
    summary["period"] = period
    return summary


def employee_range_summary(storage: Storage, employee_id: int, start: date, limit: date,
                           *, today: date | None = None) -> dict:
    """Tallies for any date range (used by payroll, the ESS views and the F&F settlement).

    Days after ``today`` are not counted yet; ``employed_days`` is the calendar
    length of the employment window inside the range (used to pro-rate salary).
    """
    employee = employees_service.require_employee(storage, employee_id)
    today = today or limit
    window = employment_window(storage, employee, start, limit)
    tally = {key: 0 for key in DAY_CLASSES}
    summary = {"period": orgtime.period_of(start), "late_marks": 0, "late_minutes": 0, "late_fines": 0.0,
               "worked_minutes": 0,
               "days": 0, "employed_days": (window[1] - window[0]).days + 1 if window else 0}
    counted_until = min(limit, today)
    missing_policy = storage.get_setting("missing_punch_policy", "absent")
    rows = {
        row["work_date"]: row
        for row in storage.query(
            "SELECT * FROM attendance WHERE employee_id = ? AND work_date BETWEEN ? AND ?",
            (employee_id, start.isoformat(), counted_until.isoformat()),
        )
    } if counted_until >= start else {}
    for day in (orgtime.each_day(start, counted_until) if counted_until >= start else []):
        summary["days"] += 1
        row = rows.get(day.isoformat())
        cls = classify_day(row, orgtime.day_kind(storage, day), day, today, window,
                           missing_punch_policy=missing_policy)
        tally[cls] += 1
        if row and cls != "not_employed":
            if row.get("late_minutes"):
                summary["late_marks"] += 1
                summary["late_minutes"] += int(row["late_minutes"])
            summary["late_fines"] += float(row.get("late_fine") or 0)
            if row.get("worked_minutes"):
                summary["worked_minutes"] += int(row["worked_minutes"])
    summary["late_fines"] = round(summary["late_fines"], 2)
    summary.update(tally)
    # backwards-compatible names used by templates
    summary["half_days"] = tally["half_paid"] + tally["half_unpaid"]
    summary["paid_leave"] = tally["leave_paid"]
    summary["unpaid_leave"] = tally["leave_unpaid"]
    return summary


def employee_month_days(storage: Storage, settings: Settings, employee: dict, period: str) -> list[dict]:
    """Assemble all calendar days in a month for an employee with punch status and photos."""
    start, end = orgtime.month_bounds(period)
    rows = {
        row["work_date"]: row
        for row in storage.query(
            "SELECT * FROM attendance WHERE employee_id = ? AND work_date BETWEEN ? AND ?",
            (employee["id"], start.isoformat(), end.isoformat()),
        )
    }
    today = orgtime.today(settings)
    window = employment_window(storage, employee, start, end)
    missing_policy = storage.get_setting("missing_punch_policy", "absent")
    days = []
    for day in orgtime.days_in_period(period):
        iso = day.isoformat()
        record = rows.get(iso)
        cls = classify_day(record, orgtime.day_kind(storage, day), day, today, window,
                           missing_punch_policy=missing_policy)
        if record and cls == "absent" and record.get("status") == orgtime.STATUS_PRESENT:
            status = orgtime.STATUS_ABSENT
            status_label = "Absent (missing punch)"
        elif record and cls == "half_unpaid" and record.get("status") == orgtime.STATUS_PRESENT:
            status = orgtime.STATUS_HALF_DAY
            status_label = "Half day (missing punch)"
        else:
            status = (record["status"] if record and cls != "not_employed"
                      else {"not_employed": orgtime.STATUS_NOT_EMPLOYED, "absent": orgtime.STATUS_ABSENT,
                            "week_off": orgtime.STATUS_WEEK_OFF, "holiday": orgtime.STATUS_HOLIDAY}
                      .get(cls, orgtime.STATUS_PENDING))
            status_label = orgtime.STATUS_LABELS.get(status, status)
        days.append(
            {
                "day": day,
                "iso": iso,
                "weekday": day.strftime("%a"),
                "cls": cls,  # register class: tells paid from unpaid leave for the strip
                "status": status,
                "status_label": status_label,
                "check_in": orgtime.format_clock(record["check_in"]) if record else "—",
                "check_out": orgtime.format_clock(record["check_out"]) if record else "—",
                "worked": orgtime.format_minutes(record["worked_minutes"]) if record else "—",
                "raw_in": record["check_in"][:5] if record and record.get("check_in") else "",
                "raw_out": record["check_out"][:5] if record and record.get("check_out") else "",
                "raw_status": record["status"] if record else "",
                "raw_leave_type": record.get("leave_type") or "" if record else "",
                "punch_in_photo": record.get("punch_in_photo") if record else None,
                "punch_out_photo": record.get("punch_out_photo") if record else None,
                "late_minutes": record["late_minutes"] if record else 0,
                "late_fine": record.get("late_fine") if record else 0,
                "early_leave_approved": bool(record.get("early_leave_approved")) if record else False,
                "leave_type": orgtime.LEAVE_LABELS.get(record["leave_type"], "") if record else "",
                "note": orgtime.user_note(record) if record else None,
                "source": orgtime.source_label(record) if record and cls != "not_employed" else None,
                "day_kind": orgtime.day_kind(storage, day),
                "is_off": orgtime.day_kind(storage, day) in ("week_off", "holiday") or status in (orgtime.STATUS_WEEK_OFF, orgtime.STATUS_HOLIDAY),
                "is_today": day == today,
                "is_future": day > today,
                "is_fixable": day <= today,
            }
        )
    return days


#: The gate screen polls its status every 20 s; three missed polls means offline.
KIOSK_ONLINE_SECONDS = 75


_last_heartbeat_time: dict[tuple[int, str], float] = {}


def record_kiosk_heartbeat(storage: Storage, device: str) -> None:
    """Remember when a gate device last checked in (shown live on the HR dashboard).
    Debounced to once every 60s per device per storage so settings cache is not constantly invalidated.
    """
    now_m = time.monotonic()
    cache_key = (id(storage), device[:60])
    if cache_key in _last_heartbeat_time and (now_m - _last_heartbeat_time[cache_key]) < 60.0:
        return
    _last_heartbeat_time[cache_key] = now_m
    try:
        beats = json.loads(storage.get_setting("kiosk_heartbeat", "{}") or "{}")
    except ValueError:
        beats = {}
    beats[device[:60]] = utcnow_iso()
    storage.set_setting("kiosk_heartbeat", json.dumps(beats))


def kiosk_devices(storage: Storage) -> list[dict]:
    """Every gate device seen so far, with an online flag and seconds since last poll."""
    try:
        beats = json.loads(storage.get_setting("kiosk_heartbeat", "{}") or "{}")
    except ValueError:
        return []
    now = datetime.now(timezone.utc)
    devices = []
    for device, seen in sorted(beats.items()):
        try:
            age = (now - datetime.fromisoformat(seen.replace("+00:00Z", "+00:00").replace("Z", "+00:00"))).total_seconds()
        except ValueError:
            continue
        devices.append({"device": device, "seen_at": seen, "age_seconds": int(age),
                        "online": age <= KIOSK_ONLINE_SECONDS})
    return devices


def unmarked_working_days(storage: Storage, settings: Settings, period: str) -> list[dict]:
    """Active employees with past working days that have no attendance at all.

    Payroll charges these as absent (LOP), so HR should see them before running a
    month. Days before an employee joined are left out — that LOP is deliberate
    pro-rating, not a forgotten mark.
    """
    start, end = orgtime.month_bounds(period)
    limit = min(end, orgtime.today(settings) - timedelta(days=1))
    if limit < start:
        return []
    working = [day for day in orgtime.each_day(start, limit) if orgtime.day_kind(storage, day) == "working"]
    if not working:
        return []
    marked: dict[int, set[str]] = {}
    for row in storage.query(
        "SELECT employee_id, work_date FROM attendance WHERE work_date BETWEEN ? AND ?",
        (start.isoformat(), limit.isoformat()),
    ):
        marked.setdefault(row["employee_id"], set()).add(row["work_date"])

    result = []
    for employee in storage.query(
        "SELECT id, code, name, joined_on FROM employees WHERE status = 'active' ORDER BY name COLLATE NOCASE"
    ):
        joined = employee.get("joined_on") or ""
        days = [
            day for day in working
            if day.isoformat() >= joined[:10] and day.isoformat() not in marked.get(employee["id"], set())
        ]
        if days:
            result.append({**employee, "days": days})
    return result


def recent_scans(storage: Storage, *, limit: int = 12, day: date | None = None,
                 departments: list[str] | None = None) -> list[dict]:
    dept_sql, params = employees_service.department_clause(departments)
    clause = f"AND {dept_sql}" if dept_sql else ""
    if day:
        clause += " AND a.work_date = ?"
        params.append(day.isoformat())
    params.append(limit)
    rows = storage.query(
        f"""
        SELECT a.work_date, a.check_in, a.check_out, a.status, a.source, a.device_label,
               a.employee_id, e.name, e.code, e.department
        FROM attendance a JOIN employees e ON e.id = a.employee_id
        WHERE (a.check_in IS NOT NULL OR a.check_out IS NOT NULL) {clause}
        ORDER BY a.updated_at DESC LIMIT ?
        """,
        params,
    )
    for row in rows:
        row["check_in_label"] = orgtime.format_clock(row["check_in"])
        row["check_out_label"] = orgtime.format_clock(row["check_out"])
    return rows


# ------------------------------------------------------------------- marking
def checkout_opens_at(settings: Settings, check_in: str | None, now_clock: str) -> str | None:
    """The ``HH:MM`` check-out opens at, or ``None`` once it is already allowed."""
    start = orgtime.parse_clock(check_in)
    if start is None:
        return None
    wait_seconds = settings.min_checkout_minutes * 60
    if (orgtime.seconds_between(check_in, now_clock) or 0) >= wait_seconds:
        return None
    # Round a partial minute up, so a scan at the displayed time is always accepted.
    opens = datetime.combine(date(2000, 1, 1), start) + timedelta(seconds=wait_seconds + 59)
    return opens.strftime("%H:%M")


def mark_by_face(
    storage: Storage,
    settings: Settings,
    employee: dict,
    *,
    device_label: str | None = None,
    moment: datetime | None = None,
    similarity: float | None = None,
    source: str = "face",
    photo_bytes: bytes | None = None,
    _retry: bool = False,
) -> MarkOutcome:
    """Apply the check-in / check-out state machine for one scan."""
    moment = moment or orgtime.local_now(settings)
    day = moment.date()
    now_clock = orgtime.hhmmss(moment)

    # Night shifts: a scan after midnight belongs to the shift that began the evening before (B3 / N5).
    day = orgtime.work_date_for(storage, employee, moment)

    existing = get_row(storage, employee["id"], day)

    if locks.locked_status(storage, orgtime.period_of(day)):
        return MarkOutcome(
            ok=False, action="blocked", kind="warning",
            message="This month's payroll is already finalised — ask HR to record attendance.",
            employee=employee,
        )

    left = storage.query_one(
        "SELECT last_working_day FROM employee_exits WHERE employee_id = ? AND status IN ('approved','settled') "
        "AND last_working_day < ? ORDER BY id DESC LIMIT 1",
        (employee["id"], day.isoformat()),
    )
    if left:
        return MarkOutcome(
            ok=False, action="blocked", kind="warning",
            message=f"{employee['name']}'s last working day was {orgtime.human_date(left['last_working_day'])}.",
            employee=employee,
        )

    if employee.get("status") != "active":
        return MarkOutcome(
            ok=False, action="inactive", kind="warning",
            message=f"{employee['name']} is marked inactive in HRMS.",
            employee=employee,
        )

    leave_reversed = False
    if existing:
        status = existing["status"]

        if status == orgtime.STATUS_HOLIDAY:
            return MarkOutcome(
                ok=False, action="blocked", kind="warning",
                message=f"Today is a holiday for {employee['name']}.",
                employee=employee, attendance=existing, status=status,
                check_in=existing.get("check_in"), check_out=existing.get("check_out"),
            )

        if status == orgtime.STATUS_LEAVE:
            policy = storage.get_setting("on_leave_punch_policy", "auto_reverse")
            if policy != "auto_reverse":
                return MarkOutcome(
                    ok=False, action="blocked", kind="warning",
                    message=f"Today is on approved leave for {employee['name']}.",
                    employee=employee, attendance=existing, status=status,
                    check_in=existing.get("check_in"), check_out=existing.get("check_out"),
                )
            if existing.get("leave_id"):
                _release_leave_day(storage, existing, actor=f"punch:{source}")
            leave_reversed = True

        if existing.get("check_in") and not existing.get("check_out"):
            since_seconds = orgtime.seconds_between(existing["check_in"], now_clock) or 0
            if since_seconds < settings.kiosk_debounce_seconds:
                return MarkOutcome(
                    ok=False, action="duplicate", kind="warning",
                    message=f"{employee['name']} checked in a moment ago.",
                    employee=employee, attendance=existing, status=status,
                    check_in=existing["check_in"],
                )

            opens_at = checkout_opens_at(settings, existing["check_in"], now_clock)
            if opens_at:
                return MarkOutcome(
                    ok=False, action="too_early", kind="warning",
                    message=f"{employee['name']} can check out after {opens_at}.",
                    employee=employee, attendance=existing, status=status,
                    check_in=existing["check_in"], checkout_after=opens_at,
                )

            # Save the photo only now: a refused repeat scan never uses one.
            out_photo = None
            if photo_bytes:
                try:
                    from ..uploads import save_upload
                    stored = save_upload(settings, "punches", photo_bytes, original_name=f"out_{employee['id']}_{day.isoformat()}.jpg")
                    out_photo = stored.stored_name
                except Exception as exc:
                    logger.warning("could not save punch out photo: %s", exc)

            worked = orgtime.minutes_between(existing["check_in"], now_clock)
            half_day_threshold = orgtime.shift_for(storage, employee)["half_day_minutes"]
            new_status = status
            is_early_approved = bool(existing.get("early_leave_approved"))
            if status == orgtime.STATUS_PRESENT and worked is not None and worked < half_day_threshold and not is_early_approved:
                new_status = orgtime.STATUS_HALF_DAY
            storage.execute(
                """
                UPDATE attendance SET check_out = ?, worked_minutes = ?, status = ?, source = ?,
                                      punch_out_photo = COALESCE(?, punch_out_photo),
                                      device_label = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_clock, worked, new_status, source, out_photo, device_label, utcnow_iso(), existing["id"]),
            )
            updated = get_row(storage, employee["id"], day)
            return MarkOutcome(
                ok=True, action="check_out", kind="success",
                message=f"{employee['name']} checked out at {orgtime.format_clock(now_clock)}"
                        + (" (half day)" if new_status == orgtime.STATUS_HALF_DAY else ""),
                employee=employee, attendance=updated, status=new_status,
                check_in=existing["check_in"], check_out=now_clock, worked_minutes=worked,
            )

        if existing.get("check_out"):
            since_seconds = orgtime.seconds_between(existing["check_out"], now_clock) or 0
            if since_seconds < settings.kiosk_debounce_seconds:
                return MarkOutcome(
                    ok=False, action="duplicate", kind="warning",
                    message=f"{employee['name']} already scanned a moment ago.",
                    employee=employee, attendance=existing, status=status,
                    check_in=existing.get("check_in"), check_out=existing.get("check_out"),
                )
            corrected = _update_check_out(storage, settings, employee, existing, day, now_clock,
                                          source=source, device_label=device_label)
            if corrected is not None:
                return corrected
            return MarkOutcome(
                ok=False, action="already_done", kind="info",
                message=f"{employee['name']}'s attendance is already complete for today.",
                employee=employee, attendance=existing, status=status,
                check_in=existing.get("check_in"), check_out=existing.get("check_out"),
                worked_minutes=existing.get("worked_minutes"),
            )

        # Save check-in punch photo if provided
        in_photo = None
        if photo_bytes:
            try:
                from ..uploads import save_upload
                stored = save_upload(settings, "punches", photo_bytes, original_name=f"in_{employee['id']}_{day.isoformat()}.jpg")
                in_photo = stored.stored_name
            except Exception as exc:
                logger.warning("could not save punch in photo: %s", exc)

        # Half-day leave: the person works the other half. Record the scan, keep the
        # paid half day — never turn it into a full "present" (LV-05).
        if status == orgtime.STATUS_HALF_DAY and existing.get("leave_type"):
            storage.execute(
                "UPDATE attendance SET check_in = ?, punch_in_photo = COALESCE(?, punch_in_photo), device_label = ?, updated_at = ? WHERE id = ?",
                (now_clock, in_photo, device_label, utcnow_iso(), existing["id"]),
            )
            updated = get_row(storage, employee["id"], day)
            return MarkOutcome(
                ok=True, action="check_in", kind="success",
                message=f"{employee['name']} checked in at {orgtime.format_clock(now_clock)} (half-day leave)",
                employee=employee, attendance=updated, similarity=similarity,
                status=orgtime.STATUS_HALF_DAY, check_in=now_clock, late_minutes=0,
            )

        # Row exists without a check-in (e.g. HR marked absent, or approved leave auto-reversed).
        emp_shift = orgtime.shift_for(storage, employee)
        if (status in (orgtime.STATUS_ABSENT, orgtime.STATUS_LEAVE)
                and in_checkout_only_window(storage, employee, now_clock, emp_shift)):
            if in_photo:
                from ..uploads import delete_file
                delete_file(settings, "punches", in_photo)
            return _record_check_out_only(
                storage, settings, employee, day, now_clock, existing, source=source, device_label=device_label,
                photo_bytes=photo_bytes, similarity=similarity,
                note_prefix="punch-in auto-reversed approved leave" if leave_reversed else None)
        assessed = orgtime.late_assessment(storage, moment, shift=emp_shift)
        status_in = orgtime.STATUS_HALF_DAY if assessed["half_day"] else orgtime.STATUS_PRESENT
        note = "punch-in auto-reversed approved leave" if leave_reversed else "face scan overrode a manual entry"
        storage.execute(
            """
            UPDATE attendance SET check_in = ?, status = ?, late_minutes = ?, late_fine = ?, source = ?,
                                  punch_in_photo = COALESCE(?, punch_in_photo),
                                  device_label = ?, note = ?, leave_type = NULL, leave_id = NULL, updated_at = ?
            WHERE id = ?
            """,
            (now_clock, status_in, assessed["late_minutes"], assessed["fine"], source, in_photo, device_label, note,
             utcnow_iso(), existing["id"]),
        )
        updated = get_row(storage, employee["id"], day)
        if leave_reversed:
            try:
                from .. import notify
                msg = (
                    f"{employee['name']} had an approved leave on {orgtime.human_date(day)} "
                    f"but punched in at {orgtime.format_clock(now_clock)}. Attendance marked Present and leave returned to balance."
                )
                notify.push_hr(storage, settings, "Leave auto-reversed on punch-in", msg, "/attendance", category="leave_reversed")
                notify.push_employee(storage, settings, employee["id"], "Approved leave reversed", msg, "/me/leave", category="leave_reversed")
            except Exception as exc:
                logger.warning("leave reversal notification failed: %s", exc)
        return MarkOutcome(
            ok=True, action="check_in", kind="success",
            message=f"{employee['name']} checked in at {orgtime.format_clock(now_clock)}" + (" (leave reversed)" if leave_reversed else ""),
            employee=employee, attendance=updated, similarity=similarity,
            status=status_in, check_in=now_clock, late_minutes=assessed["late_minutes"],
            late_fine=assessed["fine"], late_half_day=assessed["half_day"],
        )

    # First scan of the day. Close to shift end it can only be the person leaving.
    if in_checkout_only_window(storage, employee, now_clock):
        kind = orgtime.day_kind(storage, day)
        off_note = {orgtime.STATUS_WEEK_OFF: "worked on a weekly off",
                    orgtime.STATUS_HOLIDAY: "worked on a holiday"}.get(kind)
        try:
            return _record_check_out_only(storage, settings, employee, day, now_clock, None, source=source,
                                          device_label=device_label, photo_bytes=photo_bytes,
                                          similarity=similarity, note_prefix=off_note)
        except sqlite3.IntegrityError:
            if _retry:
                raise
            return mark_by_face(storage, settings, employee, device_label=device_label, moment=moment,
                                similarity=similarity, source=source, photo_bytes=None, _retry=True)

    in_photo = None
    if photo_bytes:
        try:
            from ..uploads import save_upload
            stored = save_upload(settings, "punches", photo_bytes, original_name=f"in_{employee['id']}_{day.isoformat()}.jpg")
            in_photo = stored.stored_name
        except Exception as exc:
            logger.warning("could not save punch in photo: %s", exc)

    kind = orgtime.day_kind(storage, day)
    note = None
    assessed = {"late_minutes": 0, "fine": 0.0, "half_day": False}
    if kind == orgtime.STATUS_WEEK_OFF:
        note = "worked on a weekly off"
    elif kind == orgtime.STATUS_HOLIDAY:
        note = "worked on a holiday"
    else:
        emp_shift = orgtime.shift_for(storage, employee)
        assessed = orgtime.late_assessment(storage, moment, shift=emp_shift)  # no late rules on an off day
    late = assessed["late_minutes"]
    status_in = orgtime.STATUS_HALF_DAY if assessed["half_day"] else orgtime.STATUS_PRESENT
    if assessed["half_day"]:
        note = "late arrival — half day"

    now = utcnow_iso()
    try:
        storage.execute(
            """
            INSERT INTO attendance (employee_id, work_date, status, check_in, late_minutes, late_fine, source,
                                    punch_in_photo, device_label, note, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (employee["id"], day.isoformat(), status_in, now_clock, late, assessed["fine"], source,
             in_photo, device_label, note, now, now),
        )
    except sqlite3.IntegrityError:
        # Another scan of the same person (second gate, double tap) inserted the row a
        # moment ago. Replay against that row: it reports "checked in a moment ago".
        if _retry:
            raise
        if in_photo:
            from ..uploads import delete_file
            delete_file(settings, "punches", in_photo)
        return mark_by_face(storage, settings, employee, device_label=device_label, moment=moment,
                            similarity=similarity, source=source, photo_bytes=None, _retry=True)
    created = get_row(storage, employee["id"], day)
    return MarkOutcome(
        ok=True, action="check_in", kind="success",
        message=f"{employee['name']} checked in at {orgtime.format_clock(now_clock)}"
                + (f" — {late} min late" if late else "")
                + (" (half day)" if assessed["half_day"] else ""),
        employee=employee, attendance=created, similarity=similarity,
        status=status_in, check_in=now_clock, late_minutes=late,
        late_fine=assessed["fine"], late_half_day=assessed["half_day"],
    )


def _update_check_out(storage: Storage, settings: Settings, employee: dict, existing: dict, day: date,
                      now_clock: str, *, source: str, device_label: str | None) -> MarkOutcome | None:
    """A later scan replaces the check-out: the last scan of the day is when the person left.

    Someone who scanned out at 18:30 but stayed on and scans again at 20:00 is recorded as
    leaving at 20:00, and a lunchtime walk past the gate no longer locks the day as a half day.
    """
    shift = orgtime.shift_for(storage, employee)
    old_out = str(existing.get("check_out") or "")
    out_m = orgtime.shift_minutes(old_out, shift)
    now_m = orgtime.shift_minutes(now_clock, shift)
    if out_m is None or now_m is None or now_m <= out_m:
        return None
    check_in = existing.get("check_in")
    worked = orgtime.minutes_between(check_in, now_clock) if check_in else None
    status = existing["status"]
    if check_in and status == orgtime.STATUS_HALF_DAY and not existing.get("leave_type"):
        end_m = orgtime.shift_minutes(shift.get("end_time"), shift)
        shift_start = str(shift.get("start_time") or "")[:5]
        shift_end = str(shift.get("end_time") or "")[:5]
        full_day_mins = orgtime.minutes_between(shift_start, shift_end) if shift_start and shift_end else None
        # compared in shift-relative minutes so a night shift's 06:00 end is after its 22:00 start
        is_full_day = (end_m is not None and now_m >= end_m) or (
            full_day_mins is not None and worked is not None and worked >= full_day_mins)
        if is_full_day:
            # only undo a half day the early check-out caused, never one from a late arrival
            clock = orgtime.parse_clock(check_in)
            arrived = datetime.combine(day, clock, tzinfo=settings.tz) if clock else None
            if arrived is None or not orgtime.late_assessment(storage, arrived, shift=shift)["half_day"]:
                status = orgtime.STATUS_PRESENT
    storage.execute(
        "UPDATE attendance SET check_out = ?, worked_minutes = ?, status = ?, source = ?, device_label = ?, "
        "note = TRIM(COALESCE(note, '') || ' check-out moved from ' || ?), updated_at = ? WHERE id = ?",
        (now_clock, worked, status, source, device_label, old_out[:5], utcnow_iso(), existing["id"]),
    )
    updated = get_row(storage, employee["id"], day)
    return MarkOutcome(
        ok=True, action="check_out", kind="success",
        message=f"{employee['name']}'s check-out updated to {orgtime.format_clock(now_clock)}",
        employee=employee, attendance=updated, status=status,
        check_in=check_in, check_out=now_clock, worked_minutes=worked,
    )


def in_checkout_only_window(storage: Storage, employee: dict, now_clock: str, shift: dict | None = None) -> bool:
    """True when a first scan is this close to shift end that it must be the person leaving.

    ``checkout_only_window_minutes`` before shift end (default 2 hours) and any time after it,
    until the day ends (for night shifts: until the scan belongs to the next shift).
    """
    window = storage.get_int("checkout_only_window_minutes", 120)
    if window <= 0:
        return False
    shift = shift or orgtime.shift_for(storage, employee)
    end_m = orgtime.shift_minutes(shift.get("end_time"), shift)  # night shifts: already +24 h
    now_m = orgtime.shift_minutes(now_clock, shift)
    return end_m is not None and now_m is not None and now_m >= end_m - window


def _record_check_out_only(storage: Storage, settings: Settings, employee: dict, day: date, now_clock: str,
                           existing: dict | None, *, source: str, device_label: str | None,
                           photo_bytes: bytes | None, similarity: float | None, note_prefix: str | None = None,
                           ) -> MarkOutcome:
    """A first scan near shift end: record when the person left, and leave the check-in empty.

    The day then shows as a missing punch, so HR adds the check-in through a correction; the
    missing-punch policy decides what an uncorrected day costs.
    """
    out_photo = None
    if photo_bytes:
        try:
            from ..uploads import save_upload
            stored = save_upload(settings, "punches", photo_bytes, original_name=f"out_{employee['id']}_{day.isoformat()}.jpg")
            out_photo = stored.stored_name
        except Exception as exc:
            logger.warning("could not save punch out photo: %s", exc)
    note = "; ".join(part for part in (note_prefix, CHECKOUT_ONLY_NOTE) if part)
    now = utcnow_iso()
    if existing:
        storage.execute(
            """
            UPDATE attendance SET status = ?, check_in = NULL, check_out = ?, worked_minutes = NULL,
                                  late_minutes = 0, late_fine = 0, source = ?,
                                  punch_out_photo = COALESCE(?, punch_out_photo), device_label = ?, note = ?,
                                  leave_type = NULL, leave_id = NULL, updated_at = ?
            WHERE id = ?
            """,
            (orgtime.STATUS_PRESENT, now_clock, source, out_photo, device_label, note, now, existing["id"]),
        )
    else:
        storage.execute(
            """
            INSERT INTO attendance (employee_id, work_date, status, check_out, late_minutes, late_fine, source,
                                    punch_out_photo, device_label, note, created_at, updated_at)
            VALUES (?,?,?,?,0,0,?,?,?,?,?,?)
            """,
            (employee["id"], day.isoformat(), orgtime.STATUS_PRESENT, now_clock, source, out_photo,
             device_label, note, now, now),
        )
    updated = get_row(storage, employee["id"], day)
    return MarkOutcome(
        ok=True, action="check_out", kind="success",
        message=f"{employee['name']} checked out at {orgtime.format_clock(now_clock)}. "
                "There was no check-in today, so HR needs to add it.",
        employee=employee, attendance=updated, similarity=similarity, status=orgtime.STATUS_PRESENT,
        check_in=None, check_out=now_clock,
    )


def mark_offline_scan(
    storage: Storage,
    settings: Settings,
    employee: dict,
    *,
    moment: datetime,
    device_label: str | None = None,
    similarity: float | None = None,
    photo_bytes: bytes | None = None,
) -> MarkOutcome:
    """Apply a scan taken while the gate had no network, at the time it was taken.

    A scan older than the day's recorded check-in cannot be placed safely: it would
    change the person's late mark and hours, so it is refused and HR decides.
    """
    work_d = orgtime.work_date_for(storage, employee, moment)
    existing = get_row(storage, employee["id"], work_d)
    if existing and existing.get("check_in"):
        shift = orgtime.shift_for(storage, employee)
        in_hhmm = existing["check_in"][:5]
        scan_hhmm = orgtime.hhmmss(moment)[:5]
        # For night shifts (start > end), post-midnight times (00:00..end) are AFTER pre-midnight check-in.
        is_night = (shift.get("start_time") or "") > (shift.get("end_time") or "")
        in_post_mid = is_night and in_hhmm < (shift.get("start_time") or "")
        scan_post_mid = is_night and scan_hhmm < (shift.get("start_time") or "")
        if (scan_post_mid, orgtime.hhmmss(moment)) < (in_post_mid, existing["check_in"]):
            return MarkOutcome(
                ok=False, action="out_of_order", kind="warning",
                message=f"An offline scan at {scan_hhmm} is earlier than the recorded check-in.",
                employee=employee, attendance=existing, status=existing["status"], check_in=existing["check_in"],
                check_out=existing.get("check_out"),
            )
    return mark_by_face(storage, settings, employee, device_label=device_label, moment=moment,
                        similarity=similarity, source="face_offline", photo_bytes=photo_bytes)


def mark_manual(
    storage: Storage,
    *,
    employee_id: int,
    work_date: str,
    status: str,
    check_in: str | None = None,
    check_out: str | None = None,
    leave_type: str | None = None,
    note: str | None = None,
    late_fine: float | str | None = None,
    waive_fine: bool = False,
    actor: str | None = None,
    release_leave: bool = False,
    early_leave: bool = False,
    allow_negative: bool = False,
) -> dict:
    """HR override / correction for any employee-day.

    A day that belongs to an approved leave is only overwritten when the caller
    confirms with ``release_leave`` — the day then goes back to the balance (F3).
    """
    employee = employees_service.require_employee(storage, employee_id)
    day = orgtime.parse_date(work_date)
    locks.assert_period_open(storage, day)
    if status not in orgtime.ALL_STATUSES:
        raise employees_service.ValidationError(f"Unknown status '{status}'.")
    # Nobody can have been present, absent or on a half day on a date that has not come yet.
    # Planned time off is the one thing that can be entered ahead.
    if status in FUTURE_BLOCKED_STATUSES and day > orgtime.today(storage.settings):
        raise employees_service.ValidationError(
            f"{orgtime.human_date(day)} has not come yet, so it cannot be marked "
            f"{orgtime.STATUS_LABELS.get(status, status).lower()}. For planned time off, mark it as leave."
        )
    if leave_type not in orgtime.ALL_LEAVE_TYPES:
        leave_type = None
    if status == orgtime.STATUS_LEAVE and leave_type is None:
        # never assume "paid": that pays the day in full and charges no bucket
        raise employees_service.ValidationError(
            "Choose the leave type (paid, sick, casual or unpaid) for a leave day."
        )
    # A half day keeps no leave type unless HR picks one: the other half is then
    # unpaid (0.5 LOP), never silently paid leave (PAY-01).
    if status not in (orgtime.STATUS_LEAVE, orgtime.STATUS_HALF_DAY):
        leave_type = None

    check_in = (check_in or "").strip() or None
    check_out = (check_out or "").strip() or None

    # Absent and Leave never store punch times (PagarBook attendance standard)
    if status in (orgtime.STATUS_ABSENT, orgtime.STATUS_LEAVE):
        check_in = None
        check_out = None

    if check_in:
        parsed = orgtime.parse_clock(check_in)
        if parsed is None:
            raise employees_service.ValidationError(f"'{check_in}' is not a valid check-in time.")
        check_in = parsed.strftime("%H:%M:%S")
    if check_out:
        parsed = orgtime.parse_clock(check_out)
        if parsed is None:
            raise employees_service.ValidationError(f"'{check_out}' is not a valid check-out time.")
        check_out = parsed.strftime("%H:%M:%S")

    worked = orgtime.minutes_between(check_in, check_out) if (check_in and check_out) else None
    existing = get_row(storage, employee_id, day)
    late, fine = 0, 0.0
    emp_shift = orgtime.shift_for(storage, employee)
    if check_in and orgtime.day_kind(storage, day) == "working":
        assessed = orgtime.late_assessment(storage, datetime.combine(day, orgtime.parse_clock(check_in)), shift=emp_shift)
        late, fine = assessed["late_minutes"], assessed["fine"]
        if status == orgtime.STATUS_PRESENT:
            is_manual_override = note and note != "late arrival — half day"
            if assessed["half_day"] and not is_manual_override:
                status = orgtime.STATUS_HALF_DAY  # late-arrival policy: a half day, no fine
                if not note:
                    note = "late arrival — half day"
        elif status == orgtime.STATUS_HALF_DAY:
            existing_note = existing.get("note") if existing else None
            is_late_half_day = (note == "late arrival — half day") or (existing_note == "late arrival — half day")
            if is_late_half_day and not assessed["half_day"]:
                # The updated check-in time is no longer late enough for half day; promote to present.
                status = orgtime.STATUS_PRESENT
                if note == "late arrival — half day":
                    note = None

    if early_leave:
        status = orgtime.STATUS_PRESENT
        fine = 0.0
        if not note:
            note = "Approved Early Leave"
        elif "Early Leave" not in note:
            note = f"{note} · Approved Early Leave".strip(" ·")
    elif waive_fine:
        fine = 0.0
        if not note:
            note = "Fine waived by HR"
    elif late_fine is not None and str(late_fine).strip() != "":
        fine = max(0.0, float(late_fine))

    now = utcnow_iso()
    early_val = 1 if early_leave else (1 if (existing and existing.get("early_leave_approved") and status == orgtime.STATUS_PRESENT) else 0)
    # A leave day (or a half day with a leave type) is booked as a real leave request,
    # so it is checked against the bucket and taken from the balance like any other leave.
    books_leave = leave_type is not None and status in (orgtime.STATUS_LEAVE, orgtime.STATUS_HALF_DAY)
    same_booking = bool(
        books_leave and existing and existing.get("leave_id")
        and existing.get("status") == status and existing.get("leave_type") == leave_type
    )
    if existing and existing.get("leave_id") and not same_booking:
        if not release_leave:
            raise LeaveDayConflict(
                f"{orgtime.human_date(day)} is on approved leave (#{existing['leave_id']}). Confirm that the leave "
                "day should be given back to the balance, then save again."
            )
        _release_leave_day(storage, existing, actor=actor)
    leave_id = existing.get("leave_id") if same_booking else None
    if books_leave and not same_booking:
        from . import leave as leave_service  # leave builds on this module

        leave_id = leave_service.book_hr_day(
            storage, storage.settings, employee_id=employee_id, day=day, leave_type=leave_type,
            days=0.5 if status == orgtime.STATUS_HALF_DAY else 1.0, reason=note, actor=actor,
            allow_negative=allow_negative,
        )
    if existing:
        storage.execute(
            """
            UPDATE attendance SET status = ?, check_in = ?, check_out = ?, late_minutes = ?, late_fine = ?,
                                  worked_minutes = ?, leave_type = ?, source = 'manual', note = ?,
                                  leave_id = ?, early_leave_approved = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, check_in, check_out, late, fine, worked, leave_type, note, leave_id, early_val, now,
             existing["id"]),
        )
    else:
        storage.execute(
            """
            INSERT INTO attendance (employee_id, work_date, status, check_in, check_out, late_minutes, late_fine,
                                    worked_minutes, leave_type, source, note, leave_id, early_leave_approved,
                                    created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?, 'manual', ?,?,?,?,?)
            """,
            (employee_id, day.isoformat(), status, check_in, check_out, late, fine, worked, leave_type,
             note, leave_id, early_val, now, now),
        )
    storage.audit(actor=actor, action="mark_attendance", entity="employee", entity_id=employee_id,
                  detail=f"{day.isoformat()} → {status}")
    from . import deductions as deductions_service
    deductions_service.sync_single_attendance_fine(
        storage, employee_id, day.isoformat(), fine, note=note, actor=actor
    )
    row = get_row(storage, employee_id, day)
    assert row is not None
    return row


def waive_fine(
    storage: Storage,
    *,
    employee_id: int,
    work_date: str,
    reason: str | None = None,
    actor: str | None = None,
) -> dict:
    """Waive an attendance late fine for an employee-day."""
    day = orgtime.parse_date(work_date)
    locks.assert_period_open(storage, day)
    existing = get_row(storage, employee_id, day)
    if not existing:
        raise employees_service.ValidationError(f"No attendance entry found on {orgtime.human_date(work_date)}.")
    old_fine = float(existing.get("late_fine") or 0.0)
    now = utcnow_iso()
    user_note = (reason or "").strip() or "Fine waived by HR"
    combined_note = (existing.get("note") or "")
    if user_note not in combined_note:
        combined_note = f"{combined_note} · {user_note}".strip(" ·")
    storage.execute(
        "UPDATE attendance SET late_fine = 0, note = ?, updated_at = ? WHERE id = ?",
        (combined_note, now, existing["id"]),
    )
    storage.audit(actor=actor, action="waive_fine", entity="attendance", entity_id=existing["id"],
                  detail=f"employee_id={employee_id} date={work_date} old_fine={old_fine} reason={user_note}")
    from . import deductions as deductions_service
    deductions_service.sync_single_attendance_fine(
        storage, employee_id, day.isoformat(), 0.0, note=user_note, actor=actor
    )
    updated = get_row(storage, employee_id, day)
    assert updated is not None
    return updated


class LeaveDayConflict(employees_service.ValidationError):
    """Raised when a correction would overwrite an approved leave day without confirmation."""


def _release_leave_day(storage: Storage, row: dict, *, actor: str | None = None) -> None:
    """A leave day is being overwritten: give that day back to the balance (LV-07)."""
    leave = storage.query_one("SELECT * FROM leave_requests WHERE id = ?", (row["leave_id"],))
    if leave is None or leave["status"] != "approved":
        return
    charged = 0.5 if row["status"] == orgtime.STATUS_HALF_DAY else 1.0
    remaining = round(float(leave["days"]) - charged, 2)
    if remaining <= 0:
        storage.execute("UPDATE leave_requests SET status = 'cancelled', decided_at = ? WHERE id = ?",
                        (utcnow_iso(), leave["id"]))
    else:
        storage.execute("UPDATE leave_requests SET days = ? WHERE id = ?", (remaining, leave["id"]))
    storage.audit(actor=actor, action="leave_day_released", entity="employee", entity_id=row["employee_id"],
                  detail=f"leave #{leave['id']} {row['work_date']} → {remaining:g} day(s) left")


def clear_day(storage: Storage, *, employee_id: int, work_date: str, actor: str | None = None) -> None:
    locks.assert_period_open(storage, work_date)
    existing = get_row(storage, employee_id, work_date)
    if existing and existing.get("leave_id"):
        _release_leave_day(storage, existing, actor=actor)
    storage.execute(
        "DELETE FROM attendance WHERE employee_id = ? AND work_date = ?", (employee_id, work_date[:10])
    )
    storage.audit(actor=actor, action="clear_attendance", entity="employee", entity_id=employee_id,
                  detail=work_date[:10])


# ---------------------------------------------------------------- dashboards
def dashboard(storage: Storage, settings: Settings, day: date | None = None, *, include_trend: bool = True,
              departments: list[str] | None = None) -> dict:
    day = day or orgtime.today(settings)
    rows = daily_rows(storage, settings, day)
    dept_sql, dept_params = employees_service.department_clause(departments)
    if dept_sql:
        rows = [row for row in rows if str(row.get("department") or "").strip().lower() in dept_params]
    kind = orgtime.day_kind(storage, day)

    counts = {
        "total": len(rows),
        "present": 0,
        "late": 0,
        "half_day": 0,
        "leave": 0,
        "absent": 0,
        "not_marked": 0,
        "week_off": 0,
        "holiday": 0,
    }
    working = 0
    for row in rows:
        status = row["effective_status"]
        counts["late"] += 1 if row["is_late"] else 0
        if status == orgtime.STATUS_PRESENT:
            counts["present"] += 1
        elif status == orgtime.STATUS_HALF_DAY:
            counts["half_day"] += 1
        elif status == orgtime.STATUS_LEAVE:
            counts["leave"] += 1
        elif status == orgtime.STATUS_ABSENT:
            counts["absent"] += 1
        elif status == orgtime.STATUS_PENDING:
            counts["not_marked"] += 1
        elif status == orgtime.STATUS_WEEK_OFF:
            counts["week_off"] += 1
        elif status == orgtime.STATUS_HOLIDAY:
            counts["holiday"] += 1
        if status not in (orgtime.STATUS_WEEK_OFF, orgtime.STATUS_HOLIDAY):
            working += 1

    attended = counts["present"] + counts["half_day"] * 0.5 + counts["leave"]
    counts["attendance_percent"] = round(attended / working * 100, 1) if working else 0.0

    trend = []
    if include_trend:
        start_day = day.fromordinal(day.toordinal() - 6)
        trend_counts = {
            r["work_date"]: int(r["n"])
            for r in storage.query(
                "SELECT a.work_date, COUNT(*) AS n FROM attendance a "
                + ("JOIN employees e ON e.id = a.employee_id " if dept_sql else "")
                + "WHERE a.work_date BETWEEN ? AND ? AND a.status IN ('present','half_day') "
                + (f"AND {dept_sql} " if dept_sql else "")
                + "GROUP BY a.work_date",
                (start_day.isoformat(), day.isoformat(), *dept_params),
            )
        }
        for offset in range(6, -1, -1):
            past = day.fromordinal(day.toordinal() - offset)
            past_iso = past.isoformat()
            past_kind = orgtime.day_kind(storage, past)
            trend.append(
                {
                    "day": past_iso,
                    "label": past.strftime("%a"),
                    "value": trend_counts.get(past_iso, 0),
                    "is_off": past_kind in (orgtime.STATUS_WEEK_OFF, orgtime.STATUS_HOLIDAY),
                }
            )
        peak = max((item["value"] for item in trend), default=0) or 1
        for item in trend:
            item["percent"] = round(item["value"] / peak * 100)

    return {
        "day": day,
        "day_label": orgtime.human_day(day),
        "kind": kind,
        "counts": counts,
        "rows": rows,
        "trend": trend,
        "recent": recent_scans(storage, limit=8, day=day, departments=departments),
        "headcount": employees_service.stats(storage, departments),
    }


def monthly_register(
    storage: Storage,
    settings: Settings,
    period: str,
    *,
    department: str | list[str] | None = None,
    include_inactive: bool = False,
) -> dict:
    """Employees × days matrix used by the attendance register screen and CSV."""
    start, end = orgtime.month_bounds(period)
    status_filter = "WHERE e.status = 'active'" if not include_inactive else "WHERE 1=1"
    dept_sql, params = employees_service.department_clause(department)
    if dept_sql:
        status_filter += f" AND {dept_sql}"
    staff = storage.query(
        f"SELECT e.id, e.code, e.name, e.department, e.designation, e.joined_on, e.shift_id FROM employees e {status_filter} "
        "ORDER BY e.name COLLATE NOCASE",
        params,
    )

    rows_by_key = {
        (row["employee_id"], row["work_date"]): row
        for row in storage.query(
            "SELECT * FROM attendance WHERE work_date BETWEEN ? AND ?", (start.isoformat(), end.isoformat())
        )
    }

    days = []
    today_date = orgtime.today(settings)
    for day in orgtime.each_day(start, end):
        kind = orgtime.day_kind(storage, day)
        days.append(
            {
                "iso": day.isoformat(),
                "day": day.day,
                "weekday": day.strftime("%a"),
                "weekday_short": day.strftime("%a")[0],
                "is_week_off": kind == orgtime.STATUS_WEEK_OFF,
                "is_holiday": kind == orgtime.STATUS_HOLIDAY,
                "holiday_name": orgtime.holiday_name(storage, day),
                "is_future": day > today_date,
                "is_today": day == today_date,
            }
        )

    register_rows = []
    marks_per_half_lop = orgtime.late_marks_rule(storage)
    missing_policy = storage.get_setting("missing_punch_policy", "absent")
    shifts = orgtime.shifts_by_id(storage)
    future_entries = []  # present/absent/half day typed in for a date that has not come (before that was refused)
    for person in staff:
        window = employment_window(storage, person, start, end)
        tally = {key: 0 for key in DAY_CLASSES}
        totals = {"late": 0, "worked_minutes": 0, "fines": 0.0}
        cells = []
        for day, day_date in zip(days, orgtime.each_day(start, end)):
            record = rows_by_key.get((person["id"], day["iso"]))
            if record and day["is_future"] and record["status"] in FUTURE_BLOCKED_STATUSES:
                # not counted, and listed above the register so HR can clear it
                future_entries.append({"employee": person, "iso": day["iso"], "label": orgtime.human_date(day_date),
                                       "status": orgtime.STATUS_LABELS.get(record["status"], record["status"])})
                record = None
            kind = (orgtime.STATUS_HOLIDAY if day["is_holiday"]
                    else orgtime.STATUS_WEEK_OFF if day["is_week_off"] else "working")
            cls = classify_day(record, kind, day_date, today_date, window, missing_punch_policy=missing_policy)
            tally[cls] += 1
            cell = {"status": _CLASS_STATUS[cls], "cls": cls, "code": _CLASS_CODE[cls], "css": _CLASS_CSS[cls]}
            if record and cls != "not_employed":
                fine_amount = float(record.get("late_fine") or 0.0)
                has_in = bool(record.get("check_in") and str(record.get("check_in")).strip())
                has_out = bool(record.get("check_out") and str(record.get("check_out")).strip())
                missing_out = has_in != has_out  # either punch missing: forgot to scan in, or to scan out
                cell.update(
                    check_in=orgtime.format_clock(record["check_in"]),
                    check_out=orgtime.format_clock(record["check_out"]),
                    late_minutes=record["late_minutes"], worked_minutes=record["worked_minutes"],
                    late_fine=fine_amount,
                    has_fine=(fine_amount > 0),
                    missing_out=missing_out,
                    early_leave_approved=bool(record.get("early_leave_approved")),
                    leave_type=record["leave_type"], note=record["note"],
                    title=_cell_title(record, effective_status=_CLASS_STATUS[cls]),
                )
                if record["late_minutes"]:
                    totals["late"] += 1
                if fine_amount > 0:
                    totals["fines"] += fine_amount
                if record["worked_minutes"]:
                    totals["worked_minutes"] += int(record["worked_minutes"])
                if missing_out:
                    totals["missing_out"] = totals.get("missing_out", 0) + 1
            else:
                cell["late_fine"] = 0.0
                cell["has_fine"] = False
                cell["title"] = {
                    "week_off": "Weekly off", "holiday": day["holiday_name"] or "Holiday",
                    "pending": "Not marked yet", "future": "Not marked yet",
                    "absent": "Absent (no scan, no leave)", "not_employed": "Not employed (before joining / after leaving)",
                }[cls]
            cells.append(cell)

        figures = pay_figures(tally, totals["late"], marks_per_half_lop)
        totals["fines"] = round(totals["fines"], 2)
        totals.update(
            present=tally["present"], half_day=tally["half_paid"] + tally["half_unpaid"],
            leave=tally["leave_paid"] + tally["leave_unpaid"], unpaid_leave=tally["leave_unpaid"],
            paid_leave=tally["leave_paid"], absent=tally["absent"], not_employed=tally["not_employed"],
            payable_days=figures["present_days"] + figures["paid_leave_days"], lop_days=figures["lop_days"],
        )
        register_rows.append({"employee": person, "cells": cells, "totals": totals,
                              "shift": orgtime.shift_for(storage, person, shifts)})

    day_totals = []
    for index in range(len(days)):
        present = sum(1 for row in register_rows if row["cells"][index]["status"] == orgtime.STATUS_PRESENT)
        half = sum(1 for row in register_rows if row["cells"][index]["status"] == orgtime.STATUS_HALF_DAY)
        on_leave = sum(1 for row in register_rows if row["cells"][index]["status"] == orgtime.STATUS_LEAVE)
        fined = sum(1 for row in register_rows if row["cells"][index].get("has_fine"))
        day_totals.append({"present": present, "half_day": half, "leave": on_leave, "fined": fined})

    grand_total_fines = round(sum(row["totals"]["fines"] for row in register_rows), 2)

    return {
        "period": period,
        "label": orgtime.month_label(period),
        "days": days,
        "day_totals": day_totals,
        "rows": register_rows,
        "future_entries": future_entries,
        "total_fines": grand_total_fines,
        "department": department,
        "departments": employees_service.departments(storage),
        "shift_names": sorted({row["shift"]["name"] or DEFAULT_SHIFT_LABEL for row in register_rows}),
    }


DEFAULT_SHIFT_LABEL = "Company shift"


def lop_ledger(storage: Storage, settings: Settings, period: str,
               departments: str | list[str] | None = None) -> dict:
    """Who lost pay this month and for which days: the register's own figures, explained."""
    register = monthly_register(storage, settings, period, department=departments)
    slips = {slip["employee_id"]: slip for slip in storage.query(
        "SELECT employee_id, monthly_gross, earned_gross FROM payslips WHERE period = ?", (period,)
    )}
    rows = []
    for row in register["rows"]:
        if not row["totals"]["lop_days"]:
            continue
        days = {"absent": [], "leave_unpaid": [], "half_unpaid": []}
        for day, cell in zip(register["days"], row["cells"]):
            if cell["cls"] in days:
                days[cell["cls"]].append(day["day"])
        slip = slips.get(row["employee"]["id"])
        rows.append({
            "employee": row["employee"],
            "absent": days["absent"],
            "unpaid_leave": days["leave_unpaid"],
            "half_unpaid": days["half_unpaid"],
            "late_lop": row["totals"]["lop_days"] - len(days["absent"]) - len(days["leave_unpaid"])
                        - 0.5 * len(days["half_unpaid"]),
            "lop_days": row["totals"]["lop_days"],
            "salary_cut": max(0.0, float(slip["monthly_gross"]) - float(slip["earned_gross"])) if slip else None,
        })
    return {"period": period, "label": register["label"], "rows": rows,
            "total_days": sum(row["lop_days"] for row in rows)}


_CLASS_STATUS = {
    "present": orgtime.STATUS_PRESENT, "half_paid": orgtime.STATUS_HALF_DAY, "half_unpaid": orgtime.STATUS_HALF_DAY,
    "leave_paid": orgtime.STATUS_LEAVE, "leave_unpaid": orgtime.STATUS_LEAVE, "absent": orgtime.STATUS_ABSENT,
    "week_off": orgtime.STATUS_WEEK_OFF, "holiday": orgtime.STATUS_HOLIDAY, "pending": orgtime.STATUS_PENDING,
    "future": orgtime.STATUS_PENDING, "not_employed": orgtime.STATUS_NOT_EMPLOYED,
}
_CLASS_CODE = {
    # ui-ux.md 5.2: P present, A absent, H half day, L paid leave, U unpaid leave, – off.
    "present": "P", "half_paid": "H", "half_unpaid": "H", "leave_paid": "L", "leave_unpaid": "U",
    "absent": "A", "week_off": "–", "holiday": "–", "pending": "·", "future": "·", "not_employed": "",
}
_CLASS_CSS = {
    "present": "P", "half_paid": "half", "half_unpaid": "half", "leave_paid": "leave", "leave_unpaid": "leave",
    "absent": "A", "week_off": "W", "holiday": "H", "pending": "pending", "future": "pending",
    "not_employed": "ne",
}


def _cell_code(status: str) -> str:
    return {
        orgtime.STATUS_PRESENT: "P",
        orgtime.STATUS_ABSENT: "A",
        orgtime.STATUS_HALF_DAY: "H",
        orgtime.STATUS_LEAVE: "L",
        orgtime.STATUS_WEEK_OFF: "–",
        orgtime.STATUS_HOLIDAY: "–",
        orgtime.STATUS_PENDING: "·",
    }.get(status, "?")


def _cell_title(record: dict, *, effective_status: str | None = None) -> str:
    status_val = effective_status or record["status"]
    label = orgtime.STATUS_LABELS.get(status_val, status_val)
    if effective_status and effective_status != record["status"]:
        label = f"{label} (missing punch)"
    bits = [label]
    if record.get("check_in"):
        bits.append(f"in {orgtime.format_clock(record['check_in'])}")
    if record.get("check_out"):
        bits.append(f"out {orgtime.format_clock(record['check_out'])}")
    elif record.get("check_in"):
        bits.append("⚠️ no check-out")
    if record.get("check_out") and not record.get("check_in"):
        bits.append("⚠️ no check-in")
    if record.get("late_minutes"):
        bits.append(f"late {record['late_minutes']}m" + (f" · fine ₹{record['late_fine']:g}" if record.get("late_fine") else ""))
    if record.get("worked_minutes"):
        bits.append(orgtime.format_minutes(record["worked_minutes"]))
    if record.get("leave_type"):
        bits.append(orgtime.LEAVE_LABELS.get(record["leave_type"], record["leave_type"]))
    label = orgtime.source_label(record)
    if label:
        bits.append(label)
    if orgtime.user_note(record):
        bits.append(orgtime.user_note(record))
    return " · ".join(bits)


def register_csv(register: dict) -> str:
    """Flat CSV of the monthly register (one row per employee per day)."""
    lines = ["\ufeffEmployee Code,Employee Name,Department,Date,Status,Check In,Check Out,Late (min),Worked,Leave Type,Note"]
    for row in register["rows"]:
        employee = row["employee"]
        for day, cell in zip(register["days"], row["cells"]):
            fields = [
                employee["code"],
                employee["name"],
                employee.get("department") or "",
                day["iso"],
                cell.get("status", ""),
                cell.get("check_in") or "",
                cell.get("check_out") or "",
                str(cell.get("late_minutes") or 0),
                str(cell.get("worked_minutes") or ""),
                cell.get("leave_type") or "",
                (cell.get("title") or "").replace(",", ";"),
            ]
            lines.append(",".join(_csv_safe(value) for value in fields))
    return "\n".join(lines) + "\n"


def summary_csv(register: dict) -> str:
    """One summary row per employee (what HR actually pastes into a sheet)."""
    lines = ["Employee Code,Employee Name,Department,Present,Half Days,Leave Marks,Absent,Late Marks,Payable Days"]
    for row in register["rows"]:
        employee, totals = row["employee"], row["totals"]
        lines.append(
            ",".join(
                _csv_safe(value)
                for value in (
                    employee["code"],
                    employee["name"],
                    employee.get("department") or "",
                    f"{totals['present']:g}",
                    f"{totals['half_day']:g}",
                    f"{totals['leave']:g}",
                    f"{totals['absent']:g}",
                    f"{totals['late']:g}",
                    f"{totals['payable_days']:g}",
                )
            )
        )
    return "\n".join(lines) + "\n"


def _csv_safe(value: object) -> str:
    return csv_cell(value)  # formula-safe; see services/csvsafe.py


def recalculate_employee_attendance(
    storage: Storage,
    employee_id: int,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    actor: str = "system",
) -> dict:
    """Recalculate attendance records for an employee within a date range (default: current month)
    based on their currently assigned shift.
    """
    employee = storage.query_one("SELECT * FROM employees WHERE id = ?", (employee_id,))
    if not employee:
        return {"updated": 0, "changes": []}

    today = orgtime.today(storage.settings)
    start_date = start_date or today.replace(day=1)
    end_date = end_date or orgtime.month_bounds(today.strftime("%Y-%m"))[1]
    locks.assert_period_open(storage, start_date.isoformat(), end_date.isoformat())

    emp_shift = orgtime.shift_for(storage, employee)

    rows = storage.query(
        """
        SELECT * FROM attendance
        WHERE employee_id = ? AND work_date BETWEEN ? AND ?
        ORDER BY work_date
        """,
        (employee_id, start_date.isoformat(), end_date.isoformat()),
    )

    updated_count = 0
    now = utcnow_iso()
    changes = []
    fine_syncs: list[tuple[str, float]] = []

    with storage.transaction():
        for r in rows:
            check_in = r.get("check_in")
            if not check_in:
                continue
            day = orgtime.parse_date(r["work_date"])
            if orgtime.day_kind(storage, day) != "working":
                continue

            parsed_in = orgtime.parse_clock(check_in)
            if not parsed_in:
                continue

            check_in_dt = datetime.combine(day, parsed_in)
            assessed = orgtime.late_assessment(storage, check_in_dt, shift=emp_shift)
            new_late = assessed["late_minutes"]
            new_fine = assessed["fine"]
            status = r["status"]
            note = r.get("note")

            if status == orgtime.STATUS_PRESENT:
                is_manual_override = note and note != "late arrival — half day"
                if assessed["half_day"] and not is_manual_override:
                    status = orgtime.STATUS_HALF_DAY
                    if not note:
                        note = "late arrival — half day"
            elif status == orgtime.STATUS_HALF_DAY:
                is_late_half_day = (note == "late arrival — half day")
                if is_late_half_day and not assessed["half_day"]:
                    status = orgtime.STATUS_PRESENT
                    note = None

            check_out = r.get("check_out")
            worked = orgtime.minutes_between(check_in, check_out) if (check_in and check_out) else r.get("worked_minutes")

            old_fine = float(r.get("late_fine") or 0.0)
            if (
                new_late != r.get("late_minutes")
                or abs(float(new_fine) - old_fine) > 0.01
                or status != r.get("status")
                or note != r.get("note")
            ):
                storage.execute_tx(
                    """
                    UPDATE attendance
                    SET status = ?, late_minutes = ?, late_fine = ?, worked_minutes = ?, note = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, new_late, new_fine, worked, note, now, r["id"]),
                )
                fine_syncs.append((r["work_date"], new_fine))
                updated_count += 1
                changes.append({
                    "date": r["work_date"],
                    "old_late": r.get("late_minutes"),
                    "new_late": new_late,
                    "old_fine": old_fine,
                    "new_fine": new_fine,
                    "old_status": r.get("status"),
                    "new_status": status,
                })

        if updated_count > 0:
            storage.audit(
                actor=actor,
                action="recalculate_shift_attendance",
                entity="employee",
                entity_id=employee_id,
                detail=f"Recalculated {updated_count} attendance rows ({start_date} to {end_date}) for shift {employee.get('shift_id')}",
            )

    if updated_count > 0:
        from . import deductions as deductions_service
        for w_date, w_fine in fine_syncs:
            deductions_service.sync_single_attendance_fine(storage, employee_id, w_date, w_fine, actor=actor)
        from . import recognition as recognition_service
        recognition_service.clear_cache(storage, storage.settings)

    return {"updated": updated_count, "changes": changes}

