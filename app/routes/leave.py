"""Leave management: applying paid / unpaid / half-day leave and balances."""

from __future__ import annotations

from ..config import DEFAULT_PL_ACCRUAL_PER_MONTH

import json

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

from ..auth import SessionUser, require_hr, verify_form_csrf
from ..config import Settings
from .. import notify
from ..deps import get_settings_dep, get_storage, leave_status, redirect, render, return_target
from ..forms import MonthOrBlank, MonthOrNone
from ..services import employees as employees_service
from ..services import leave as leave_service
from ..services import orgtime
from ..rbac import (
    check_employee_dept_scope,
    deny_if_dept_scoped,
    in_dept_scope,
    user_dept_scope,
    user_has_permission,
)

router = APIRouter(prefix="/leave", tags=["leave"])


def _deny_if_dept_scoped(storage, user: SessionUser) -> None:
    deny_if_dept_scoped(storage, user, "Company leave balances")


def _check_leave_scope(storage, user: SessionUser, leave_id: int) -> None:
    """403 when this request belongs to someone outside the user's departments."""
    row = storage.query_one("SELECT employee_id FROM leave_requests WHERE id = ?", (leave_id,))
    if row is not None:
        check_employee_dept_scope(storage, user, int(row["employee_id"]))


@router.get("/balances/export.xlsx")
def export_balances_xlsx(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _deny_if_dept_scoped(storage, user)
    xlsx_bytes = leave_service.export_balances_xlsx(storage, settings)
    today_str = orgtime.today(settings).isoformat()
    filename = f"leave_balances_{today_str}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/balances/export.csv")
def export_balances(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _deny_if_dept_scoped(storage, user)
    csv_text = leave_service.export_balances_csv(storage, settings)
    today_str = orgtime.today(settings).isoformat()
    return PlainTextResponse(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="leave-balances-{today_str}.csv"'},
    )


@router.get("/balances/template.csv")
def balances_template(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    _deny_if_dept_scoped(storage, user)
    csv_text = leave_service.get_balances_template_csv(storage)
    return PlainTextResponse(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="leave-quotas-template.csv"'},
    )


@router.post("/balances/import")
def import_balances(
    request: Request,
    file: UploadFile = File(...),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    verify_form_csrf(user, csrf)
    _deny_if_dept_scoped(storage, user)
    from ..uploads import read_capped
    raw = read_capped(file.file)
    filename = file.filename or "import.xlsx"
    accept = request.headers.get("accept", "")
    wants_json = "application/json" in accept or request.headers.get("x-requested-with") == "XMLHttpRequest"
    try:
        rows = leave_service.parse_spreadsheet_rows(raw, filename)
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        return redirect("/leave", err=str(exc))
    res = leave_service.import_balances_data(storage, rows, actor=user.username)

    # If called via AJAX fetch, return pure JSON response
    if wants_json:
        return JSONResponse({"ok": True, "summary": res})

    return list_page(request, user=user, storage=storage, settings=settings, import_summary=res)


@router.get("/employee/{employee_id}/history")
def employee_leave_history(
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """Return JSON history and balance breakdown of an employee for the HR Leave modal."""
    from fastapi.responses import JSONResponse
    emp = employees_service.get_employee(storage, employee_id)
    if not emp:
        return JSONResponse({"error": "Employee not found"}, status_code=404)
    check_employee_dept_scope(storage, user, employee_id)
    bal = leave_service.balance(storage, settings, employee_id)
    history = leave_service.list_leave(storage, employee_id=employee_id, status="all", limit=200)
    return JSONResponse({
        "employee": {
            "id": emp["id"],
            "name": emp["name"],
            "code": emp["code"],
            "department": emp.get("department") or "—",
            "designation": emp.get("designation") or "—",
        },
        "balance": {
            "pl_available": bal.get("pl_available", 0),
            "used_pl": bal.get("used_pl", 0),
            "annual_pl": bal.get("annual_pl", bal.get("accrued", 0)),
            "sl_available": bal.get("sl_available", 0),
            "used_sl": bal.get("used_sl", 0),
            "annual_sl": bal.get("annual_sl", 0),
            "cl_available": bal.get("cl_available", 0),
            "used_cl": bal.get("used_cl", 0),
            "annual_cl": bal.get("annual_cl", 0),
            "used_unpaid": bal.get("used_unpaid", 0),
            "total_available": bal.get("total_available", 0),
        },
        "leaves": [
            {
                "id": l["id"],
                "from_date": l["from_date"],
                "to_date": l["to_date"],
                "from_label": l["from_label"],
                "to_label": l["to_label"],
                "days": l["days"],
                "type_label": l["type_label"],
                "is_paid": l["is_paid"],
                "status": l["status"],
                "status_label": leave_status(l["status"]),
                "reason": l.get("reason") or "—",
                "decision_note": l.get("decision_note") or "",
                "applied_label": l.get("applied_label") or "—",
                "attachment_files": l.get("attachment_files") or [],
            }
            for l in history
        ],
    })


LEAVE_TABS = ("pending", "records", "balances", "holidays")

#: leave type → (balance key after all pending requests, entitlement key, short name)
_AFTER_KEYS = {
    "paid": ("pl_net", "accrued", "PL"),
    "sick": ("sl_net", "annual_sl", "SL"),
    "casual": ("cl_net", "annual_cl", "CL"),
    "comp_off": ("comp_off_net", "comp_off_quota", "comp-off"),
}


def _with_balance_after(storage, settings, pending: list[dict]) -> list[dict]:
    """Each pending request gets ``after``: what that leave type will have left once it is
    approved (ui-ux.md 9.4: "5 of 8 PL left after this"). Unpaid leave uses no balance."""
    cache: dict[int, dict] = {}
    out = []
    for item in pending:
        item = dict(item)
        keys = _AFTER_KEYS.get(item.get("leave_type") or "")
        if keys:
            emp_id = int(item["employee_id"])
            if emp_id not in cache:
                try:
                    cache[emp_id] = leave_service.balance(storage, settings, emp_id)
                except Exception:  # an employee row that cannot be balanced should not break the list
                    cache[emp_id] = {}
            bal = cache[emp_id]
            if keys[0] in bal:
                item["after"] = {"left": round(float(bal[keys[0]]), 2), "of": round(float(bal.get(keys[1]) or 0), 2),
                                 "code": keys[2]}
        out.append(item)
    return out


def _leave_tab(tab: str, pending: list, leave_type: str, status: str, employee_id: int | None) -> str:
    """The tab to open: the one asked for, else Records when filtering, else Pending when
    anything waits, else Balances. Rendered on the server so redirects keep it."""
    if tab in LEAVE_TABS:
        return tab
    if (leave_type and leave_type != "all") or (status and status != "all") or employee_id:
        return "records"
    return "pending" if pending else "balances"


@router.get("")
def list_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
    employee_id: int | None = None,
    leave_type: str = "all",
    status: str = "all",
    tab: str = "",
    import_summary: dict | None = None,
):
    period = period or orgtime.period_of(orgtime.today(settings))
    scope = user_dept_scope(storage, user) or None
    pending = _with_balance_after(storage, settings, leave_service.pending_requests(storage, departments=scope))
    rows = leave_service.list_leave(
        storage, period=period, employee_id=employee_id, leave_type=leave_type, status=status, departments=scope
    )
    people = employees_service.list_employees(storage, limit=500, department=scope)
    balances = leave_service.balances_for_employees(storage, settings, people)
    balances.sort(key=lambda item: item["balance"])

    pl_policy_mode = storage.get_setting("pl_policy_mode", "accrual")
    cycle_type = storage.get_setting("leave_carry_forward_cycle", "calendar_year")
    today = orgtime.today(settings)
    cycle_start, cycle_end = orgtime.leave_cycle_bounds(today, cycle_type)
    if cycle_type == "calendar_year":
        cycle_label = f"Calendar Year {cycle_start.year} ({cycle_start.strftime('%d %b %Y')} – {cycle_end.strftime('%d %b %Y')})"
    else:
        cycle_label = f"Financial Year {cycle_start.year}-{str(cycle_end.year)[-2:]} ({cycle_start.strftime('%d %b %Y')} – {cycle_end.strftime('%d %b %Y')})"

    return render(
        request,
        "leave.html",
        active="leave",
        user=user,
        leaves=rows,
        employees=people,
        balances=balances,
        period=period,
        period_label=orgtime.month_label(period),
        leave_types=orgtime.ALL_LEAVE_TYPES,
        leave_labels=orgtime.LEAVE_LABELS,
        filters={"employee_id": employee_id or "", "leave_type": leave_type, "status": status},
        holidays=storage.query("SELECT * FROM holidays ORDER BY day"),
        by_type=[row for row in leave_service.summary_for_period(storage, period)
                 if in_dept_scope(storage, user, row.get("department"))],
        pending=pending,
        pending_count=leave_service.count_pending(storage, scope),
        active_tab=_leave_tab(tab, pending, leave_type, status, employee_id),
        pl_policy_mode=pl_policy_mode,
        cycle_label=cycle_label,
        accrual_per_month=storage.get_float("pl_accrual_per_month", DEFAULT_PL_ACCRUAL_PER_MONTH),
        import_summary=import_summary,
    )


@router.post("/comp-off")
def grant_comp_off(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    employee_id: int = Form(...),
    days: str = Form("1"),
    reason: str = Form(""),
):
    """Credit comp-off for working a week-off or holiday."""
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=balances")
    check_employee_dept_scope(storage, user, employee_id)
    try:
        total = leave_service.grant_comp_off(storage, employee_id=employee_id, days=days, reason=reason, actor=user.username)
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    name = (storage.query_one("SELECT name FROM employees WHERE id = ?", (employee_id,)) or {}).get("name", "Employee")
    return redirect(back, ok=f"Comp-off updated for {name}: {total:g} day(s) credited in total.")


@router.post("/apply")
def apply(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    employee_id: int = Form(...),
    leave_type: str = Form(""),
    from_date: str = Form(...),
    to_date: str = Form(""),
    half_day: str = Form(""),
    reason: str = Form(""),
    period: MonthOrBlank = Form(""),
    allow_negative: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=records")
    check_employee_dept_scope(storage, user, employee_id)
    try:
        result = leave_service.apply_leave(
            storage,
            settings,
            employee_id=employee_id,
            leave_type=leave_type,
            from_date=from_date,
            to_date=to_date or from_date,
            half_day=bool(half_day),
            reason=reason or None,
            actor=user.username,
            allow_negative=bool(allow_negative),
        )
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc), period=period or None)

    leave = result["leave"]
    if settings.notify_leave_email:
        _notify_decision(storage, settings, leave, "approved")
    message = (
        f"{leave['employee_name']}: {leave['days']:g} day(s) "
        f"{orgtime.LEAVE_LABELS.get(leave_type, leave_type).lower()} applied."
    )
    if result["skipped"]:
        skipped = ", ".join(f"{item['date']} ({item['why']})" for item in result["skipped"])
        message += f" Skipped: {skipped}."
    return redirect(back, ok=message, period=period or None)


@router.post("/{leave_id}/cancel")
def cancel(
    request: Request,
    leave_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    period: MonthOrBlank = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=records")
    _check_leave_scope(storage, user, leave_id)
    try:
        leave = leave_service.cancel_leave(storage, leave_id, actor=user.username)
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    return redirect(
        back, ok=f"Leave cancelled ({leave['from_date']} → {leave['to_date']}).", period=period or None
    )


@router.post("/{leave_id}/convert")
def convert_type(
    request: Request,
    leave_id: int,
    leave_type: str = Form(...),
    note: str = Form(""),
    allow_negative: str = Form(""),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    period: MonthOrBlank = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=records")
    _check_leave_scope(storage, user, leave_id)
    try:
        leave = leave_service.convert_leave_type(
            storage,
            settings,
            leave_id,
            leave_type,
            actor=user.username,
            note=note,
            allow_negative=(allow_negative == "1"),
        )
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc), period=period or None)
    label = orgtime.LEAVE_LABELS.get(leave["leave_type"], leave["leave_type"])
    return redirect(
        back,
        ok=f"Leave #{leave_id} ({leave['from_date']} → {leave['to_date']}) changed to {label}. Recalculate payroll if already generated.",
        period=period or None,
    )


@router.post("/{leave_id}/approve")
def approve(
    request: Request,
    leave_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    period: MonthOrBlank = Form(""),
    allow_negative: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=pending")
    _check_leave_scope(storage, user, leave_id)
    try:
        result = leave_service.approve_leave(storage, leave_id=leave_id, actor=user.username,
                                             allow_negative=bool(allow_negative))
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc), period=period or None)

    leave = result["leave"]
    _notify_decision(storage, settings, leave, "approved")
    message = f"Approved {leave['days']:g} day(s) for {orgtime.human_date(leave['from_date'])}."
    if result["skipped"]:
        skipped = ", ".join(f"{item['date']} ({item['why']})" for item in result["skipped"])
        message += f" Skipped: {skipped}."
    return redirect(back, ok=message, period=period or None)


@router.post("/{leave_id}/reject")
def reject(
    request: Request,
    leave_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    reason: str = Form(""),
    period: MonthOrBlank = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=pending")
    _check_leave_scope(storage, user, leave_id)
    try:
        leave = leave_service.reject_leave(
            storage, leave_id=leave_id, actor=user.username, reason=reason or None
        )
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc), period=period or None)
    _notify_decision(storage, settings, leave, "rejected", note=reason or None)
    return redirect(back, ok="Request rejected — the employee can see it was declined.", period=period or None)


@router.post("/bulk")
def bulk_decide(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    action: str = Form(""),
    leave_ids: list[int] = Form([]),
    reason: str = Form(""),
    period: MonthOrBlank = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/leave?tab=pending")
    if action not in ("approve", "reject"):
        return redirect(back, err="Invalid bulk action.", period=period or None)
    if not leave_ids:
        return redirect(back, err="Select at least one pending leave request.", period=period or None)
    done = 0
    skipped = 0
    for lid in leave_ids:  # all or nothing: refuse before deciding any of them
        _check_leave_scope(storage, user, lid)
    for lid in leave_ids:
        try:
            if action == "approve":
                result = leave_service.approve_leave(storage, leave_id=lid, actor=user.username)
                _notify_decision(storage, settings, result["leave"], "approved")
            else:
                leave = leave_service.reject_leave(storage, leave_id=lid, actor=user.username, reason=reason or None)
                _notify_decision(storage, settings, leave, "rejected", note=reason or None)
            done += 1
        except employees_service.ValidationError:
            skipped += 1
    verb = "Approved" if action == "approve" else "Rejected"
    msg = f"{verb} {done} leave request(s)." + (f" ({skipped} skipped.)" if skipped else "")
    return redirect(back, ok=msg if done else None, err=msg if not done else None, period=period or None)


def _notify_decision(storage, settings, leave: dict, decision: str, *, note: str | None = None) -> None:
    """Tell the employee (by push, email, and WhatsApp) that HR decided their leave."""
    notify.push_employee(storage, settings, leave["employee_id"], f"Your leave was {decision}",
                         f"{leave['from_date']} to {leave['to_date']}, {leave['days']} day(s)."
                         + (f" Note: {note}" if note else ""),
                         "/me/leave", category="leave_update")
    employee = employees_service.get_employee(storage, leave["employee_id"])
    if not employee:
        return

    if settings.notify_leave_email and employee.get("email"):
        manager = (
            storage.query_one("SELECT id, name, email FROM employees WHERE id = ?", (employee.get("manager_id"),))
            if employee.get("manager_id") else None
        )
        cc = [manager["email"]] if manager and manager.get("email") else None
        notify.queue_email(
            storage, employee["email"], "leave_decided", settings=settings,
            category=f"leave_{decision}", name=employee["name"],
            from_date=orgtime.human_date(leave["from_date"]), to_date=orgtime.human_date(leave["to_date"]),
            days=leave["days"], decision=decision, note=note or "",
            leave_type=orgtime.LEAVE_LABELS.get(leave.get("leave_type", ""), leave.get("leave_type", "leave")),
            decided_by="HR",
            cc=cc,
        )

    if getattr(settings, "notify_whatsapp_leave", True) and employee.get("phone"):
        notify.queue_whatsapp(
            storage, employee["phone"], "leave_decided", settings=settings,
            from_date=orgtime.human_date(leave["from_date"]), to_date=orgtime.human_date(leave["to_date"]),
            decision=decision,
        )


@router.get("/attachment/{stored_name}")
def download_leave_attachment(
    request: Request,
    stored_name: str,
    settings: Settings = Depends(get_settings_dep),
    storage=Depends(get_storage),
):
    """A supporting document (often medical): HR, the applicant and their reporting manager only."""
    from fastapi.responses import FileResponse, Response
    from ..auth import current_user
    from ..uploads import UploadError, path_for

    session = current_user(request)
    not_found = Response("Attachment file not found", status_code=404)
    if not stored_name or "%" in stored_name or '"' in stored_name:
        return not_found
    # LIKE on the JSON text, then an exact check on the parsed list
    row = storage.query_one(
        "SELECT l.employee_id, l.attachments, e.manager_id FROM leave_requests l "
        "JOIN employees e ON e.id = l.employee_id WHERE l.attachments LIKE ?",
        (f'%"{stored_name}"%',),
    )
    if row is None:
        return not_found
    try:
        files = json.loads(row["attachments"] or "[]")
    except ValueError:
        files = []
    match = next((f for f in files if isinstance(f, dict) and f.get("stored_name") == stored_name), None)
    if match is None:
        return not_found
    if session.is_hr:
        if not user_has_permission(storage, session, "leave.manage"):
            return not_found
        check_employee_dept_scope(storage, session, int(row["employee_id"]))
    me = int(session.employee_id or 0)
    allowed = session.is_hr or (session.is_employee and me in (row["employee_id"], row["manager_id"] or -1))
    if not allowed:
        return not_found  # someone else's document looks like no document
    try:
        path = path_for(settings, "leave", stored_name)
    except (UploadError, ValueError):
        return not_found
    return FileResponse(path, media_type=match.get("mime") or "application/octet-stream",
                        filename=match.get("filename") or stored_name,
                        headers={"Cache-Control": "private, no-store"})
