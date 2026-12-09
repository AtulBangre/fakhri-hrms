"""Payroll pages: monthly runs, payslips, adjustments and exports."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, Form, Request
from fastapi import Response
from fastapi.responses import PlainTextResponse

from ..auth import SessionUser, require_hr, verify_form_csrf
from .. import notify
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..pdf import filename_for, payslip_document, render_payslip
from ..services import employees as employees_service
from ..services import attendance as attendance_service
from ..services import orgtime, payroll
from .. import numfmt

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
    period: str | None = None,
):
    period = period or orgtime.period_of(orgtime.today(settings))
    runs = payroll.list_runs(storage)
    run = payroll.get_run(storage, period)
    slips = payroll.slips_for_run(storage, run["id"]) if run else []
    if slips and user.role == "staff":
        from ..rbac import filter_by_dept_scope, get_user_rbac

        scope = get_user_rbac(storage, user.id)["dept_scope"]
        if scope:
            slips = filter_by_dept_scope(slips, scope)
    unmarked = (
        attendance_service.unmarked_working_days(storage, settings, period)
        if not run or run["status"] == "draft" else []
    )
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
        employees_count=employees_service.count_employees(storage),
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
    period: str = Form(...),
    include_inactive: str = Form(""),
    reset_adjustments: str = Form(""),
):
    verify_form_csrf(user, csrf)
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
        gross = float(slip.get("monthly_gross") or 0)
        if emp and gross > 0:
            phone = emp.get("phone")
            email = emp.get("email")
            first_name = (emp.get("name") or "").split(" ")[0] or "there"
            if auto_whatsapp and phone:
                wa_id = notify.queue_whatsapp(
                    storage, phone, "payslip", settings=settings,
                    name=first_name,
                    period=months_label,
                )
                if wa_id:
                    storage.execute(
                        "UPDATE notifications SET meta=? WHERE id=?",
                        (f'{{"template":"payslip","slip_id":{slip["id"]}}}', wa_id),
                    )
                    woke = True
            if auto_email and email:
                gross_fmt = f"₹{numfmt.group(float(slip.get('monthly_gross') or 0), 2)}"
                ded_fmt = f"₹{numfmt.group(float(slip.get('total_deductions') or 0), 2)}"
                net_fmt = f"₹{numfmt.group(float(slip.get('net_pay') or 0), 2)}"
                row_id = notify.queue_email(
                    storage, email, "payslip", settings=settings, category="payslip",
                    name=first_name,
                    period=months_label,
                    gross=gross_fmt,
                    deductions=ded_fmt,
                    net=net_fmt,
                )
                if row_id:
                    storage.execute(
                        "UPDATE notifications SET meta=? WHERE id=?",
                        (f'{{"template":"payslip","slip_id":{slip["id"]}}}', row_id),
                    )
                    woke = True
    if woke:
        notify.wake()


@router.post("/status")
def set_status(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    period: str = Form(...),
    status: str = Form(...),
):
    verify_form_csrf(user, csrf)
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
    period: str = Form(...),
):
    verify_form_csrf(user, csrf)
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
    period: str = Form(""),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, (f"/payroll?period={period}" if period else "/payroll") + f"#slip-{slip_id}")
    slip_row = payroll.get_slip(storage, slip_id)
    if slip_row is not None:
        from ..rbac import check_employee_dept_scope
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
    from ..rbac import check_employee_dept_scope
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
    from ..rbac import check_employee_dept_scope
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
    if user.role == "staff":
        from fastapi import HTTPException
        from ..rbac import user_dept_scope
        if user_dept_scope(storage, user):
            raise HTTPException(status_code=403, detail="Department-scoped staff cannot export company-wide payroll registers.")


@router.get("/export.csv")
def export(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: str | None = None,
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
    period: str | None = None,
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
    if user.role == "staff":
        from ..rbac import check_employee_dept_scope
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
    if user.role == "staff":
        from ..rbac import check_employee_dept_scope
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
    months = orgtime.month_label(slip["period"])
    queued_channels = []
    if email:
        row_id = notify.queue_email(
            storage, email, "payslip", settings=settings, category="payslip",
            name=(emp.get("name") or "").split(" ")[0] or "there",
            period=months,
            gross=f"₹{numfmt.group(float(slip['monthly_gross']), 2)}",
            deductions=f"₹{numfmt.group(float(slip['total_deductions']), 2)}",
            net=f"₹{numfmt.group(float(slip['net_pay']), 2)}",
        )
        if row_id:
            storage.execute(
                "UPDATE notifications SET meta=? WHERE id=?",
                (f'{{"template":"payslip","slip_id":{slip["id"]}}}', row_id),
            )
            queued_channels.append(f"Email ({email})")
    if has_whatsapp:
        wa_id = notify.queue_whatsapp(
            storage, phone, "payslip", settings=settings,
            name=(emp.get("name") or "").split(" ")[0] or "there",
            period=months,
        )
        if wa_id:
            storage.execute(
                "UPDATE notifications SET meta=? WHERE id=?",
                (f'{{"template":"payslip","slip_id":{slip["id"]}}}', wa_id),
            )
            queued_channels.append(f"WhatsApp ({phone})")

    notify.wake()  # sent by the background worker within seconds; the page does not wait
    channels_label = " & ".join(queued_channels) if queued_channels else "notification queue"
    return redirect(back,
                    ok=f"Payslip for {slip['name']} queued via {channels_label} — it goes out within a minute.")


@router.post("/slips/bulk-email")
def email_bulk_slips(
    request: Request,
    period: str = Form(...),
    slip_ids: list[int] = Form(...),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    verify_form_csrf(user, csrf)
    months = orgtime.month_label(period)
    queued_count = 0
    missing_email = 0
    smtp_host = storage.get_setting("smtp_host", "")

    for sid in slip_ids:
        slip = payroll.get_slip(storage, sid)
        if not slip or slip.get("status") == "on_hold":
            continue
        if user.role == "staff":
            from ..rbac import check_employee_dept_scope
            check_employee_dept_scope(storage, user, int(slip["employee_id"]))
        emp = employees_service.get_employee(storage, slip["employee_id"])
        if not payroll.intern_payslip_allowed(storage, (emp or {}).get("employment_type")):
            continue
        email = (emp or {}).get("email")
        phone = (emp or {}).get("phone")
        has_wa = bool(getattr(settings, "notify_whatsapp_payslip", True) and phone)
        if not email and not has_wa:
            missing_email += 1
            continue
        if email:
            row_id = notify.queue_email(
                storage, email, "payslip", settings=settings, category="payslip",
                name=(emp.get("name") or "").split(" ")[0] or "there",
                period=months,
                gross=f"₹{numfmt.group(float(slip['monthly_gross']), 2)}",
                deductions=f"₹{numfmt.group(float(slip['total_deductions']), 2)}",
                net=f"₹{numfmt.group(float(slip['net_pay']), 2)}",
            )
            if row_id:
                storage.execute(
                    "UPDATE notifications SET meta=? WHERE id=?",
                    (f'{{"template":"payslip","slip_id":{slip["id"]}}}', row_id),
                )
                queued_count += 1
        if has_wa:
            wa_id = notify.queue_whatsapp(
                storage, phone, "payslip", settings=settings,
                name=(emp.get("name") or "").split(" ")[0] or "there",
                period=months,
            )
            if wa_id:
                storage.execute(
                    "UPDATE notifications SET meta=? WHERE id=?",
                    (f'{{"template":"payslip","slip_id":{slip["id"]}}}', wa_id),
                )
                queued_count += 1

    if queued_count > 0:
        if smtp_host:
            notify.wake()
            msg = (f"Queued {queued_count} payslip email(s) for {months}. They are being sent in the background — "
                   "see Notifications for delivery status.")
        else:
            msg = f"Queued {queued_count} payslip email(s). (Note: Configure SMTP in Settings → Email & Notifications to send live emails)."
    else:
        msg = "No payslips could be queued."
    if missing_email:
        msg += f" {missing_email} employee(s) skipped (no email on file)."
    return redirect(f"/payroll?period={period}", ok=msg)


@router.post("/slips/bulk-status")
def set_bulk_slips_status(
    request: Request,
    period: str = Form(...),
    status: str = Form(...),
    slip_ids: list[int] = Form(...),
    reason: str = Form(""),
    csrf: str = Form("", alias="_csrf"),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    verify_form_csrf(user, csrf)
    if user.role == "staff":
        from ..rbac import check_employee_dept_scope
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
    period: str | None = None,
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
    period: str | None = None,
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
    period: str | None = None,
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
    period: str = Form(...),
    only_missing: str = Form(""),
    send_now: str = Form(""),
):
    """Queue one payslip email per employee for a month, then optionally send."""
    verify_form_csrf(user, csrf)
    run = payroll.get_run(storage, period)
    if run is None:
        return redirect("/payroll", err=f"No payroll run for {period} yet.", period=period)
    if run["status"] == "draft":
        return redirect(
            "/payroll", period=period,
            err="Finalise the run before emailing payslips — draft figures can still change.",
        )

    slips = payroll.list_slips(storage, period)
    queued, skipped, already = 0, 0, 0
    months = orgtime.month_label(period)

    for slip in slips:
        if slip.get("status") == "on_hold":
            skipped += 1
            continue
        employee = employees_service.get_employee(storage, slip["employee_id"])
        address = (employee or {}).get("email")
        phone = (employee or {}).get("phone")
        has_wa = bool(getattr(settings, "notify_whatsapp_payslip", True) and phone)
        if not address and not has_wa:
            skipped += 1
            continue
        if address and only_missing:
            # match this exact payslip only — not any old email that mentions the month (NTF-02)
            previous = storage.query_one(
                "SELECT id FROM notifications WHERE category='payslip' AND recipient=? "
                "AND (meta LIKE ? OR meta LIKE ?) LIMIT 1",
                (address, f'%"slip_id":{slip["id"]}}}%', f'%"slip_id":{slip["id"]},%'),
            )
            if previous:
                already += 1
                continue
        if address:
            row_id = notify.queue_email(
                storage, address, "payslip", settings=settings, category="payslip",
                name=(employee.get("name") or "").split(" ")[0] or "there",
                period=months,
                gross=f"₹{numfmt.group(float(slip['monthly_gross']), 2)}",
                deductions=f"₹{numfmt.group(float(slip['total_deductions']), 2)}",
                net=f"₹{numfmt.group(float(slip['net_pay']), 2)}",
            )
            if row_id:
                queued += 1
                # keep the payslip id so the PDF can be regenerated as an attachment
                storage.execute(
                    "UPDATE notifications SET meta=? WHERE id=?",
                    (f'{{"template":"payslip","slip_id":{slip["id"]}}}', row_id),
                )
        if has_wa:
            wa_id = notify.queue_whatsapp(
                storage, phone, "payslip", settings=settings,
                name=(employee.get("name") or "").split(" ")[0] or "there",
                period=months,
            )
            if wa_id:
                storage.execute(
                    "UPDATE notifications SET meta=? WHERE id=?",
                    (f'{{"template":"payslip","slip_id":{slip["id"]}}}', wa_id),
                )
                queued += 1

    message = f"Queued {queued} payslip email(s) for {months}"
    if skipped:
        message += f", {skipped} skipped (no email address)"
    if already:
        message += f", {already} already sent"
    if queued and send_now:
        notify.wake()
        message += ". Sending now in the background"
    return redirect("/payroll", ok=message + ".", period=period)
