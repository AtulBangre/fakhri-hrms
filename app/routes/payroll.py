"""Payroll pages: monthly runs, payslips, adjustments and exports."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, Form, Request
from fastapi import Response
from fastapi.responses import PlainTextResponse

from ..auth import SessionUser, require_hr, verify_form_csrf
from .. import notify
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..forms import Month, MonthOrBlank, MonthOrNone
from ..pdf import filename_for, payslip_document, render_payslip
from ..services import employees as employees_service
from ..services import attendance as attendance_service
from ..services import orgtime, payroll
from .. import numfmt
from ..rbac import check_employee_dept_scope, deny_if_dept_scoped, filter_by_dept_scope, user_dept_scope

router = APIRouter(prefix="/payroll", tags=["payroll"])


def _as_float(value: str | None) -> float:
    """A typed amount; anything unreadable, NaN or infinite counts as 0."""
    try:
        number = float((value or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0
    return number if math.isfinite(number) else 0.0


@router.get("/retention")
def retention_dashboard(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    _deny_if_dept_scoped_payroll(storage, user)
    analytics = payroll.retention_fund_analytics(storage)
    return render(
        request,
        "retention_funds.html",
        active="retention",
        user=user,
        analytics=analytics,
    )


@router.get("")
def index(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    period = period or orgtime.period_of(orgtime.today(settings))
    runs = payroll.list_runs(storage)
    run = payroll.get_run(storage, period)
    slips = payroll.slips_for_run(storage, run["id"]) if run else []
    scope = user_dept_scope(storage, user) or None
    if scope:
        slips = filter_by_dept_scope(slips, scope)
        # company totals of past months are not theirs to see
        runs = [{**item, "total_net": None, "total_gross": None, "total_deductions": None, "slip_count": None}
                for item in runs]
    unmarked = (
        attendance_service.unmarked_working_days(storage, settings, period)
        if not run or run["status"] == "draft" else []
    )
    if scope and unmarked:
        mine = {person["id"] for person in employees_service.list_employees(storage, department=scope, limit=5000)}
        unmarked = [row for row in unmarked if row["id"] in mine]
    return render(
        request,
        "payroll.html",
        active="payroll",
        user=user,
        runs=runs,
        period=period,
        period_label=orgtime.month_label(period),
        run=run,
        slips=slips,
        totals=payroll.slip_totals(slips) if slips else {},
        basis_days=payroll.basis_days_for(storage, period),
        unmarked=unmarked,
        state=payroll.period_state(storage, settings, period),
        unmarked_days=sum(len(row["days"]) for row in unmarked),
        employees_count=employees_service.count_employees(storage, department=scope),
        company_wide=not scope,
        previous_period=orgtime.period_of(
            (orgtime.month_bounds(period)[0].fromordinal(orgtime.month_bounds(period)[0].toordinal() - 1))
        ),
        next_period=orgtime.period_of(
            (orgtime.month_bounds(period)[1].fromordinal(orgtime.month_bounds(period)[1].toordinal() + 1))
        ),
    )


@router.post("/generate")
def generate(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    period: Month = Form(...),
    include_inactive: str = Form(""),
    reset_adjustments: str = Form(""),
):
    verify_form_csrf(user, csrf)
    _deny_if_dept_scoped_payroll(storage, user)
    try:
        run = payroll.generate_run(
            storage, settings, period, actor=user.username, include_inactive=bool(include_inactive),
            reset_adjustments=bool(reset_adjustments),
        )
    except employees_service.ValidationError as exc:
        return redirect("/payroll", err=str(exc), period=period)
    message = f"{orgtime.month_label(period)} payroll calculated — {run['status']}."
    if run.get("kept_adjustments"):
        message += f" {run['kept_adjustments']} payslip(s) kept their bonus/deduction adjustments."
    return redirect("/payroll", period=period, ok=message + " Review the payslips below.")


def _is_released(storage, slip: dict) -> bool:
    """Only final figures ever leave the office: a draft can still change, a held slip is private."""
    if slip.get("status") in ("finalized", "paid"):
        return True
    run = payroll.get_run(storage, slip["period"])
    return bool(run and run["status"] in ("finalized", "paid") and slip.get("status") != "on_hold")


def _queue_payslip(storage, settings, slip: dict, employee: dict | None, *, email: bool = True,
                   whatsapp: bool = True, only_missing: bool = False) -> dict[str, int]:
    """Queue one released payslip on each channel the employee has.

    ``only_missing`` skips a channel that already carried this exact payslip, so sending
    again never messages anyone twice (checked per channel, NTF-02).
    """
    employee = employee or {}
    result = {"email": 0, "whatsapp": 0, "already": 0}
    name = (employee.get("name") or "").split(" ")[0] or "there"
    months = orgtime.month_label(slip["period"])
    meta = f'{{"template":"payslip","slip_id":{slip["id"]}}}'

    def sent_before(channel: str) -> bool:
        return only_missing and storage.query_one(
            "SELECT id FROM notifications WHERE channel = ? AND status != 'failed' AND category = 'payslip' "
            "AND (meta LIKE ? OR meta LIKE ?) LIMIT 1",
            (channel, f'%"slip_id":{slip["id"]}}}%', f'%"slip_id":{slip["id"]},%'),
        ) is not None

    def queued(channel: str, row_id) -> None:
        if row_id:
            # the payslip id lets the sender regenerate the PDF as an attachment
            storage.execute("UPDATE notifications SET meta=? WHERE id=?", (meta, row_id))
            result[channel] += 1

    if email and employee.get("email"):
        if sent_before("email"):
            result["already"] += 1
        else:
            queued("email", notify.queue_email(
                storage, employee["email"], "payslip", settings=settings, category="payslip",
                name=name, period=months,
                gross=f"₹{numfmt.group(float(slip.get('monthly_gross') or 0), 2)}",
                deductions=f"₹{numfmt.group(float(slip.get('total_deductions') or 0), 2)}",
                net=f"₹{numfmt.group(float(slip.get('net_pay') or 0), 2)}",
            ))
    if whatsapp and employee.get("phone"):
        if sent_before("whatsapp"):
            result["already"] += 1
        else:
            queued("whatsapp", notify.queue_whatsapp(
                storage, employee["phone"], "payslip", settings=settings, name=name, period=months))
    return result


def _notify_slips_ready(storage, settings, period: str, slips: list[dict]) -> None:
    """Send in-app notifications and optionally queue WhatsApp/Email for finalised slips."""
    months_label = orgtime.month_label(period)
    auto_whatsapp = storage.get_setting("payroll_auto_send_whatsapp", "no") == "yes"
    auto_email = storage.get_setting("payroll_auto_send_email", "no") == "yes"
    woke = False
    for slip in slips:
        if slip.get("status") not in ("finalized", "paid"):
            continue
        emp = employees_service.get_employee(storage, slip["employee_id"])
        if emp and not payroll.intern_payslip_allowed(storage, emp.get("employment_type")):
            continue
        notify.push_employee(storage, settings, slip["employee_id"], "Your payslip is ready",
                             f"Your payslip for {months_label} is available.", "/me/payslips",
                             category="payslip")
        if emp and float(slip.get("monthly_gross") or 0) > 0:
            sent = _queue_payslip(storage, settings, slip, emp, email=auto_email, whatsapp=auto_whatsapp)
            woke = woke or bool(sent["email"] or sent["whatsapp"])
    if woke:
        notify.wake()


@router.post("/status")
def set_status(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    period: Month = Form(...),
    status: str = Form(...),
):
    verify_form_csrf(user, csrf)
    _deny_if_dept_scoped_payroll(storage, user)
    before = payroll.get_run(storage, period)
    try:
        if status == "draft":
            payroll.reopen_run(storage, period, actor=user.username)
        else:
            payroll.set_run_status(storage, period, status, actor=user.username)
    except employees_service.ValidationError as exc:
        return redirect("/payroll", err=str(exc), period=period)
    if status == "finalized" and before and before["status"] == "draft":
        _notify_slips_ready(storage, settings, period, payroll.list_slips(storage, period))
    return redirect("/payroll", period=period, ok=f"{orgtime.month_label(period)} marked {status}.")


@router.post("/delete")
def delete_run(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    period: Month = Form(...),
):
    verify_form_csrf(user, csrf)
    _deny_if_dept_scoped_payroll(storage, user)
    try:
        payroll.delete_run(storage, period, actor=user.username)
    except employees_service.ValidationError as exc:
        return redirect("/payroll", err=str(exc), period=period)
    return redirect("/payroll", period=period, ok=f"{orgtime.month_label(period)} payroll deleted.")


@router.post("/slip/{slip_id}")
def update_slip(
    request: Request,
    slip_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    bonus: str = Form("0"),
    advance: str = Form("0"),
    other_deduction: str = Form("0"),
    tds: str = Form(""),
    note: str = Form(""),
    bonus_note: str = Form(""),
    advance_note: str = Form(""),
    other_deduction_note: str = Form(""),
    tds_note: str = Form(""),
    period: MonthOrBlank = Form(""),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, (f"/payroll?period={period}" if period else "/payroll") + f"#slip-{slip_id}")
    slip_row = payroll.get_slip(storage, slip_id)
    if slip_row is not None:
        check_employee_dept_scope(storage, user, int(slip_row["employee_id"]))
    try:
        payroll.update_slip(
            storage, slip_id, bonus=_as_float(bonus), advance=_as_float(advance),
            other_deduction=_as_float(other_deduction),
            tds=_as_float(tds) if tds.strip() else None,
            note=note or None,
            bonus_note=bonus_note.strip() or None,
            advance_note=advance_note.strip() or None,
            other_deduction_note=other_deduction_note.strip() or None,
            tds_note=tds_note.strip() or None,
            actor=user.username,
        )
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    return redirect(back, ok="Payslip adjusted.")


@router.get("/slip/{slip_id}.pdf")
def payslip_pdf(
    request: Request,
    slip_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    template_id: int | None = None,
):
    slip = payroll.get_slip(storage, slip_id)
    if slip is None:
        return redirect("/payroll", err="Payslip not found.")
    if not payroll.intern_payslip_allowed(storage, slip.get("employment_type")):
        return redirect("/payroll", err="Payslips are disabled for Intern / Trainee in Settings.")
    check_employee_dept_scope(storage, user, int(slip["employee_id"]))
    data = render_payslip(
        slip, settings=settings,
        org_name=storage.get_setting("org_name", settings.org_name),
        period_label=orgtime.month_label(slip["period"]),
        storage=storage,
        template_id=template_id,
    )
    return Response(
        content=data, media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename_for(slip)}"'},
    )


@router.get("/slip/{slip_id}")
def view_slip(
    request: Request,
    slip_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    template_id: int | None = None,
):
    slip = payroll.get_slip(storage, slip_id)
    if slip is None:
        return redirect("/payroll", err="Payslip not found.")
    if not payroll.intern_payslip_allowed(storage, slip.get("employment_type")):
        return redirect("/payroll", err="Payslips are disabled for Intern / Trainee in Settings.")
    check_employee_dept_scope(storage, user, int(slip["employee_id"]))
    run = payroll.get_run(storage, slip["period"])
    label = orgtime.month_label(slip["period"])
    org_name = storage.get_setting("org_name", settings.org_name)
    return render(
        request, "payslip.html", active="payroll", user=user, slip=slip,
        run=run, label=label, active_template_id=template_id,
        doc=payslip_document(slip, org_name=org_name, period_label=label, storage=storage,
                             run_status=run["status"] if run else None,
                             template_id=template_id, settings=settings),
    )


def _deny_if_dept_scoped_payroll(storage, user: SessionUser) -> None:
    deny_if_dept_scoped(storage, user, "Company payroll")


@router.get("/export.csv")
def export(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    _deny_if_dept_scoped_payroll(storage, user)
    period = period or orgtime.period_of(orgtime.today(settings))
    return PlainTextResponse(
        payroll.payroll_csv(storage, period),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="payroll-register-{period}.csv"'},
    )


@router.get("/export-payout.csv")
def export_payout(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    _deny_if_dept_scoped_payroll(storage, user)
    period = period or orgtime.period_of(orgtime.today(settings))
    csv_text = payroll.export_bank_payout_csv(storage, period)
    return PlainTextResponse(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="bank-payout-neft-{period}.csv"'},
    )


@router.post("/slip/{slip_id}/status")
def set_single_slip_status(
    request: Request,
    slip_id: int,
    status: str = Form(...),
    reason: str = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    slip = payroll.get_slip(storage, slip_id)
    if not slip:
        return redirect("/payroll", err="Payslip not found.")
    back = return_target(return_to, f"/payroll?period={slip['period']}#slip-{slip_id}")
    if user.is_limited:
        check_employee_dept_scope(storage, user, int(slip["employee_id"]))
    try:
        payroll.set_slip_status(storage, slip_id, status, actor=user.username, reason=reason)
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    if status == "finalized":
        updated_slip = payroll.get_slip(storage, slip_id)
        if updated_slip:
            _notify_slips_ready(storage, settings, updated_slip["period"], [updated_slip])
    return redirect(back, ok=f"Payslip for {slip['name']} marked {status}.")


@router.post("/slip/{slip_id}/email")
def email_single_slip(
    request: Request,
    slip_id: int,
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    slip = payroll.get_slip(storage, slip_id)
    if not slip:
        return redirect("/payroll", err="Payslip not found.")
    back = return_target(return_to, f"/payroll?period={slip['period']}#slip-{slip_id}")
    if user.is_limited:
        check_employee_dept_scope(storage, user, int(slip["employee_id"]))
    emp = employees_service.get_employee(storage, slip["employee_id"])
    if not payroll.intern_payslip_allowed(storage, (emp or {}).get("employment_type")):
        return redirect(back, err="Payslips are disabled for Intern / Trainee in Settings.")
    email = (emp or {}).get("email")
    phone = (emp or {}).get("phone")
    has_whatsapp = bool(getattr(settings, "notify_whatsapp_payslip", True) and phone)
    if not email and not has_whatsapp:
        return redirect(
            back,
            err=f"Cannot send payslip: {slip['name']} has neither an email address nor a phone number on file.",
        )
    if not _is_released(storage, slip):
        return redirect(back, err="Finalise this payslip before sending it. Draft figures can still change.")
    sent = _queue_payslip(storage, settings, slip, emp, whatsapp=has_whatsapp)
    channels = ([f"email ({email})"] if sent["email"] else []) + ([f"WhatsApp ({phone})"] if sent["whatsapp"] else [])
    if not channels:
        return redirect(back, err=f"The payslip for {slip['name']} could not be sent. Check the email address and phone number.")
    notify.wake()  # sent by the background worker within seconds; the page does not wait
    return redirect(back, ok=f"Payslip for {slip['name']} is on its way by {' and '.join(channels)}. "
                             "It usually arrives within a minute.")


@router.post("/slips/bulk-email")
def email_bulk_slips(
    request: Request,
    period: Month = Form(...),
    slip_ids: list[int] = Form(...),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    verify_form_csrf(user, csrf)
    months = orgtime.month_label(period)
    chosen = []
    for sid in slip_ids:  # check every slip before sending any
        slip = payroll.get_slip(storage, sid)
        if slip:
            check_employee_dept_scope(storage, user, int(slip["employee_id"]))
            chosen.append(slip)
    emails = whatsapps = no_contact = not_final = 0
    for slip in chosen:
        if not _is_released(storage, slip):
            not_final += 1
            continue
        emp = employees_service.get_employee(storage, slip["employee_id"]) or {}
        if not payroll.intern_payslip_allowed(storage, emp.get("employment_type")):
            continue
        has_wa = bool(getattr(settings, "notify_whatsapp_payslip", True) and emp.get("phone"))
        if not emp.get("email") and not has_wa:
            no_contact += 1
            continue
        sent = _queue_payslip(storage, settings, slip, emp, whatsapp=has_wa)
        emails += sent["email"]
        whatsapps += sent["whatsapp"]
    return redirect(f"/payroll?period={period}", **_send_summary(
        settings, months, emails, whatsapps, no_contact=no_contact, not_final=not_final))


def _send_summary(settings, months: str, emails: int, whatsapps: int, *, no_contact: int = 0,
                  not_final: int = 0, already: int = 0) -> dict[str, str]:
    """``{"ok": …}`` or ``{"err": …}`` describing a bulk payslip send, in plain words."""
    parts = []
    if emails or whatsapps:
        notify.wake()
        sent = " and ".join(([f"{emails} by email"] if emails else []) + ([f"{whatsapps} by WhatsApp"] if whatsapps else []))
        parts.append(f"Sending {months} payslips: {sent}. They usually arrive within a minute.")
        if emails and not settings.smtp_host:
            parts.append("Email is not set up on this server yet, so the emails were saved but not delivered.")
    else:
        parts.append(f"No {months} payslips were sent.")
    if already:
        parts.append(f"{already} already sent.")
    if not_final:
        parts.append(f"{not_final} skipped because they are not finalised or are on hold.")
    if no_contact:
        parts.append(f"{no_contact} skipped: no email address or phone number.")
    return {"ok" if emails or whatsapps or already else "err": " ".join(parts)}


@router.post("/slips/bulk-status")
def set_bulk_slips_status(
    request: Request,
    period: Month = Form(...),
    status: str = Form(...),
    slip_ids: list[int] = Form(...),
    reason: str = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    verify_form_csrf(user, csrf)
    if user.is_limited:
        for sid in slip_ids:
            s_row = payroll.get_slip(storage, sid)
            if s_row:
                check_employee_dept_scope(storage, user, int(s_row["employee_id"]))
    try:
        count = payroll.bulk_set_slip_status(storage, period, slip_ids, status, actor=user.username, reason=reason)
    except employees_service.ValidationError as exc:
        return redirect(f"/payroll?period={period}", err=str(exc))
    if status == "finalized":
        updated_slips = [s for s in payroll.list_slips(storage, period) if s["id"] in slip_ids]
        if updated_slips:
            _notify_slips_ready(storage, settings, period, updated_slips)
    return redirect(f"/payroll?period={period}", ok=f"{count} payslip(s) marked {status}.")


@router.get("/export.zip")
def export_zip(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    _deny_if_dept_scoped_payroll(storage, user)
    period = period or orgtime.period_of(orgtime.today(settings))
    zip_bytes = payroll.export_payslips_zip(storage, settings, period)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="payslips-{period}.zip"'},
    )


@router.get("/export-ecr.txt")
def export_ecr(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    _deny_if_dept_scoped_payroll(storage, user)
    period = period or orgtime.period_of(orgtime.today(settings))
    ecr_text = payroll.export_epfo_ecr(storage, period)
    return PlainTextResponse(
        ecr_text,
        media_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="epfo-ecr-{period}.txt"'},
    )


@router.get("/export-esic.csv")
def export_esic(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
):
    _deny_if_dept_scoped_payroll(storage, user)
    period = period or orgtime.period_of(orgtime.today(settings))
    csv_text = payroll.export_esic_return(storage, period)
    return PlainTextResponse(
        csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="esic-return-{period}.csv"'},
    )


@router.post("/email")
def email_payslips(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    period: Month = Form(...),
    only_missing: str = Form(""),
    send_now: str = Form(""),
):
    """Queue one payslip email per employee for a month, then optionally send."""
    verify_form_csrf(user, csrf)
    _deny_if_dept_scoped_payroll(storage, user)
    run = payroll.get_run(storage, period)
    if run is None:
        return redirect("/payroll", err=f"No payroll run for {period} yet.", period=period)
    if run["status"] == "draft":
        return redirect(
            "/payroll", period=period,
            err="Finalise the run before emailing payslips — draft figures can still change.",
        )

    months = orgtime.month_label(period)
    emails = whatsapps = already = no_contact = not_final = 0
    for slip in payroll.list_slips(storage, period):
        if slip.get("status") == "on_hold":
            not_final += 1
            continue
        employee = employees_service.get_employee(storage, slip["employee_id"]) or {}
        if not payroll.intern_payslip_allowed(storage, employee.get("employment_type")):
            continue
        has_wa = bool(getattr(settings, "notify_whatsapp_payslip", True) and employee.get("phone"))
        if not employee.get("email") and not has_wa:
            no_contact += 1
            continue
        sent = _queue_payslip(storage, settings, slip, employee, whatsapp=has_wa, only_missing=bool(only_missing))
        emails += sent["email"]
        whatsapps += sent["whatsapp"]
        already += sent["already"]
    return redirect("/payroll", period=period, **_send_summary(
        settings, months, emails, whatsapps, already=already, no_contact=no_contact, not_final=not_final))
