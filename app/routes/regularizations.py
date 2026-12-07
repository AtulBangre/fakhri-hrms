"""HR review of attendance regularization (missed-punch) requests."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request

from .. import notify
from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..services import orgtime, regularization

router = APIRouter(prefix="/attendance/regularizations", tags=["attendance"])

TABS = ("pending", "approved", "rejected", "all")


def _notify_employee(storage, settings, row: dict) -> None:
    notify.push_employee(storage, settings, row["employee_id"], f"Attendance correction {row['status']}",
                         f"Your request for {row['work_date']} was {row['status']}."
                         + (f" Note: {row['decision_note']}" if row.get("decision_note") else ""),
                         "/me/attendance", category="regularization")
    emp = storage.query_one("SELECT phone FROM employees WHERE id = ?", (row["employee_id"],))
    if getattr(settings, "notify_whatsapp_attendance", True) and emp and emp.get("phone"):
        notify.queue_whatsapp(
            storage, emp["phone"], "regularization_decided", settings=settings,
            date=row["work_date"], status=row["status"], note=row.get("decision_note") or "",
        )


@router.get("")
def queue(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    status: str = "pending",
):
    status = status if status in TABS else "pending"
    counts = {
        row["status"]: int(row["n"])
        for row in storage.query("SELECT status, COUNT(*) AS n FROM attendance_regularizations GROUP BY status")
    }
    rows = regularization.list_requests(storage, status=status, limit=300)
    if user.role == "staff":
        from ..rbac import filter_by_dept_scope, get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            rows = filter_by_dept_scope(rows, scope)
    return render(
        request, "regularizations.html", active="regularizations", user=user,
        rows=rows,
        status=status, counts=counts, tabs=TABS,
    )


@router.post("/bulk")
def bulk(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    action: str = Form(...),
    ids: list[int] = Form([]),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/attendance/regularizations")
    verify_form_csrf(user, csrf)
    if action not in ("approve", "reject"):
        return redirect(back, err="Unknown action.")
    if not ids:
        return redirect(back, err="Select at least one request.")
    done, failed = 0, []
    decide = regularization.approve if action == "approve" else regularization.reject
    from ..rbac import check_employee_dept_scope
    for request_id in ids:
        req_row = storage.query_one("SELECT employee_id FROM attendance_regularizations WHERE id = ?", (request_id,))
        if req_row is not None:
            check_employee_dept_scope(storage, user, int(req_row["employee_id"]))
        try:
            _notify_employee(storage, settings, decide(storage, request_id, actor=user.username))
            done += 1
        except regularization.ValidationError as exc:
            failed.append(f"#{request_id}: {exc}")
    verb = "approved" if action == "approve" else "rejected"
    if failed:
        return redirect(back, err=f"{done} {verb}; skipped " + "; ".join(failed[:3]))
    return redirect(back, ok=f"{done} request(s) {verb}.")


@router.post("/{request_id}/{decision}")
def decide(
    request: Request,
    request_id: int,
    decision: str,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    note: str = Form(""),
    release_leave: str = Form(""),
    early_leave: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/attendance/regularizations")
    verify_form_csrf(user, csrf)
    if decision not in ("approve", "reject"):
        return redirect(back, err="Unknown action.")
    req_row = storage.query_one("SELECT employee_id FROM attendance_regularizations WHERE id = ?", (request_id,))
    if req_row is not None:
        from ..rbac import check_employee_dept_scope
        check_employee_dept_scope(storage, user, int(req_row["employee_id"]))
    try:
        if decision == "approve":
            row = regularization.approve(storage, request_id, actor=user.username, note=note.strip() or None,
                                         release_leave=bool(release_leave), early_leave=bool(early_leave))
        else:
            row = regularization.reject(storage, request_id, actor=user.username, note=note.strip() or None)
    except regularization.ValidationError as exc:
        return redirect(back, err=str(exc))
    _notify_employee(storage, settings, row)
    return redirect(back,
                    ok=f"{row['name']} · {orgtime.human_date(row['work_date'])} {row['status']}.")
