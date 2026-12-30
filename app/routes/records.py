"""Documents, assets and expense claims — HR screens and employee self-service."""

from __future__ import annotations

import math

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse

from .. import notify
from ..auth import SessionUser, require_employee, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..forms import failed, keep_form
from ..entitlements import require_module
from ..rbac import check_employee_dept_scope, require_staff_permission, scope_departments
from ..uploads import UploadError, enforce_storage_quota, human_size, path_for, read_capped
from ..services import employees as employees_service
from ..services import orgtime
from ..services import records
from .. import numfmt

router = APIRouter(tags=["records"])


def _as_float(value: str | None) -> float:
    """A typed amount; anything unreadable, NaN or infinite counts as 0."""
    try:
        number = float((value or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0
    return number if math.isfinite(number) else 0.0


# ============================================================== DOCUMENTS (HR)
@router.get("/documents", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("letters_docs.manage"))])
def documents_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    employee_id: int | None = None,
    category: str = "all",
):
    scope = scope_departments(storage, user)
    rows = records.list_documents(storage, employee_id=employee_id, category=category, departments=scope)
    people = employees_service.list_employees(storage, status="all", limit=500, department=scope)
    return render(
        request, "documents.html", active="documents", user=user,
        rows=rows, employees=people, categories=records.DOC_CATEGORIES,
        summary=records.document_summary(storage, departments=scope),
        filters={"employee_id": employee_id or "", "category": category},
        sizes={row["id"]: human_size(row["size"]) for row in rows},
    )


@router.post("/documents", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("letters_docs.manage"))])
def upload_document(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    employee_id: int = Form(...),
    category: str = Form("other"),
    title: str = Form(""),
    notes: str = Form(""),
    external_url: str = Form(""),
    file: UploadFile | None = File(None),
):
    verify_form_csrf(user, csrf)
    check_employee_dept_scope(storage, user, employee_id)
    try:
        has_file = bool(file and getattr(file, "filename", ""))
        data = read_capped(file.file) if has_file else None
        if data:
            enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(data))
        records.add_document(
            storage, settings, employee_id=employee_id, data=data,
            original_name=file.filename if has_file else None,
            external_url=external_url or None,
            category=category, title=title or None,
            notes=notes or None, uploaded_by=user.username,
        )
    except (UploadError, ValueError) as exc:
        return redirect("/documents", err=str(exc))
    return redirect("/documents", ok="Document saved.")


@router.get("/documents/{document_id}/file", dependencies=[Depends(require_module("performance_docs"))])
def download_document(
    request: Request,
    document_id: int,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """Download a document. HR and the owning employee only."""
    session = request.state.user if hasattr(request.state, "user") else None
    from ..auth import current_user

    session = current_user(request)
    try:
        row = records.get_document(storage, document_id)
    except ValueError:
        return redirect("/documents" if session.is_hr else "/me/profile", err="Document not found.",
                        tab=None if session.is_hr else "documents")
    if not session.is_hr and session.employee_id != row["employee_id"]:
        return redirect("/me/profile", err="That document is not yours.", tab="documents")
    if session.is_hr and session.is_limited:
        from ..rbac import check_employee_dept_scope, user_has_permission
        if not user_has_permission(storage, session, "letters_docs.manage"):
            raise HTTPException(status_code=403, detail="Permission 'letters_docs.manage' is required.")
        check_employee_dept_scope(storage, session, int(row["employee_id"]))
    if row.get("external_url") and not row.get("stored_name"):
        return RedirectResponse(row["external_url"], status_code=303)
    try:
        path = path_for(settings, "documents", row["stored_name"])
    except UploadError as exc:
        return redirect("/documents" if session.is_hr else "/me/profile", err=str(exc),
                        tab=None if session.is_hr else "documents")
    return FileResponse(path, media_type=row["mime"], filename=row["filename"])


@router.post("/documents/{document_id}/verify", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("letters_docs.manage"))])
def verify_document(
    request: Request,
    document_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/documents")
    verify_form_csrf(user, csrf)
    if user.is_limited:
        doc = records.get_document(storage, document_id)
        check_employee_dept_scope(storage, user, int(doc["employee_id"]))
    records.set_verified(storage, document_id, verified=True, actor=user.username)
    return redirect(back, ok="Marked as verified.")


@router.post("/documents/{document_id}/delete", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("letters_docs.manage"))])
def delete_document(
    request: Request,
    document_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/documents")
    verify_form_csrf(user, csrf)
    if user.is_limited:
        doc = records.get_document(storage, document_id)
        check_employee_dept_scope(storage, user, int(doc["employee_id"]))
    records.delete_document(storage, settings, document_id, actor=user.username)
    return redirect(back, ok="Document deleted.")


# ========================================================= DOCUMENTS (employee)
@router.get("/me/documents", dependencies=[Depends(require_module("performance_docs"))])
def my_documents(request: Request, user: SessionUser = Depends(require_employee)):
    """Documents now live on the profile page (a "Documents" tab)."""
    return RedirectResponse("/me/profile?tab=documents", status_code=303)


@router.post("/me/documents", dependencies=[Depends(require_module("performance_docs"))])
def upload_my_document(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    category: str = Form("other"),
    title: str = Form(""),
    external_url: str = Form(""),
    file: UploadFile | None = File(None),
):
    verify_form_csrf(user, csrf)
    employee_id = int(user.employee_id or 0)
    try:
        has_file = bool(file and getattr(file, "filename", ""))
        data = read_capped(file.file) if has_file else None
        if data:
            enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(data))
        records.add_document(
            storage, settings, employee_id=employee_id, data=data,
            original_name=file.filename if has_file else None,
            external_url=external_url or None,
            category=category, title=title or None,
            uploaded_by=user.username,
        )
    except (UploadError, ValueError) as exc:
        return redirect("/me/profile", err=str(exc), tab="documents")
    return redirect("/me/profile", ok="Saved — HR will verify it.", tab="documents")


# ================================================================== ASSETS (HR)
@router.get("/assets", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("assets.manage"))])
def assets_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    status: str = "all",
    category: str = "all",
    q: str | None = None,
):
    return render(
        request, "assets.html", active="assets", user=user,
        rows=records.list_assets(storage, status=status, category=category, q=q),
        stats=records.asset_stats(storage),
        employees=employees_service.list_employees(
            storage, status="active", limit=500, department=scope_departments(storage, user)),
        categories=records.ASSET_CATEGORIES,
        statuses=records.ASSET_STATUSES,
        filters={"status": status, "category": category, "q": q or ""},
    )


@router.post("/assets", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("assets.manage"))])
def create_asset(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    tag: str = Form(...),
    name: str = Form(...),
    category: str = Form("laptop"),
    serial: str = Form(""),
    purchase_date: str = Form(""),
    cost: str = Form("0"),
    notes: str = Form(""),
):
    verify_form_csrf(user, csrf)

    def refused(error, field=None):
        """Show the page again with the form as typed (ui-ux.md 7.1)."""
        keep_form(request, "asset-new", error, page="/assets", field=field)
        return failed(assets_page(request, user=user, storage=storage))

    try:
        records.add_asset(
            storage, tag=tag, name=name, category=category, serial=serial or None,
            purchase_date=purchase_date or None, cost=_as_float(cost), notes=notes or None,
            actor=user.username,
        )
    except ValueError as exc:
        return refused(exc)
    return redirect("/assets", ok=f"Asset {tag.upper()} added.")


@router.post("/assets/{asset_id}/assign", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("assets.manage"))])
def assign_asset(
    request: Request,
    asset_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    employee_id: int = Form(...),
    condition_note: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/assets")
    verify_form_csrf(user, csrf)
    check_employee_dept_scope(storage, user, employee_id)
    try:
        records.assign_asset(
            storage, asset_id=asset_id, employee_id=employee_id,
            condition_note=condition_note or None, actor=user.username,
        )
    except ValueError as exc:
        return redirect(back, err=str(exc))
    return redirect(back, ok="Asset assigned.")


@router.post("/assets/{asset_id}/return", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("assets.manage"))])
def return_asset(
    request: Request,
    asset_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    condition_note: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/assets")
    verify_form_csrf(user, csrf)
    holder = storage.query_one(
        "SELECT employee_id FROM asset_assignments WHERE asset_id = ? AND returned_on IS NULL", (asset_id,))
    if holder:
        check_employee_dept_scope(storage, user, int(holder["employee_id"]))
    try:
        records.return_asset(storage, asset_id=asset_id, condition_note=condition_note or None,
                             actor=user.username)
    except ValueError as exc:
        return redirect(back, err=str(exc))
    return redirect(back, ok="Asset returned to stock.")


@router.get("/assets/{asset_id}", dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("assets.manage"))])
def asset_detail(
    request: Request,
    asset_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    try:
        asset = records.get_asset(storage, asset_id)
    except ValueError as exc:
        return redirect("/assets", err=str(exc))
    return render(
        request, "asset_detail.html", active="assets", user=user, asset=asset,
        history=records.asset_history(storage, asset_id),
        employees=employees_service.list_employees(
            storage, status="active", limit=500, department=scope_departments(storage, user)),
        categories=records.ASSET_CATEGORIES,
    )


@router.get("/me/assets", dependencies=[Depends(require_module("performance_docs"))])
def my_assets(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
):
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))
    return render(
        request, "me_assets.html", active="me-assets", user=user, employee=employee,
        rows=records.assets_for_employee(storage, employee["id"]),
        categories=records.ASSET_CATEGORIES,
    )


# ================================================================ EXPENSES (HR)
@router.get("/expenses", dependencies=[Depends(require_module("loans_expenses")), Depends(require_staff_permission("loans_expenses.manage"))])
def expenses_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    status: str = "all",
):
    rows = records.list_claims(storage, status=status)
    if user.is_limited:
        from ..rbac import filter_by_dept_scope, get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            rows = filter_by_dept_scope(rows, scope)
    return render(
        request, "expenses.html", active="expenses", user=user,
        rows=rows,
        stats=records.expense_stats(storage),
        categories=records.EXPENSE_CATEGORIES,
        status_filter=status,
    )


@router.post("/expenses/{claim_id}/{decision}", dependencies=[Depends(require_module("loans_expenses")), Depends(require_staff_permission("loans_expenses.manage"))])
def decide_expense(
    request: Request,
    claim_id: int,
    decision: str,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    note: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/expenses")
    verify_form_csrf(user, csrf)
    if decision not in ("approve", "reject", "paid"):
        return redirect(back, err="Unknown decision.")
    try:
        target_claim = records.get_claim(storage, claim_id)
    except ValueError as exc:
        return redirect(back, err=str(exc))
    check_employee_dept_scope(storage, user, int(target_claim["employee_id"]))
    if decision == "paid":
        try:
            records.mark_claim_paid(storage, claim_id=claim_id, actor=user.username)
        except ValueError as exc:
            return redirect(back, err=str(exc))
        claim = records.get_claim(storage, claim_id)
        notify.push_employee(storage, settings, claim["employee_id"], "Expense claim paid",
                             f"Your {claim['category']} claim has been paid.", "/me/expenses", category="expense")
        emp = storage.query_one("SELECT phone FROM employees WHERE id = ?", (claim["employee_id"],))
        if emp and emp.get("phone"):
            notify.queue_whatsapp(
                storage, emp["phone"], "expense_update", settings=settings,
                category=claim["category"], amount=f"{numfmt.group(claim['amount'], 2)}", status="paid",
            )
        return redirect(back, ok="Claim marked paid.")
    try:
        claim = records.decide_claim(
            storage, claim_id=claim_id, approve=decision == "approve",
            decided_by=user.username, note=note or None,
        )
    except ValueError as exc:
        return redirect(back, err=str(exc))
    notify.push_employee(storage, settings, claim["employee_id"], f"Expense claim {claim['status']}",
                         f"Your {claim['category']} claim was {claim['status']}." + (f" Note: {note}" if note else ""),
                         "/me/expenses", category="expense")
    emp = storage.query_one("SELECT phone FROM employees WHERE id = ?", (claim["employee_id"],))
    if emp and emp.get("phone"):
        notify.queue_whatsapp(
            storage, emp["phone"], "expense_update", settings=settings,
            category=claim["category"], amount=f"{numfmt.group(claim['amount'], 2)}", status=claim["status"],
        )
    return redirect(back, ok=f"Claim {decision}d.")


@router.get("/expenses/{claim_id}/receipt", dependencies=[Depends(require_module("loans_expenses"))])
def claim_receipt(
    request: Request,
    claim_id: int,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    from ..auth import current_user

    session = current_user(request)
    try:
        claim = records.get_claim(storage, claim_id)
    except ValueError:
        return redirect("/expenses" if session.is_hr else "/me/expenses", err="Claim not found.")
    if not session.is_hr and session.employee_id != claim["employee_id"]:
        return redirect("/me/expenses", err="That receipt is not yours.")
    if session.is_hr and session.is_limited:
        from ..rbac import check_employee_dept_scope, user_has_permission
        if not user_has_permission(storage, session, "loans_expenses.manage"):
            raise HTTPException(status_code=403, detail="Permission 'loans_expenses.manage' is required.")
        check_employee_dept_scope(storage, session, int(claim["employee_id"]))
    if not claim["receipt_name"]:
        return redirect("/expenses" if session.is_hr else "/me/expenses", err="No receipt was attached to this claim.")
    try:
        path = path_for(settings, "receipts", claim["receipt_name"])
    except UploadError as exc:
        return redirect("/expenses" if session.is_hr else "/me/expenses", err=str(exc))
    return FileResponse(path, media_type=claim["receipt_mime"] or "application/octet-stream",
                        filename=f"receipt-{claim_id}{path.suffix}")


# ========================================================== EXPENSES (employee)
@router.get("/me/expenses", dependencies=[Depends(require_module("loans_expenses"))])
def my_expenses(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))
    return render(
        request, "me_expenses.html", active="me-expenses", user=user, employee=employee,
        rows=records.list_claims(storage, employee_id=employee["id"]),
        stats=records.expense_stats(storage, employee_id=employee["id"]),
        categories=records.EXPENSE_CATEGORIES,
        today=orgtime.today(settings),
    )


@router.post("/me/expenses", dependencies=[Depends(require_module("loans_expenses"))])
def submit_expense(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    category: str = Form("travel"),
    amount: str = Form(...),
    expense_date: str = Form(...),
    description: str = Form(""),
    receipt: UploadFile | None = File(None),
):
    verify_form_csrf(user, csrf)


    def refused(error, field=None):
        """Show the page again with the form as typed (ui-ux.md 7.1)."""
        keep_form(request, "expense-claim", error, page="/me/expenses", field=field)
        return failed(my_expenses(request, user=user, storage=storage, settings=settings))

    employee_id = int(user.employee_id or 0)
    payload = None
    try:
        if receipt is not None and receipt.filename:
            raw_receipt = read_capped(receipt.file)
            enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(raw_receipt))
            payload = (raw_receipt, receipt.filename)
        records.submit_claim(
            storage, settings, employee_id=employee_id, amount=_as_float(amount),
            expense_date=expense_date, category=category, description=description or None,
            receipt=payload, submitted_by=user.username,
        )
    except (UploadError, ValueError) as exc:
        return refused(exc)
    notify.push_hr(storage, settings, "New expense claim", f"{user.display_name} submitted a {category} claim.",
                   "/expenses", category="expense")
    return redirect("/me/expenses", ok="Claim submitted — HR will review it.")
