"""Attendance pages: today's board, manual corrections and the monthly register."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import notify
from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, paginate, redirect, render, return_target
from ..forms import Day, DayOrBlank, DayOrNone, MonthOrNone
from ..services import attendance as attendance_service
from ..services import employees as employees_service
from ..services import locks, orgtime

from ..rbac import deny_if_dept_scoped, scope_departments, user_has_permission

router = APIRouter(prefix="/attendance", tags=["attendance"])


@router.get("")
def daily(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    day: DayOrNone = None,
    work_mode: str | None = None,
    department: str | None = None,
    status_filter: str | None = None,
    q: str | None = None,
):
    target = orgtime.parse_date(day) if day else orgtime.today(settings)
    all_rows = attendance_service.daily_rows(storage, settings, target)
    if user.is_limited:
        from ..rbac import filter_by_dept_scope, get_user_rbac

        scope = get_user_rbac(storage, user.id)["dept_scope"]
        if scope:
            all_rows = filter_by_dept_scope(all_rows, scope)
    counts = {
        "present": 0, "late": 0, "half_day": 0, "leave": 0, "absent": 0, "pending": 0,
        "wfh_present": 0, "office_present": 0, "total_wfh": 0, "total_office": 0,
    }
    for row in all_rows:
        is_wfh_emp = bool(row.get("remote_work_enabled"))
        if is_wfh_emp:
            counts["total_wfh"] += 1
        else:
            counts["total_office"] += 1

        if row["effective_status"] == orgtime.STATUS_PRESENT:
            counts["present"] += 1
        elif row["effective_status"] == orgtime.STATUS_HALF_DAY:
            counts["half_day"] += 1
        elif row["effective_status"] == orgtime.STATUS_LEAVE:
            counts["leave"] += 1
        elif row["effective_status"] == orgtime.STATUS_ABSENT:
            counts["absent"] += 1
        elif row["effective_status"] == orgtime.STATUS_PENDING:
            counts["pending"] += 1

        is_present_status = row["effective_status"] in (orgtime.STATUS_PRESENT, orgtime.STATUS_HALF_DAY)
        if is_present_status or row.get("check_in"):
            if is_wfh_emp or row.get("is_remote_punch"):
                counts["wfh_present"] += 1
            else:
                counts["office_present"] += 1

        if row["is_late"]:
            counts["late"] += 1

    # Apply filters for display
    filtered_rows = []
    q_norm = (q or "").strip().lower()
    for row in all_rows:
        # Work mode filter
        if work_mode:
            wm = str(work_mode).strip().lower()
            if wm in ("remote", "wfh") and not row.get("remote_work_enabled"):
                continue
            elif wm in ("office", "onsite", "on_site") and row.get("remote_work_enabled"):
                continue
        # Department filter
        if department and department != "all":
            if (row.get("department") or "").strip().lower() != department.strip().lower():
                continue
        # Status filter
        if status_filter and status_filter != "all":
            sf = status_filter.strip().lower()
            if sf == "late":
                if not row.get("is_late"):
                    continue
            elif row["effective_status"] != sf:
                continue
        # Search query filter (name, code, designation)
        if q_norm:
            text = f"{row.get('name') or ''} {row.get('code') or ''} {row.get('designation') or ''}".lower()
            if not all(term in text for term in q_norm.split()):
                continue
        filtered_rows.append(row)

    return render(
        request,
        "attendance.html",
        active="attendance",
        user=user,
        day=target,
        day_iso=target.isoformat(),
        day_label=orgtime.human_day(target),
        is_today=(target == orgtime.today(settings)),
        is_future=(target > orgtime.today(settings)),
        kind=orgtime.day_kind(storage, target),
        holiday=orgtime.holiday_name(storage, target),
        rows=filtered_rows,
        counts=counts,
        departments=employees_service.departments(storage),
        filters={
            "work_mode": work_mode or "",
            "department": department or "",
            "status_filter": status_filter or "",
            "q": q or "",
        },
        statuses=orgtime.ALL_STATUSES,
        leave_types=orgtime.ALL_LEAVE_TYPES,
        leave_labels=orgtime.LEAVE_LABELS,
        previous_day=(target.fromordinal(target.toordinal() - 1)).isoformat(),
        next_day=(target.fromordinal(target.toordinal() + 1)).isoformat(),
        shift_start=storage.get_setting("shift_start", "09:30"),
        shift_end=storage.get_setting("shift_end", "18:30"),
    )


def _require_attendance_manage(storage, user: SessionUser) -> None:
    if not user_has_permission(storage, user, "attendance.manage"):
        raise HTTPException(status_code=403, detail="Permission 'attendance.manage' is required.")


@router.post("/mark")
def mark(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    employee_id: int = Form(...),
    work_date: str = Form(...),
    status: str = Form(...),
    check_in: str = Form(""),
    check_out: str = Form(""),
    leave_type: str = Form(""),
    note: str = Form(""),
    late_fine: str = Form(""),
    waive_fine: str = Form(""),
    return_day: DayOrBlank = Form(""),
    release_leave: str = Form(""),
    early_leave: str = Form(""),
    allow_negative: str = Form(""),
    return_url: str = Form(""),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    _require_attendance_manage(storage, user)
    from ..rbac import check_employee_dept_scope
    check_employee_dept_scope(storage, user, employee_id)
    target = return_day or work_date
    safe_return = return_target(return_to or return_url, "")  # return_url: older pages
    try:
        parsed_fine = float(late_fine) if late_fine.strip() else None
    except ValueError:
        if safe_return:
            return redirect(safe_return, err="Invalid fine amount.")
        return redirect("/attendance", err="Invalid fine amount.", day=target)
    try:
        attendance_service.mark_manual(
            storage, employee_id=employee_id, work_date=work_date, status=status,
            check_in=check_in or None, check_out=check_out or None,
            leave_type=leave_type or None, note=note or None,
            late_fine=parsed_fine, waive_fine=bool(waive_fine),
            actor=user.username, release_leave=bool(release_leave),
            early_leave=bool(early_leave), allow_negative=bool(allow_negative),
        )
    except employees_service.ValidationError as exc:
        if safe_return:
            return redirect(safe_return, err=str(exc))
        return redirect("/attendance", err=str(exc), day=target)
    employee = employees_service.get_employee(storage, employee_id)
    notify.push_employee(storage, settings, employee_id, "HR updated your attendance",
                         f"{orgtime.human_date(work_date)} is now marked {orgtime.STATUS_LABELS.get(status, status)}.",
                         "/me/attendance", category="attendance_manual")
    msg = f"{employee['name'] if employee else 'Employee'} marked {orgtime.STATUS_LABELS.get(status, status)} on {orgtime.human_date(work_date)}."
    if safe_return:
        return redirect(safe_return, ok=msg)
    return redirect("/attendance", day=target, ok=msg)


@router.post("/waive-fine")
def waive_fine_route(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    employee_id: int = Form(...),
    work_date: str = Form(...),
    reason: str = Form(""),
    return_url: str = Form(""),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    _require_attendance_manage(storage, user)
    from ..rbac import check_employee_dept_scope
    check_employee_dept_scope(storage, user, employee_id)
    safe_return = return_target(return_to or return_url, "")  # return_url: older pages
    try:
        attendance_service.waive_fine(storage, employee_id=employee_id, work_date=work_date, reason=reason, actor=user.username)
    except Exception as exc:
        if safe_return:
            return redirect(safe_return, err=str(exc))
        return redirect("/attendance", day=work_date, err=str(exc))
    msg = f"Late fine waived for {work_date}."
    if safe_return:
        return redirect(safe_return, ok=msg)
    return redirect("/attendance", day=work_date, ok=msg)


@router.get("/clear")
def clear_get(
    request: Request,
    user: SessionUser = Depends(require_hr),
    return_day: DayOrBlank = "",
    work_date: str = "",
):
    return redirect("/attendance", day=return_day or work_date or None)


@router.post("/clear")
def clear(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    employee_id: int = Form(...),
    work_date: str = Form(...),
    return_day: DayOrBlank = Form(""),
):
    verify_form_csrf(user, csrf)
    _require_attendance_manage(storage, user)
    from ..rbac import check_employee_dept_scope
    check_employee_dept_scope(storage, user, employee_id)
    try:
        attendance_service.clear_day(storage, employee_id=employee_id, work_date=work_date, actor=user.username)
    except Exception as exc:
        return redirect("/attendance", day=return_day or work_date, err=str(exc))
    return redirect("/attendance", day=return_day or work_date, ok="Entry removed.")


@router.get("/register")
def register(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: str | None = None,
    department: str | None = None,
    q: str | None = None,
    page: int = 1,
    per_page: int = 50,
):
    current = orgtime.period_of(orgtime.today(settings))
    error = None
    parsed = orgtime.parse_period(period) if period else current
    if parsed is None:
        error = f"'{period}' is not a valid month — showing {orgtime.month_label(current)} instead."
        parsed = current
    data = attendance_service.monthly_register(storage, settings, parsed, department=department or None)
    all_rows = data["rows"]
    if user.is_limited:
        from ..rbac import get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            allowed = {d.strip().lower() for d in scope if d and d.strip()}
            all_rows = [r for r in all_rows if str((r.get("employee") or {}).get("department") or "").strip().lower() in allowed]
    q_norm = (q or "").strip().lower()
    if q_norm:
        terms = q_norm.split()
        all_rows = [
            row for row in all_rows
            if all(
                t in f"{row['employee'].get('name') or ''} {row['employee'].get('code') or ''} {row['employee'].get('designation') or ''}".lower()
                for t in terms
            )
        ]
    per_page_clamped = min(max(10, int(per_page or 50)), 500)
    pager = paginate(len(all_rows), page, per_page_clamped)
    data["rows"] = all_rows[pager["offset"]:pager["offset"] + per_page_clamped]
    return render(
        request, "register.html", active="register", user=user, register=data,
        period=parsed, department=department or "", q=q or "", pager=pager, error=error,
        csv_query=urlencode({k: v for k, v in (("period", parsed), ("department", department or "")) if v}),
    )


@router.get("/lop")
def lop_ledger(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: str | None = None,
):
    parsed = orgtime.parse_period(period) if period else None
    ledger = attendance_service.lop_ledger(storage, settings, parsed or orgtime.period_of(orgtime.today(settings)),
                                           departments=scope_departments(storage, user))
    if not (user_has_permission(storage, user, "salary.view_edit") or user_has_permission(storage, user, "payroll.manage")):
        for row in ledger["rows"]:  # the salary lost would reveal the salary
            row["salary_cut"] = None
    return render(request, "lop_ledger.html", active="lop", user=user, ledger=ledger)


@router.get("/register.csv")
def register_csv(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
    department: str | None = None,
):
    period = orgtime.parse_period(period) or orgtime.period_of(orgtime.today(settings))
    data = attendance_service.monthly_register(storage, settings, period, department=department or None)
    if user.is_limited:
        from ..rbac import get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            allowed = {d.strip().lower() for d in scope if d and d.strip()}
            data["rows"] = [r for r in data["rows"] if str((r.get("employee") or {}).get("department") or "").strip().lower() in allowed]
    return PlainTextResponse(
        attendance_service.register_csv(data),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="attendance-{period}.csv"'},
    )


@router.get("/summary.csv")
def summary_csv(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
    department: str | None = None,
):
    period = orgtime.parse_period(period) or orgtime.period_of(orgtime.today(settings))
    data = attendance_service.monthly_register(storage, settings, period, department=department or None)
    if user.is_limited:
        from ..rbac import get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            allowed = {d.strip().lower() for d in scope if d and d.strip()}
            data["rows"] = [r for r in data["rows"] if str((r.get("employee") or {}).get("department") or "").strip().lower() in allowed]
    return PlainTextResponse(
        attendance_service.summary_csv(data),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="attendance-summary-{period}.csv"'},
    )


def _local(path: str) -> str:
    """Only redirect back to one of our own pages (shared rule in app.navigation)."""
    return return_target(path, "/attendance")


@router.post("/holidays")
def add_holiday(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    day: Day = Form(...),
    name: str = Form(...),
    return_to: str = Form("/attendance"),
):
    verify_form_csrf(user, csrf)
    _require_attendance_manage(storage, user)
    deny_if_dept_scoped(storage, user, "The holiday list")
    from ..db import utcnow_iso

    return_to = _local(return_to)
    try:
        holiday = orgtime.parse_date(day)
        locks.assert_period_open(storage, holiday)
    except ValueError as exc:
        return redirect(return_to, err=str(exc) if isinstance(exc, employees_service.ValidationError)
                        else "Pick a valid date.")
    if storage.query_one("SELECT id FROM holidays WHERE day = ?", (holiday.isoformat(),)):
        return redirect(return_to, err=f"{orgtime.human_date(holiday)} is already a holiday. Pick another date or edit the existing one.")
    storage.execute(
        "INSERT INTO holidays (day, name, created_at) VALUES (?,?,?)",
        (holiday.isoformat(), name.strip(), utcnow_iso()),
    )
    storage.audit(actor=user.username, action="add_holiday", entity="holiday", detail=f"{day} {name}")
    return redirect(return_to, ok=f"Holiday added: {name} on {orgtime.human_date(holiday)}.")


@router.post("/holidays/delete")
def delete_holiday(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    holiday_id: int = Form(...),
    return_to: str = Form("/attendance"),
):
    verify_form_csrf(user, csrf)
    _require_attendance_manage(storage, user)
    deny_if_dept_scoped(storage, user, "The holiday list")
    return_to = _local(return_to)
    row = storage.query_one("SELECT day FROM holidays WHERE id = ?", (holiday_id,))
    if row:
        try:
            locks.assert_period_open(storage, row["day"])
        except employees_service.ValidationError as exc:
            return redirect(return_to, err=str(exc))
    storage.execute("DELETE FROM holidays WHERE id = ?", (holiday_id,))
    storage.audit(actor=user.username, action="delete_holiday", entity="holiday", entity_id=holiday_id)
    return redirect(return_to, ok="Holiday removed.")

