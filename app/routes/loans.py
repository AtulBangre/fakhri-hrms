"""Loans and Salary Advances management routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..auth import SessionUser, require_hr
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..forms import failed, keep_form, parse_amount
from .. import notify
from ..services import loans as loans_service
from ..services import employees as employees_service
from ..services import orgtime
from .. import numfmt

router = APIRouter(prefix="/loans", tags=["loans"])


@router.get("", response_class=HTMLResponse)
def loans_dashboard(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    status: str | None = None,
):
    loans = loans_service.list_loans(storage, status=status)
    summary = loans_service.loan_summary(storage)
    employees = storage.query("SELECT id, code, name, department, designation FROM employees WHERE status = 'active' ORDER BY name")
    if user.role == "staff":
        from ..rbac import filter_by_dept_scope, get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            loans = filter_by_dept_scope(loans, scope)
            employees = filter_by_dept_scope(employees, scope)
    today = orgtime.today(settings)

    return render(
        request,
        "loans.html",
        active="loans",
        user=user,
        loans=loans,
        summary=summary,
        employees=employees,
        today=today,
        status_filter=status or "all",
    )


@router.post("")
def disburse_loan(
    request: Request,
    employee_id: int = Form(...),
    loan_type: str = Form("salary_advance"),
    principal_amount: str = Form(""),
    monthly_emi: str = Form("0"),
    disbursed_on: str = Form(""),
    reason: str = Form(""),
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)

    def refused(error, field=None):
        """Show the page again with the form as typed (ui-ux.md 7.1)."""
        keep_form(request, "loan-new", error, page="/loans", field=field)
        return failed(loans_dashboard(request, user=user, storage=storage, settings=settings))

    from ..rbac import check_employee_dept_scope
    check_employee_dept_scope(storage, user, employee_id)
    try:
        principal_amount = parse_amount(principal_amount, "principal_amount")
        monthly_emi = parse_amount(monthly_emi, "monthly_emi", 0.0)
        if not disbursed_on.strip():
            raise employees_service.ValidationError("Pick the disbursement date.", field="disbursed_on")
        loan_id = loans_service.create_loan(
            storage,
            employee_id=employee_id,
            principal_amount=principal_amount,
            monthly_emi=monthly_emi,
            disbursed_on=disbursed_on,
            loan_type=loan_type,
            reason=reason,
            actor=user.username,
        )
    except employees_service.ValidationError as exc:
        return refused(exc)
    except Exception as exc:
        return refused(f"Error disbursing loan: {exc}")

    emp = employees_service.get_employee(storage, employee_id)
    if emp:
        loan_label = loan_type.replace("_", " ").title()
        amt_str = f"{numfmt.group(principal_amount, 2)}"
        notify.push_employee(
            storage, settings, employee_id,
            f"{loan_label} Disbursed",
            f"A {loan_label} of ₹{amt_str} has been disbursed to you.",
            "/me/loans", category="loan",
        )
        if settings.notify_email_enabled and emp.get("email"):
            notify.queue_email(
                storage, emp["email"], "hr_alert", settings=settings, category="loan",
                name=emp["name"], subject=f"{loan_label} Disbursed (₹{amt_str})",
                message=f"Hi {emp['name']}, your {loan_label} of ₹{amt_str} has been disbursed.",
                link="/me/loans",
            )
        if getattr(settings, "notify_whatsapp_leave", True) and emp.get("phone"):
            notify.queue_whatsapp(
                storage, emp["phone"], "loan_decided", settings=settings,
                loan_type=loan_label, amount=amt_str, status="approved & disbursed",
            )

    return redirect("/loans", ok=f"Loan #{loan_id} of ₹{numfmt.group(principal_amount, 2)} recorded.")


@router.post("/{loan_id}/close")
def close_loan_route(
    loan_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    reason: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/loans")
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    loan = loans_service.get_loan(storage, loan_id)
    if loan is not None:
        from ..rbac import check_employee_dept_scope
        check_employee_dept_scope(storage, user, int(loan["employee_id"]))
    try:
        loans_service.close_loan(storage, loan_id, actor=user.username, reason=reason)
    except Exception as exc:
        return redirect(back, err=f"Failed to close loan: {exc}")

    if loan:
        emp = employees_service.get_employee(storage, loan["employee_id"])
        if emp:
            loan_label = loan.get("loan_type", "loan").replace("_", " ").title()
            amt_str = f"{numfmt.group(loan['principal_amount'], 2)}"
            notify.push_employee(
                storage, settings, loan["employee_id"],
                f"{loan_label} Closed",
                f"Your {loan_label} (#{loan_id}) is fully settled and closed.",
                "/me/loans", category="loan",
            )
            if settings.notify_email_enabled and emp.get("email"):
                notify.queue_email(
                    storage, emp["email"], "hr_alert", settings=settings, category="loan",
                    name=emp["name"], subject=f"{loan_label} Fully Settled & Closed (#{loan_id})",
                    message=f"Hi {emp['name']}, your {loan_label} (#{loan_id}) of ₹{amt_str} has been marked as fully settled and closed.",
                    link="/me/loans",
                )
            if getattr(settings, "notify_whatsapp_leave", True) and emp.get("phone"):
                notify.queue_whatsapp(
                    storage, emp["phone"], "loan_closed", settings=settings,
                    loan_type=loan_label, amount=amt_str, loan_id=loan_id,
                )

    return redirect(back, ok=f"Loan #{loan_id} has been marked as closed.")


@router.post("/{loan_id}/approve")
def approve_loan_route(
    loan_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/loans")
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    loan = loans_service.get_loan(storage, loan_id)
    if loan is not None:
        from ..rbac import check_employee_dept_scope
        check_employee_dept_scope(storage, user, int(loan["employee_id"]))
    try:
        loans_service.approve_loan(storage, loan_id, actor=user.username)
    except Exception as exc:
        return redirect(back, err=f"Failed to approve loan: {exc}")

    if loan:
        emp = employees_service.get_employee(storage, loan["employee_id"])
        if emp:
            loan_label = loan.get("loan_type", "loan").replace("_", " ").title()
            amt_str = f"{numfmt.group(loan['principal_amount'], 2)}"
            notify.push_employee(
                storage, settings, loan["employee_id"],
                f"{loan_label} Approved",
                f"Your request for ₹{amt_str} has been approved.",
                "/me/loans", category="loan",
            )
            if settings.notify_email_enabled and emp.get("email"):
                notify.queue_email(
                    storage, emp["email"], "hr_alert", settings=settings, category="loan",
                    name=emp["name"], subject=f"{loan_label} Approved (₹{amt_str})",
                    message=f"Hi {emp['name']}, your request for {loan_label} of ₹{amt_str} has been approved by HR.",
                    link="/me/loans",
                )
            if getattr(settings, "notify_whatsapp_leave", True) and emp.get("phone"):
                notify.queue_whatsapp(
                    storage, emp["phone"], "loan_decided", settings=settings,
                    loan_type=loan_label, amount=amt_str, status="approved",
                )

    return redirect(back, ok=f"Loan #{loan_id} has been approved and activated.")


@router.post("/{loan_id}/reject")
def reject_loan_route(
    loan_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    reason: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/loans")
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    loan = loans_service.get_loan(storage, loan_id)
    if loan is not None:
        from ..rbac import check_employee_dept_scope
        check_employee_dept_scope(storage, user, int(loan["employee_id"]))
    try:
        loans_service.reject_loan(storage, loan_id, actor=user.username, reason=reason)
    except Exception as exc:
        return redirect(back, err=f"Failed to reject loan: {exc}")

    if loan:
        emp = employees_service.get_employee(storage, loan["employee_id"])
        if emp:
            loan_label = loan.get("loan_type", "loan").replace("_", " ").title()
            amt_str = f"{numfmt.group(loan['principal_amount'], 2)}"
            notify.push_employee(
                storage, settings, loan["employee_id"],
                f"{loan_label} Rejected",
                f"Your request for ₹{amt_str} was not approved." + (f" Note: {reason}" if reason else ""),
                "/me/loans", category="loan",
            )
            if settings.notify_email_enabled and emp.get("email"):
                notify.queue_email(
                    storage, emp["email"], "hr_alert", settings=settings, category="loan",
                    name=emp["name"], subject=f"{loan_label} Request Not Approved (₹{amt_str})",
                    message=f"Hi {emp['name']}, your request for {loan_label} of ₹{amt_str} was not approved by HR." + (f"\n\nReason / Note: {reason}" if reason else ""),
                    link="/me/loans",
                )
            if getattr(settings, "notify_whatsapp_leave", True) and emp.get("phone"):
                notify.queue_whatsapp(
                    storage, emp["phone"], "loan_decided", settings=settings,
                    loan_type=loan_label, amount=amt_str, status="rejected", note=reason,
                )

    return redirect(back, ok=f"Loan #{loan_id} has been rejected.")
