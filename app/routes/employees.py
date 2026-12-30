"""Employee management: onboarding, editing, salary structure and face enrolment."""

from __future__ import annotations

from ..config import DEFAULT_PL_ACCRUAL_PER_MONTH

import json
import logging
import math
from datetime import date
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from urllib.parse import urlencode

from .. import auth, notify
from ..auth import SessionUser, generate_password, get_user_for_employee, require_hr
from ..deps import get_client_ip, get_face, get_settings_dep, get_storage, paginate, redirect, render, return_target
from ..forms import MonthOrNone, failed, form_body, keep_form, submitted_values
from ..face import FaceServiceBusy, FaceServiceError, FaceServiceUnavailable
from ..services import records
from ..uploads import UploadError, enforce_storage_quota, read_capped
from ..services import attendance as attendance_service
from ..services import deductions as deductions_service
from ..services import employees as employees_service
from ..services import employees_bulk
from ..services import employees_export
from ..services import leave as leave_service
from ..services import appraisal as appraisal_service
from ..services import exits as exits_service
from ..services import orgtime
from ..rbac import (
    check_employee_dept_scope,
    deny_if_dept_scoped,
    in_dept_scope,
    require_manageable_login,
    scope_departments,
    user_dept_scope,
    user_has_permission,
)


def _set_password_link(storage, portal_user: dict) -> str:
    """A one-time link for login messages, so a password is never stored in the outbox."""
    return f"/set-password?token={auth.issue_password_link(storage, portal_user['id'])}"


def _month_presets(today: date) -> dict[str, str]:
    cur_first = today.replace(day=1)
    if today.month == 12:
        next_first = today.replace(year=today.year + 1, month=1, day=1)
    else:
        next_first = today.replace(month=today.month + 1, day=1)
    if today.month == 1:
        prev_first = today.replace(year=today.year - 1, month=12, day=1)
    else:
        prev_first = today.replace(month=today.month - 1, day=1)
    return {
        "cur_month_iso": cur_first.isoformat(),
        "cur_month_label": cur_first.strftime("%b %Y"),
        "next_month_iso": next_first.isoformat(),
        "next_month_label": next_first.strftime("%b %Y"),
        "prev_month_iso": prev_first.isoformat(),
        "prev_month_label": prev_first.strftime("%b %Y"),
    }


logger = logging.getLogger("hrms.employees")
router = APIRouter(prefix="/employees", tags=["employees"])


def _require_emp_access(storage, user: SessionUser, employee_id: int, perm: str | None = None) -> None:
    if perm and user.is_limited and not user_has_permission(storage, user, perm):
        raise HTTPException(status_code=403, detail=f"Permission '{perm}' is required.")
    check_employee_dept_scope(storage, user, employee_id)

ALLOWED_IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/bmp")
MAX_FACE_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB
PER_PAGE = 50


def _can_see_salary(storage, user: SessionUser) -> bool:
    return user_has_permission(storage, user, "salary.view_edit") or user_has_permission(storage, user, "payroll.manage")


def _tail(value: str | None) -> str:
    """``30012345678`` → ``••••5678``: enough to recognise, not to use."""
    text = str(value or "").strip()
    return f"••••{text[-4:]}" if text else ""


def _hide_private(storage, user: SessionUser, employee: dict) -> dict:
    """A copy of the employee without the pay and identity details this login may not see."""
    employee = dict(employee)
    if not _can_see_salary(storage, user):
        for field in ("monthly_gross", "retention_percent", "retention_months", "retention_enabled"):
            employee[field] = None
    if not user_has_permission(storage, user, "employees.sensitive"):
        for field in ("pan", "account_number", "ifsc"):
            employee[field] = _tail(employee.get(field))
    return employee


def _check_department(storage, user: SessionUser, department: str | None) -> None:
    """Someone limited to departments may only place people in those departments."""
    if not in_dept_scope(storage, user, department):
        raise employees_service.ValidationError(
            "Choose one of your own departments: " + ", ".join(user_dept_scope(storage, user)) + ".", field="department")


def _as_float(value: str | None) -> float:
    """A typed amount; anything unreadable, NaN or infinite counts as 0."""
    try:
        number = float((value or "0").replace(",", "").strip() or 0)
    except ValueError:
        return 0.0
    return number if math.isfinite(number) else 0.0


@router.get("")
def list_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    q: str | None = None,
    department: str | None = None,
    shift_id: str | None = None,
    work_mode: str | None = None,
    profile: str | None = None,
    status: str = "active",
    page: int = 1,
    sort: str = "name",
    dir: str = "asc",
):
    sort = sort if sort in employees_service.EMPLOYEE_SORTS else "name"
    direction = "desc" if dir == "desc" else "asc"
    show_salary = _can_see_salary(storage, user)
    if sort == "gross" and not show_salary:
        sort = "name"  # the order alone would reveal who earns more
    in_scope = scope_departments(storage, user, department)
    total_count = employees_service.count_employees(
        storage, q=q, department=in_scope, shift_id=shift_id, work_mode=work_mode, profile=profile, status=status
    )
    pager = paginate(total_count, page, PER_PAGE)
    people = employees_service.list_employees(
        storage, q=q, department=in_scope, shift_id=shift_id, work_mode=work_mode, profile=profile, status=status, limit=PER_PAGE, offset=pager["offset"],
        sort=sort, direction=direction,
    )
    for person in people:
        person["completeness"] = employees_service.employee_profile_completeness(person)
        if not show_salary:
            person["monthly_gross"] = None
    shifts = storage.query("SELECT * FROM shifts ORDER BY is_default DESC, name ASC")
    export_query = urlencode(
        {k: v for k, v in (("q", q or ""), ("department", department or ""), ("status", status or "all"), ("shift_id", shift_id or ""), ("work_mode", work_mode or ""), ("profile", profile or "")) if v}
    )
    return render(
        request,
        "employees.html",
        active="employees",
        user=user,
        employees=people,
        show_salary=show_salary,
        stats=employees_service.stats(storage, user_dept_scope(storage, user)),
        departments=employees_service.departments(storage),
        shifts=shifts,
        filters={"q": q or "", "department": department or "", "shift_id": shift_id or "", "work_mode": work_mode or "", "profile": profile or "", "status": status, "sort": sort, "dir": direction},
        pager=pager,
        missing_face={row["id"] for row in employees_service.employees_missing_face(storage)},
        export_query=export_query,
    )


def _export_hidden_columns(storage, user: SessionUser) -> frozenset[str]:
    hide = frozenset() if _can_see_salary(storage, user) else employees_export.SALARY_FIELDS
    if not user_has_permission(storage, user, "employees.sensitive"):
        hide |= employees_export.IDENTITY_FIELDS
    return hide


def _audit_export(request: Request, storage, user: SessionUser, kind: str, hide: frozenset[str]) -> None:
    """Who took a copy of the staff list, and whether pay and bank details were in it."""
    contains = [label for label, fields in (("salary", employees_export.SALARY_FIELDS),
                                            ("bank and identity", employees_export.IDENTITY_FIELDS))
                if not fields <= hide]
    storage.audit(actor=user.username, action="export_employees", entity="employee",
                  detail=f"{kind}; includes {' and '.join(contains) or 'no salary or bank details'}",
                  ip=get_client_ip(request))


@router.get("/export.xlsx")
def export_xlsx(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    q: str = "",
    department: str = "",
    shift_id: str = "",
    work_mode: str = "",
    status: str = "all",
):
    """Download full employee records in styled Excel (.xlsx) spreadsheet format."""
    hide = _export_hidden_columns(storage, user)
    _audit_export(request, storage, user, "Excel", hide)
    xlsx_bytes = employees_export.export_employees_xlsx(
        storage, settings, q=q, department=scope_departments(storage, user, department), shift_id=shift_id,
        work_mode=work_mode, status=status, hide=hide,
    )
    today_str = orgtime.today(settings).isoformat()
    filename = f"employees_all_details_{today_str}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export.csv")
def export_csv(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    q: str = "",
    department: str = "",
    shift_id: str = "",
    work_mode: str = "",
    status: str = "all",
):
    """Download full employee records in UTF-8 BOM CSV format for Excel."""
    hide = _export_hidden_columns(storage, user)
    _audit_export(request, storage, user, "CSV", hide)
    csv_text = employees_export.export_employees_csv(
        storage, settings, q=q, department=scope_departments(storage, user, department), shift_id=shift_id,
        work_mode=work_mode, status=status, hide=hide,
    )
    today_str = orgtime.today(settings).isoformat()
    filename = f"employees_all_details_{today_str}.csv"
    return Response(
        content=csv_text.encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/chart")
def org_chart(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    rows = storage.query(
        "SELECT id, code, name, department, designation, manager_id, status FROM employees WHERE status = 'active' ORDER BY department, name"
    )
    rows = [row for row in rows if in_dept_scope(storage, user, row["department"])]
    dept_map: dict[str, list[dict]] = {}
    for r in rows:
        d = r["department"] or "General"
        dept_map.setdefault(d, []).append(dict(r))

    # Reporting lines: a tree from manager_id. People whose manager is missing or
    # inactive are roots, so nobody disappears from the chart.
    by_id = {r["id"]: dict(r, reports=[]) for r in rows}
    roots: list[dict] = []
    for node in sorted(by_id.values(), key=lambda n: (n["name"] or "").lower()):
        parent = by_id.get(node.get("manager_id"))
        (parent["reports"] if parent and parent is not node else roots).append(node)
    # leaders with teams first, then everyone who reports straight to HR
    roots.sort(key=lambda n: (not n["reports"], (n["name"] or "").lower()))

    return render(
        request,
        "org_chart.html",
        active="employees",
        user=user,
        departments=dept_map,
        roots=roots,
        view=request.query_params.get("view", "reporting"),
        total_active=len(rows),
    )


@router.get("/bulk-update")
def bulk_update_page(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    department: str | None = None,
):
    where = "WHERE status = 'active'"
    params = []
    if department:
        where += " AND department = ?"
        params.append(department)
    people = storage.query(f"SELECT id, code, name, department, designation, shift_id FROM employees {where} ORDER BY name", params)
    people = [person for person in people if in_dept_scope(storage, user, person["department"])]
    shifts = storage.query("SELECT id, name, start_time, end_time FROM shifts ORDER BY name")
    return render(
        request,
        "employee_bulk_update.html",
        active="employees",
        user=user,
        employees=people,
        shifts=shifts,
        departments=employees_service.departments(storage),
        selected_dept=department or "",
    )


@router.post("/bulk-update")
def bulk_update_apply(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    employee_ids: list[int] = Form(...),
    new_department: str = Form(""),
    new_shift_id: str = Form(""),
    recalculate_current_month: str = Form("0"),
):
    auth.verify_form_csrf(user, csrf)
    if not user_has_permission(storage, user, "employees.manage"):
        raise HTTPException(status_code=403, detail="Insufficient permissions to bulk-update employees.")
    for emp_id in employee_ids:
        check_employee_dept_scope(storage, user, emp_id)
    if new_department.strip():
        try:
            _check_department(storage, user, new_department)
        except employees_service.ValidationError as exc:
            return redirect("/employees/bulk-update", err=str(exc))
    if new_shift_id.strip() and not (new_shift_id.strip().isdigit() and storage.query_one(
            "SELECT 1 AS ok FROM shifts WHERE id = ?", (int(new_shift_id),))):
        return redirect("/employees/bulk-update", err="Choose a shift from the list.")
    with storage.transaction():
        for emp_id in employee_ids:
            if new_department.strip():
                storage.execute_tx("UPDATE employees SET department = ? WHERE id = ?", (new_department.strip(), emp_id))
            if new_shift_id.strip():
                storage.execute_tx("UPDATE employees SET shift_id = ? WHERE id = ?", (int(new_shift_id), emp_id))
    
    recalc_count = 0
    if new_shift_id.strip() and recalculate_current_month in ("1", "true", "on", "yes"):
        for emp_id in employee_ids:
            res = attendance_service.recalculate_employee_attendance(storage, emp_id, actor=user.username)
            recalc_count += res.get("updated", 0)

    storage.audit(actor=user.username, action="bulk_update_employees", detail=f"Updated {len(employee_ids)} employees")
    msg = f"Updated {len(employee_ids)} employee{'' if len(employee_ids) == 1 else 's'}."
    if recalc_count > 0:
        msg += f" Recalculated {recalc_count} current month attendance records."
    return redirect("/employees", ok=msg)


@router.get("/bulk-template")
def bulk_template(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """Download standard CSV template with last 18 months salary headers for bulk employee import."""
    content = employees_bulk.generate_sample_csv(storage, settings)
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=employees_bulk_upload_template.csv"},
    )


@router.post("/bulk-upload")
def bulk_upload(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    form=Depends(form_body),
):
    """Bulk import employees and past 18-month disbursed salaries from CSV."""
    from ..auth import verify_form_csrf

    verify_form_csrf(user, str(form.get("_csrf") or ""))
    if user.is_limited and not user_has_permission(storage, user, "employees.manage"):
        raise HTTPException(status_code=403, detail="Permission 'employees.manage' is required.")
    deny_if_dept_scoped(storage, user, "Bulk import")
    if user.is_limited and not user_has_permission(storage, user, "salary.view_edit"):
        raise HTTPException(status_code=403, detail="Bulk import sets salaries, so permission 'salary.view_edit' is required.")
    file_item = form.get("file")
    if not file_item or not getattr(file_item, "filename", ""):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Please select a valid CSV file to upload."})

    try:
        raw_bytes = read_capped(file_item.file)
        content = raw_bytes.decode("utf-8-sig", errors="replace")
        tenant = getattr(request.state, "tenant", None)
        if getattr(settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"):
            import csv, io
            reader = csv.DictReader(io.StringIO(content))
            existing_codes = {
                str(r["code"]).strip().lower()
                for r in storage.query("SELECT code FROM employees WHERE status = 'active'")
            }
            new_active = sum(
                1 for r in reader
                if any((v or "").strip() for v in r.values())
                and str(r.get("code") or r.get("emp_code") or "").strip().lower() not in existing_codes
            )
            active_emp = len(existing_codes)
            max_emp = int(tenant.get("max_employees") or 25)
            if active_emp + max(1, new_active) > max_emp and new_active > 0:
                return JSONResponse(
                    status_code=403,
                    content={"ok": False, "error": f"Employee quota reached ({active_emp}/{max_emp}). Upgrade your SaaS plan to import {new_active} more staff."},
                )
        res = employees_bulk.import_employees_csv(storage, settings, content, actor=user.username)
        return JSONResponse(content={"ok": True, **res})
    except Exception as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})


def _can_edit_salary(storage, user: SessionUser) -> bool:
    return user_has_permission(storage, user, "salary.view_edit")


def _candidate_letter(storage, user: SessionUser, letter_id: int | None) -> dict | None:
    """The candidate letter a new employee may be created from, or ``None``.

    Needs the letters permission, and only a letter that belongs to no employee yet: linking
    any other letter would copy someone else's letter into this person's documents.
    """
    if not letter_id or not user_has_permission(storage, user, "letters_docs.manage"):
        return None
    from ..services import letters as letters_service

    letter = letters_service.get_generated_letter(storage, letter_id)
    return letter if letter and not letter.get("employee_id") and letter.get("candidate_name") else None


@router.get("/new")
def new_page(
    request: Request,
    from_letter_id: int | None = None,
    name: str = "",
    email: str = "",
    phone: str = "",
    designation: str = "",
    department: str = "",
    monthly_gross: str = "",
    joined_on: str = "",
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    prefill = {}
    if user.is_limited and not user_has_permission(storage, user, "employees.manage"):
        raise HTTPException(status_code=403, detail="Permission 'employees.manage' is required.")
    if from_letter_id:
        letter = _candidate_letter(storage, user, from_letter_id)
        if letter:
            prefill["from_letter_id"] = str(from_letter_id)
            prefill["name"] = letter.get("candidate_name") or letter.get("employee_name") or ""
            prefill["email"] = letter.get("candidate_email") or ""
            prefill["phone"] = letter.get("candidate_phone") or ""
            if letter.get("candidate_data_json"):
                try:
                    cdata = json.loads(letter["candidate_data_json"])
                    prefill["designation"] = cdata.get("designation") or ""
                    prefill["department"] = cdata.get("department") or ""
                    prefill["monthly_gross"] = str(cdata.get("monthly_gross") or "")
                    prefill["joined_on"] = cdata.get("joined_on") or ""
                except Exception:
                    pass
    if name: prefill["name"] = name
    if email: prefill["email"] = email
    if phone: prefill["phone"] = phone
    if designation: prefill["designation"] = designation
    if department: prefill["department"] = department
    if monthly_gross: prefill["monthly_gross"] = monthly_gross
    if joined_on: prefill["joined_on"] = joined_on
    if "professional_tax" not in prefill:
        prefill["professional_tax"] = "0"

    if not _can_edit_salary(storage, user):
        prefill.pop("monthly_gross", None)
    today = orgtime.today(storage.settings)
    return render(
        request,
        "employee_form.html",
        active="employees",
        user=user,
        employee=None,
        show_salary=_can_edit_salary(storage, user),
        suggested_code=employees_service.next_employee_code(storage),
        departments=employees_service.departments(storage),
        employment_types=employees_service.EMPLOYMENT_TYPES,
        employment_labels=employees_service.EMPLOYMENT_LABELS,
        shifts=storage.query("SELECT id, name, start_time, end_time FROM shifts ORDER BY name"),
        managers=storage.query("SELECT id, code, name, designation, department, email FROM employees WHERE status = 'active' ORDER BY name"),
        form=prefill,
        pl_policy_mode=storage.get_setting("pl_policy_mode", "accrual"),
        pl_annual_default=storage.get_float("pl_annual_quota", 6.0),
        pl_accrual_default=storage.get_float("pl_accrual_per_month", DEFAULT_PL_ACCRUAL_PER_MONTH),
        month_presets=_month_presets(today),
    )


#: Tabs of the employee profile; ``?tab=`` opens one directly (reloads and redirects keep it).
PROFILE_TABS = ("overview", "attendance", "leave", "salary", "documents")

IDENTITY_FIELDS = ("address", "emergency_contact", "pan", "aadhaar", "bank_name", "account_holder",
                   "account_number", "ifsc", "date_of_birth", "anniversary", "uan", "esic_ip")
KYC_UPLOADS = (("doc_aadhaar", "aadhaar"), ("doc_pan", "pan"), ("doc_resume", "resume"))


def _opt_number(value: str, field: str, kind=float):
    """A number typed into an optional field (blank means none)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return kind(value)
    except ValueError:
        raise employees_service.ValidationError(
            "Enter a whole number." if kind is int else "Enter a number.", field=field) from None


def _form_error(request, user, storage, data, message, errors: dict | None = None):
    keep_form(request, "employee", message, page="/employees/new", errors=errors)
    return render(
        request, "employee_form.html", active="employees", user=user, employee=None,
        show_salary=_can_edit_salary(storage, user), month_presets=_month_presets(orgtime.today(storage.settings)),
        form=data, suggested_code=data.get("code") or employees_service.next_employee_code(storage),
        departments=employees_service.departments(storage),
        employment_types=employees_service.EMPLOYMENT_TYPES,
        employment_labels=employees_service.EMPLOYMENT_LABELS,
        shifts=storage.query("SELECT id, name, start_time, end_time FROM shifts ORDER BY name"),
        managers=storage.query("SELECT id, code, name, designation, department, email FROM employees WHERE status = 'active' ORDER BY name"),
        pl_policy_mode=storage.get_setting("pl_policy_mode", "accrual"),
        pl_annual_default=storage.get_float("pl_annual_quota", 6.0),
        pl_accrual_default=storage.get_float("pl_accrual_per_month", DEFAULT_PL_ACCRUAL_PER_MONTH),
        status_code=422,
    )


@router.post("")
def create(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    form=Depends(form_body),
):
    """Onboard an employee: details, salary, optional KYC files and a portal login (C1–C3).

    The employee is saved first; a rejected document never loses the form — it is
    reported on the employee page instead.
    """
    from ..auth import verify_form_csrf

    verify_form_csrf(user, str(form.get("_csrf") or ""))
    if user.is_limited and not user_has_permission(storage, user, "employees.manage"):
        raise HTTPException(status_code=403, detail="Permission 'employees.manage' is required.")
    tenant = getattr(request.state, "tenant", None)
    if getattr(settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"):
        active_emp = int((storage.query_one("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'") or {}).get("n") or 0)
        max_emp = int(tenant.get("max_employees") or 25)
        if active_emp >= max_emp:
            return _form_error(
                request, user, storage, {k: str(v) for k, v in form.items() if isinstance(v, str) and k != "_csrf"},
                f"Employee quota reached ({active_emp}/{max_emp}). Upgrade your SaaS plan to add more staff.",
            )
    text = lambda key, default="": str(form.get(key) or default).strip()  # noqa: E731
    can_salary = _can_edit_salary(storage, user)
    data = {
        "name": text("name"), "code": text("code"), "email": text("email"), "phone": text("phone"),
        "department": text("department"), "designation": text("designation"),
        "joined_on": text("joined_on") or None, "employment_type": text("employment_type", "full_time"),
        "monthly_gross": _as_float(text("monthly_gross")), "basic": _as_float(text("basic")),
        "hra": _as_float(text("hra")), "other_allowances": _as_float(text("other_allowances")),
        "pf": _as_float(text("pf")), "esi": _as_float(text("esi")),
        "professional_tax": _as_float(text("professional_tax")), "notes": text("notes"),
        "statutory_mode": text("statutory_mode", "fixed"), "_actor": user.username,
        "shift_id": text("shift_id") or None,
        "manager_id": text("manager_id") or None,
        "custom_pl_accrual": text("custom_pl_accrual") or None,
        "custom_sl_quota": text("custom_sl_quota") or None,
        "custom_cl_quota": text("custom_cl_quota") or None,
        "remote_work_enabled": 1 if text("remote_work_enabled") in ("1", "on", "true") else 0,
        "custom_grace_minutes": text("custom_grace_minutes") or None,
        "custom_shift_start": text("custom_shift_start") or None,
        "custom_shift_end": text("custom_shift_end") or None,
        "retention_enabled": 1 if text("retention_enabled") in ("1", "on", "true") else 0,
        "retention_percent": _as_float(text("retention_percent", "20")),
        "retention_months": text("retention_months") or 3,
        **{field: text(field) for field in IDENTITY_FIELDS},
        "skip_documents": text("skip_documents"), "create_login": text("create_login"),
        "send_welcome": text("send_welcome"), "portal_username": text("portal_username"),
    }
    required = (("name", "Name"), ("code", "Employee code"), ("joined_on", "Date of joining"))
    missing = {key: f"{label} is required." for key, label in required if not data.get(key)}
    if not can_salary:
        # Someone with the salary permission adds the pay later; nothing sent here counts.
        for field in ("monthly_gross", "basic", "hra", "other_allowances", "pf", "esi", "professional_tax"):
            data[field] = 0.0
        data.update(statutory_mode="fixed", retention_enabled=0, retention_percent=20.0, retention_months=3)
    elif data["monthly_gross"] <= 0 and data["employment_type"] not in ("trainee", "intern"):
        missing["monthly_gross"] = "Monthly gross is required."
    if missing:
        names = ", ".join(text.replace(" is required.", "").lower() for text in missing.values())
        return _form_error(request, user, storage, data, f"Please fill in: {names}.", errors=missing)
    try:
        for field, kind in (("custom_grace_minutes", int), ("retention_months", int), ("shift_id", int),
                            ("manager_id", int), ("custom_pl_accrual", float), ("custom_sl_quota", float),
                            ("custom_cl_quota", float)):
            data[field] = _opt_number(str(data[field] if data[field] is not None else ""), field, kind)
        _check_department(storage, user, data["department"])
        employee_id = employees_service.create_employee(storage, dict(data))
    except employees_service.ValidationError as exc:
        return _form_error(request, user, storage, data, str(exc),
                           errors={exc.field: str(exc)} if exc.field else None)
    storage.audit(actor=user.username, action="create_employee", entity="employee", entity_id=employee_id,
                  detail=data["name"])
    employee = employees_service.get_employee(storage, employee_id)

    # KYC documents (C2)
    uploaded, failed = 0, []
    if not data["skip_documents"]:
        uploads = list(KYC_UPLOADS)
        extra_category = text("doc_extra_category", "photo")
        uploads.append(("doc_extra", extra_category if extra_category in ("photo", "offer_letter") else "other"))
        for field, category in uploads:
            item = form.get(field)
            if not getattr(item, "filename", ""):
                continue
            try:
                content = read_capped(item.file)
                enforce_storage_quota(settings, tenant, len(content))
                records.add_document(storage, settings, employee_id=employee_id, data=content,
                                     original_name=item.filename, category=category, uploaded_by=user.username)
                uploaded += 1
            except (UploadError, ValueError) as exc:
                failed.append(f"{item.filename}: {exc}")

    # Link candidate letter if onboarded from offer letter
    letter_id_val = text("from_letter_id")
    if letter_id_val.isdigit() and _candidate_letter(storage, user, int(letter_id_val)):
        try:
            lid = int(letter_id_val)
            storage.execute("UPDATE generated_letters SET employee_id = ? WHERE id = ? AND employee_id IS NULL",
                            (employee_id, lid))
            from ..services import letters as letters_service
            letter_row = letters_service.get_generated_letter(storage, lid)
            if letter_row and letter_row.get("body_text"):
                org_name = storage.get_setting("org_name", settings.org_name) or "Fakhri IT Services"
                pdf_bytes = letters_service.stored_letter_pdf(storage, letter_row, org_name)
                records.add_document(
                    storage,
                    settings,
                    employee_id=employee_id,
                    data=pdf_bytes,
                    original_name=f"Offer_Letter_{employee['code']}.pdf",
                    category="offer_letter",
                    title="Offer Letter (Official)",
                    notes="Generated from HR Letter Studio upon candidate onboarding",
                    uploaded_by=user.username,
                )
                uploaded += 1
        except Exception:
            logger.exception("could not file the offer letter for employee %s", employee_id)
            failed.append("Offer letter: could not be added to the documents")

    # Portal login (C3)
    credentials = None
    login_note = ""
    should_create_login = data.get("create_login")
    if should_create_login is None or should_create_login in ("1", "true", "on"):
        try:
            portal_user, password = auth.ensure_employee_login(
                storage, employee, username=data.get("portal_username") or None)
            credentials = {
                "username": portal_user["username"],
                "password": password,
                "email": employee.get("email"),
                "phone": employee.get("phone"),
            }
            # One link for every channel: issuing a new one cancels the one before it.
            welcome = data.get("send_welcome", "1") in ("1", "true", "on") and (employee.get("email") or employee.get("phone"))
            link = _set_password_link(storage, portal_user) if welcome else ""
            if employee.get("email") and welcome:
                notify.queue_email(
                    storage, employee["email"], "welcome", settings=settings, category="welcome",
                    name=employee["name"].split(" ")[0],
                    code=employee.get("code") or "",
                    username=portal_user["username"],
                    link=link,
                    hours=auth.PASSWORD_LINK_HOURS,
                    email=employee["email"],
                    phone=employee.get("phone"),
                )
                login_note = f" A link to set their password was emailed to {employee['email']}."
            if employee.get("phone") and welcome:
                try:
                    notify.queue_whatsapp(
                        storage, employee["phone"], "welcome", settings=settings,
                        name=employee["name"].split(" ")[0],
                        code=employee.get("code") or "",
                        username=portal_user["username"],
                        link=link,
                        hours=auth.PASSWORD_LINK_HOURS,
                        email=employee.get("email"),
                        phone=employee["phone"],
                    )
                except Exception:
                    pass
        except ValueError as exc:
            failed.append(f"Portal login: {exc}")

    message = f"{employee['name']} added."
    if uploaded:
        message += f" {uploaded} document(s) uploaded."
    message += login_note
    if credentials and not employee.get("email"):
        # shown exactly once, in the response body — never in a URL or the log
        return render(request, "employee_created.html", active="employees", user=user, employee=employee,
                      credentials=credentials, message=message, failed=failed)
    if failed:
        return redirect(f"/employees/{employee_id}", ok=message,
                        err="Not saved: " + "; ".join(failed[:4]))
    return redirect(f"/employees/{employee_id}", ok=message + " Now enrol their face for gate attendance.")


@router.get("/{employee_id}/edit")
def edit_page(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    employee = employees_service.get_employee(storage, employee_id)
    if employee is None:
        return redirect("/employees", err="Employee not found.")
    return _render_edit(request, user, storage, employee)


def _render_edit(request, user, storage, employee, submitted: dict | None = None):
    """The edit form; ``submitted`` refills it after a refused save (values typed win)."""
    employee_id = employee["id"]
    today = orgtime.today(storage.settings)
    today_iso = today.isoformat()
    history = employees_service.salary_history(storage, employee_id)
    latest_salary = next(
        (r for r in history if (r.get("effective_from") or "") <= today_iso),
        history[0] if history else {},
    )
    def _s(val: object) -> str:
        return "" if val is None else str(val)

    show_salary = _can_edit_salary(storage, user)
    if not show_salary:
        employee, latest_salary = {**employee, "monthly_gross": None}, {}
    salary_form = {
        "monthly_gross": _s(employee.get("monthly_gross")),
        "basic": _s(latest_salary.get("basic")),
        "hra": _s(latest_salary.get("hra")),
        "other_allowances": _s(latest_salary.get("other_allowances")),
        "pf": _s(latest_salary.get("pf")),
        "esi": _s(latest_salary.get("esi")),
        "professional_tax": _s(latest_salary.get("professional_tax")) if latest_salary.get("professional_tax") is not None else "0",
        "statutory_mode": latest_salary.get("statutory_mode") or "fixed",
        "effective_from": _month_presets(today)["cur_month_iso"],
        "remote_work_enabled": employee.get("remote_work_enabled") or 0,
        "custom_grace_minutes": _s(employee.get("custom_grace_minutes")),
        "custom_shift_start": str(employee.get("custom_shift_start") or ""),
        "custom_shift_end": str(employee.get("custom_shift_end") or ""),
        "custom_pl_accrual": _s(employee.get("custom_pl_accrual")),
        "custom_sl_quota": _s(employee.get("custom_sl_quota")),
        "custom_cl_quota": _s(employee.get("custom_cl_quota")),
        "retention_enabled": bool(employee.get("retention_enabled")),
        "retention_percent": _s(employee.get("retention_percent")) or "20",
        "retention_months": _s(employee.get("retention_months")) or "3",
        "status": employee.get("status") or "active",
        "self_punch_mode": employee.get("self_punch_mode") or "inherit",
    }
    if submitted:
        salary_form.update(submitted)
        salary_form["retention_enabled"] = submitted.get("retention_enabled") in ("1", "on", "true", True)
    return render(
        request,
        "employee_form.html",
        active="employees",
        user=user,
        employee=employee,
        show_salary=show_salary,
        suggested_code=employee["code"],
        departments=employees_service.departments(storage),
        employment_types=employees_service.EMPLOYMENT_TYPES,
        employment_labels=employees_service.EMPLOYMENT_LABELS,
        shifts=storage.query("SELECT id, name, start_time, end_time FROM shifts ORDER BY name"),
        managers=storage.query("SELECT id, code, name, designation, department, email FROM employees WHERE status = 'active' AND id != ? ORDER BY name", (employee_id,)),
        form=salary_form,
        masked_aadhaar=employees_service.masked_aadhaar(employee.get("aadhaar_last4")),
        self_punch_labels=employees_service.SELF_PUNCH_LABELS,
        company_punch_mode=storage.get_setting("allow_employee_self_punch", "disabled"),
        pl_policy_mode=storage.get_setting("pl_policy_mode", "accrual"),
        pl_annual_default=storage.get_float("pl_annual_quota", 6.0),
        pl_accrual_default=storage.get_float("pl_accrual_per_month", DEFAULT_PL_ACCRUAL_PER_MONTH),
        month_presets=_month_presets(today),
    )


@router.get("/{employee_id}")
def detail(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    period: MonthOrNone = None,
    tab: str = "",
    back: str = "",
):
    _require_emp_access(storage, user, employee_id, perm="employees.view")
    employee = employees_service.get_employee(storage, employee_id)
    if employee is None:
        return redirect("/employees", err="Employee not found.")

    today = orgtime.today(settings)
    month_asked = bool(period)  # picking a month means "show me attendance"
    parsed_period = orgtime.parse_period(period[:7] if period else None)
    period = parsed_period or orgtime.period_of(today)
    summary = attendance_service.employee_month_summary(storage, settings, employee_id, period)
    history = employees_service.salary_history(storage, employee_id)
    latest = history[0] if history else {}
    salary_defaults = {
        "basic": latest.get("basic", 0) or 0,
        "hra": latest.get("hra", 0) or 0,
        "other_allowances": latest.get("other_allowances", 0) or 0,
        "pf": latest.get("pf", 0) or 0,
        "esi": latest.get("esi", 0) or 0,
        "professional_tax": latest.get("professional_tax") if latest.get("professional_tax") is not None else 0,
        "statutory_mode": latest.get("statutory_mode") or "fixed",
    }
    today_iso = today.isoformat()
    active_rev_id = None
    for rev in history:
        if rev["effective_from"] <= today_iso:
            active_rev_id = rev["id"]
            break

    annotated_history = []
    for i, rev in enumerate(history):
        item = dict(rev)
        is_upcoming = rev["effective_from"] > today_iso
        is_active = (rev["id"] == active_rev_id)
        if is_upcoming:
            item["status_badge"] = "upcoming"
            item["status_label"] = "Upcoming"
        elif is_active:
            item["status_badge"] = "active"
            item["status_label"] = "Active"
        else:
            item["status_badge"] = "past"
            item["status_label"] = "Past"

        prev_rev = history[i + 1] if i + 1 < len(history) else None
        if prev_rev and float(prev_rev.get("monthly_gross") or 0) > 0:
            diff = float(rev.get("monthly_gross") or 0) - float(prev_rev.get("monthly_gross") or 0)
            pct = (diff / float(prev_rev["monthly_gross"])) * 100
            item["diff_amount"] = diff
            item["diff_pct"] = pct
        else:
            item["diff_amount"] = 0.0
            item["diff_pct"] = 0.0
        annotated_history.append(item)

    month_presets = _month_presets(today)
    emp_shift = orgtime.shift_for(storage, employee)
    shift_start = emp_shift["start_time"]
    shift_end = emp_shift["end_time"]
    manager = storage.query_one("SELECT id, code, name, designation, email FROM employees WHERE id = ?", (employee.get("manager_id"),)) if employee.get("manager_id") else None

    # 360° Profile aggregations: KYC docs, Assets, Direct Reports, Deductions & Fines
    docs = records.list_documents(storage, employee_id=employee_id, limit=50)
    assigned_assets = records.assets_for_employee(storage, employee_id)
    direct_reports = storage.query(
        """
        SELECT id, code, name, designation, department, email, photo_filename
        FROM employees
        WHERE manager_id = ? AND status = 'active'
        ORDER BY name COLLATE NOCASE
        """,
        (employee_id,),
    )
    emp_deductions = deductions_service.employee_deductions_for_period(storage, employee_id, period)
    total_deductions_amount = round(
        float(summary.get("late_fines") or 0.0) + sum(float(d.get("amount") or 0.0) for d in emp_deductions),
        2,
    )
    masked_aadhaar = employees_service.masked_aadhaar(employee.get("aadhaar_last4"))
    # Overview (ui-ux.md 9.2): the latest payslip and where the paperwork stands.
    latest_slip = storage.query_one(
        "SELECT id, period, net_pay, status FROM payslips WHERE employee_id = ? ORDER BY period DESC, id DESC LIMIT 1",
        (employee_id,),
    )
    docs_status = {
        "total": len(docs),
        "unverified": sum(1 for d in docs if not d.get("verified")),
        "has_id": any(d.get("category") in ("aadhaar", "pan") for d in docs),
    }

    show_salary = _can_see_salary(storage, user)
    completeness = employees_service.employee_profile_completeness(employee)
    has_salary = float(employee.get("monthly_gross") or 0) > 0
    employee = _hide_private(storage, user, employee)
    if not show_salary:
        annotated_history, salary_defaults, latest_slip = [], {key: 0 for key in salary_defaults}, None
        emp_deductions, total_deductions_amount = [], 0.0
        if tab == "salary":
            tab = "overview"

    return render(
        request,
        "employee_detail.html",
        active="employees",
        user=user,
        employee=employee,
        show_salary=show_salary,
        has_salary=has_salary,
        completeness=completeness,
        active_tab=tab if tab in PROFILE_TABS else ("attendance" if month_asked else "overview"),
        back_url=return_target(back, "/employees"),
        manager=manager,
        period=period,
        period_label=orgtime.month_label(period),
        summary=summary,
        balance=leave_service.balance(storage, settings, employee_id),
        salaries=annotated_history,
        salary_defaults=salary_defaults,
        month_presets=month_presets,
        leaves=leave_service.list_leave(storage, employee_id=employee_id, limit=25),
        exit_record=exits_service.latest_for(storage, employee_id),
        appraisals=appraisal_service.for_employee(storage, employee_id)[:1],
        today=today,
        today_iso=today.isoformat(),
        today_kind=orgtime.day_kind(storage, today),
        today_row=attendance_service.get_row(storage, employee_id, today),
        attendance_days=attendance_service.employee_month_days(storage, settings, employee, period),
        shift_start=shift_start,
        shift_end=shift_end,
        emp_shift=emp_shift,
        leave_types=orgtime.ALL_LEAVE_TYPES,
        leave_labels=orgtime.LEAVE_LABELS,
        all_statuses=orgtime.ALL_STATUSES,
        status_labels=orgtime.STATUS_LABELS,
        ess_user=auth.get_user_for_employee(storage, employee_id),
        suggested_password=auth.generate_password(),
        docs=docs,
        doc_categories=records.DOC_CATEGORIES,
        assigned_assets=assigned_assets,
        direct_reports=direct_reports,
        emp_deductions=emp_deductions,
        total_deductions_amount=total_deductions_amount,
        masked_aadhaar=masked_aadhaar,
        latest_slip=latest_slip,
        latest_slip_label=orgtime.month_label(latest_slip["period"]) if latest_slip else "",
        docs_status=docs_status,
    )


@router.post("/{employee_id}")
def update(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    name: str = Form(...),
    code: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    department: str = Form(""),
    designation: str = Form(""),
    joined_on: str = Form(""),
    employment_type: str = Form("full_time"),
    status: str = Form("active"),
    notes: str = Form(""),
    address: str = Form(""),
    emergency_contact: str = Form(""),
    pan: str = Form(""),
    aadhaar: str = Form(""),
    bank_name: str = Form(""),
    account_holder: str = Form(""),
    account_number: str = Form(""),
    ifsc: str = Form(""),
    date_of_birth: str = Form(""),
    anniversary: str = Form(""),
    enable_portal: str = Form(""),
    self_punch_mode: str = Form(""),
    shift_id: str = Form(""),
    manager_id: str = Form(""),
    custom_pl_accrual: str = Form(""),
    custom_sl_quota: str = Form(""),
    custom_cl_quota: str = Form(""),
    remote_work_enabled: str = Form("0"),
    custom_grace_minutes: str = Form(""),
    custom_shift_start: str = Form(""),
    custom_shift_end: str = Form(""),
    uan: str = Form(""),
    esic_ip: str = Form(""),
    monthly_gross: str = Form(""),
    basic: str = Form("0"),
    hra: str = Form("0"),
    other_allowances: str = Form("0"),
    pf: str = Form("0"),
    esi: str = Form("0"),
    professional_tax: str = Form("0"),
    statutory_mode: str = Form("fixed"),
    effective_from: str = Form(""),
    salary_note: str = Form(""),
    recalculate_current_month: str = Form("0"),
    retention_enabled: str = Form("0"),
    retention_percent: str = Form("20"),
    retention_months: str = Form("3"),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    before = employees_service.get_employee(storage, employee_id)
    if before is None:
        return redirect("/employees", err="Employee not found.")

    def refused(exc: Exception):
        """Show the form again with everything typed and the error by its field (F1)."""
        keep_form(request, "employee", exc, page=f"/employees/{employee_id}/edit")
        typed = {key: values[-1] for key, values in submitted_values(request).items()}
        return failed(_render_edit(request, user, storage, before, typed))

    try:
        data = {
            "name": name, "code": code, "email": email, "phone": phone, "department": department,
            "designation": designation, "joined_on": joined_on or None, "employment_type": employment_type,
            "notes": notes, "_actor": user.username, "address": address, "emergency_contact": emergency_contact,
            "pan": pan, "bank_name": bank_name, "account_holder": account_holder,
            "account_number": account_number, "ifsc": ifsc,
            "date_of_birth": date_of_birth.strip() or None,
            "anniversary": anniversary.strip() or None,
            "shift_id": _opt_number(shift_id, "shift_id", int),
            "manager_id": _opt_number(manager_id, "manager_id", int),
            "custom_pl_accrual": _opt_number(custom_pl_accrual, "custom_pl_accrual"),
            "custom_sl_quota": _opt_number(custom_sl_quota, "custom_sl_quota"),
            "custom_cl_quota": _opt_number(custom_cl_quota, "custom_cl_quota"),
            "remote_work_enabled": 1 if remote_work_enabled in ("1", "on", "true") else 0,
            "custom_grace_minutes": _opt_number(custom_grace_minutes, "custom_grace_minutes", int),
            "custom_shift_start": custom_shift_start.strip() or None,
            "custom_shift_end": custom_shift_end.strip() or None,
            "uan": uan.strip() or None,
            "esic_ip": esic_ip.strip() or None,
            "retention_enabled": 1 if retention_enabled in ("1", "on", "true") else 0,
            "retention_percent": _as_float(retention_percent) if retention_percent.strip() else 20.0,
            "retention_months": _opt_number(retention_months, "retention_months", int) or 3,
        }
    except employees_service.ValidationError as exc:
        return refused(exc)
    if not _can_edit_salary(storage, user):
        # These decide pay, so the profile form must not be a way around the salary permission.
        monthly_gross = ""
        for field in ("retention_enabled", "retention_percent", "retention_months"):
            data.pop(field)
    if aadhaar.strip():  # empty means "keep what is on file"
        data["aadhaar"] = aadhaar
    if self_punch_mode:
        data["self_punch_mode"] = self_punch_mode
    try:
        if department.strip().lower() != str(before.get("department") or "").strip().lower():
            _check_department(storage, user, department)
        # One unit: a refused salary revision must not leave the profile half saved.
        with storage.transaction():
            if status != before["status"] and status == "active":
                tenant = getattr(request.state, "tenant", None)
                if getattr(storage.settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"):
                    active_emp = int((storage.query_one("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'") or {}).get("n") or 0)
                    max_emp = int(tenant.get("max_employees") or 25)
                    if active_emp >= max_emp:
                        return redirect(
                            f"/employees/{employee_id}",
                            err=f"Employee quota reached ({active_emp}/{max_emp}). Upgrade your SaaS plan to reactivate.",
                        )
            employees_service.update_employee(storage, employee_id, data)
            if status != before["status"]:
                # through set_status, so going inactive also closes the portal login (SEC-05)
                employees_service.set_status(storage, employee_id, status, actor=user.username)
                if status == "active" and enable_portal:
                    portal = auth.get_user_for_employee(storage, employee_id)
                    if portal:
                        auth.set_user_active(storage, portal["id"], True)

            # Update salary structure if provided and changed
            if monthly_gross.strip():
                new_gross = _as_float(monthly_gross)
                if new_gross > 0:
                    today_iso = orgtime.today(storage.settings).isoformat()
                    history = employees_service.salary_history(storage, employee_id)
                    latest = next(
                        (r for r in history if (r.get("effective_from") or "") <= today_iso),
                        history[0] if history else {},
                    )
                    gross_changed = abs(float(latest.get("monthly_gross") or 0) - new_gross) > 0.01
                    structure_changed = (
                        abs(float(latest.get("basic") or 0) - _as_float(basic)) > 0.01
                        or abs(float(latest.get("hra") or 0) - _as_float(hra)) > 0.01
                        or abs(float(latest.get("other_allowances") or 0) - _as_float(other_allowances)) > 0.01
                        or abs(float(latest.get("pf") or 0) - _as_float(pf)) > 0.01
                        or abs(float(latest.get("esi") or 0) - _as_float(esi)) > 0.01
                        or abs(float(latest.get("professional_tax") or 0) - _as_float(professional_tax)) > 0.01
                    )
                    if (gross_changed or structure_changed) or not history:
                        employees_service.set_salary(
                            storage,
                            employee_id,
                            monthly_gross=new_gross,
                            basic=_as_float(basic),
                            hra=_as_float(hra),
                            other_allowances=_as_float(other_allowances),
                            pf=_as_float(pf),
                            esi=_as_float(esi),
                            professional_tax=_as_float(professional_tax),
                            statutory_mode=statutory_mode or "fixed",
                            effective_from=effective_from or None,
                            note=salary_note.strip() or "Updated via Edit Employee profile",
                            actor=user.username,
                        )
    except employees_service.ValidationError as exc:
        return refused(exc)

    recalc_count = 0
    new_shift = int(shift_id) if shift_id.strip() else None
    new_grace = int(custom_grace_minutes) if custom_grace_minutes.strip() else None
    new_start = custom_shift_start.strip() or None
    new_end = custom_shift_end.strip() or None
    timing_changed = (
        new_shift != before.get("shift_id")
        or new_grace != before.get("custom_grace_minutes")
        or new_start != before.get("custom_shift_start")
        or new_end != before.get("custom_shift_end")
    )
    if timing_changed and recalculate_current_month in ("1", "true", "on", "yes"):
        res = attendance_service.recalculate_employee_attendance(storage, employee_id, actor=user.username)
        recalc_count = res.get("updated", 0)

    ok_msg = "Employee details updated."
    if recalc_count > 0:
        ok_msg += f" Recalculated {recalc_count} current month attendance records for the updated shift/timing."
    return redirect(f"/employees/{employee_id}", ok=ok_msg)


@router.post("/{employee_id}/toggle-remote")
def toggle_remote(
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    emp = employees_service.get_employee(storage, employee_id)
    if emp is None:
        return redirect("/employees", err="Employee not found.")
    new_val = 0 if emp.get("remote_work_enabled") else 1
    employees_service.update_employee(storage, employee_id, {"remote_work_enabled": new_val})
    storage.audit(actor=user.username, action="toggle_remote_work", entity="employee", entity_id=employee_id, detail=f"remote_work={new_val}")
    status_label = "enabled" if new_val else "disabled"
    return redirect(back, ok=f"Remote work {status_label} for {emp['name']}.",
                    undo=f"/employees/{employee_id}/toggle-remote")


@router.post("/{employee_id}/documents")
def upload_document(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    form=Depends(form_body),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, str(form.get("_csrf") or ""))
    # Back to the tab (and row) the upload was sent from; the Documents tab by default.
    back = return_target(str(form.get("return_to") or ""), f"/employees/{employee_id}?tab=documents")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    category = str(form.get("category") or "other").strip()
    title = str(form.get("title") or "").strip() or None
    notes = str(form.get("notes") or "").strip() or None
    external_url = str(form.get("external_url") or "").strip() or None
    file_item = form.get("file")
    has_file = bool(file_item and getattr(file_item, "filename", ""))
    if not has_file and not external_url:
        return redirect(back, err="Choose a file to upload or paste a valid document link (https://...).")

    try:
        from ..uploads import enforce_storage_quota

        data = read_capped(file_item.file) if has_file else None
        if data:
            enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(data))
        records.add_document(
            storage,
            settings,
            employee_id=employee_id,
            data=data,
            original_name=file_item.filename if has_file else None,
            external_url=external_url,
            category=category,
            title=title,
            notes=notes,
            uploaded_by=user.username,
        )
    except (UploadError, ValueError) as exc:
        return redirect(back, err=str(exc))

    return redirect(back, ok="Document saved.")


@router.post("/{employee_id}/documents/{document_id}/delete")
def delete_document(
    employee_id: int,
    document_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=documents")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    try:
        doc_row = records.get_document(storage, document_id)
        if int(doc_row["employee_id"]) != int(employee_id):
            raise HTTPException(status_code=404, detail="Document not found for this employee.")
        records.delete_document(storage, settings, document_id, actor=user.username)
    except ValueError as exc:
        return redirect(back, err=str(exc))

    return redirect(back, ok="Document deleted.")


@router.post("/{employee_id}/salary")
def set_salary(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    monthly_gross: str = Form(...),
    basic: str = Form("0"),
    hra: str = Form("0"),
    other_allowances: str = Form("0"),
    pf: str = Form("0"),
    esi: str = Form("0"),
    professional_tax: str = Form("0"),
    statutory_mode: str = Form("fixed"),
    effective_from: str = Form(""),
    note: str = Form(""),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=salary")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    if user.is_limited:

        if not user_has_permission(storage, user, "salary.view_edit"):
            raise HTTPException(status_code=403, detail="Permission 'salary.view_edit' is required.")
    try:
        rev = employees_service.set_salary(
            storage, employee_id, monthly_gross=_as_float(monthly_gross), basic=_as_float(basic),
            hra=_as_float(hra), other_allowances=_as_float(other_allowances), pf=_as_float(pf),
            esi=_as_float(esi), professional_tax=_as_float(professional_tax),
            effective_from=effective_from or None, note=note or None, actor=user.username,
            statutory_mode=statutory_mode,
        )
        eff_nice = orgtime.human_date(rev["effective_from"])
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    return redirect(back, ok=f"Salary structure updated — effective from {eff_nice}.")


@router.post("/{employee_id}/face")
def enrol_face(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    face=Depends(get_face),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    image: UploadFile = File(...),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    payload = image.file.read(MAX_FACE_IMAGE_BYTES + 1)
    if not payload:
        return redirect(back, err="Empty capture — try again in better light.")
    if len(payload) > MAX_FACE_IMAGE_BYTES:
        return redirect(back, err=f"Image too large ({len(payload) / 1_048_576:.1f} MB); limit is 8 MB.")
    if image.content_type and image.content_type not in ALLOWED_IMAGE_TYPES:
        return redirect(back, err=f"Unsupported image type {image.content_type}.")

    try:
        from ..uploads import enforce_storage_quota
        enforce_storage_quota(storage.settings, getattr(request.state, "tenant", None), len(payload))
        result = employees_service.enrol_face(
            storage, face, employee_id, payload, actor=user.username
        )
    except UploadError as exc:
        return redirect(back, err=str(exc))
    except employees_service.DuplicateFaceError as exc:
        return redirect(back, err=str(exc))
    except FaceServiceBusy:
        return redirect(back, err="The face service is busy with another photo. Wait a few seconds and enrol again.")
    except FaceServiceUnavailable as exc:
        return redirect(back, err=f"Face service offline: {exc}")
    except FaceServiceError as exc:
        return redirect(back, err=f"Enrolment failed: {exc.message}")

    score = f"{result.det_score:.2f}" if result.det_score is not None else "n/a"
    return redirect(back, ok=f"Face enrolled (detection score {score}).")


@router.post("/{employee_id}/face/delete")
def remove_face(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    face=Depends(get_face),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    try:
        employees_service.unenrol_face(storage, face, employee_id, actor=user.username)
    except FaceServiceUnavailable as exc:
        return redirect(back, err=f"Face service offline: {exc}")
    return redirect(back, ok="Face removed — this person can no longer scan.")


@router.post("/{employee_id}/status")
def toggle_status(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    status: str = Form(...),
    enable_portal: str = Form(""),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    if status == "active":
        before = employees_service.get_employee(storage, employee_id)
        if before and before["status"] != "active":
            tenant = getattr(request.state, "tenant", None)
            if getattr(storage.settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"):
                active_emp = int((storage.query_one("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'") or {}).get("n") or 0)
                max_emp = int(tenant.get("max_employees") or 25)
                if active_emp >= max_emp:
                    return redirect(
                        back,
                        err=f"Employee quota reached ({active_emp}/{max_emp}). Upgrade your SaaS plan to reactivate.",
                    )
    try:
        employees_service.set_status(storage, employee_id, status, actor=user.username)
    except employees_service.ValidationError as exc:
        return redirect(back, err=str(exc))
    message = f"Marked {status}."
    if status == "inactive":
        message += " Their portal login is disabled."
    elif enable_portal:
        portal = auth.get_user_for_employee(storage, employee_id)
        if portal:
            auth.set_user_active(storage, portal["id"], True)
            message += " Portal login re-enabled."
    return redirect(back, ok=message)


@router.post("/{employee_id}/delete")
def delete(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
    csrf: str = Form("", alias="_csrf"),
):
    from ..auth import verify_form_csrf

    verify_form_csrf(user, csrf)
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    try:
        employees_service.delete_employee(storage, employee_id, actor=user.username,
                                          settings=settings, face_service=face)
    except employees_service.ValidationError as exc:
        return redirect("/employees", err=str(exc))
    return redirect("/employees", ok="Employee and all related records deleted.")


@router.get("/{employee_id}/payslips")
def payslips(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    _require_emp_access(storage, user, employee_id, perm="payslips.release")
    employee = employees_service.get_employee(storage, employee_id)
    if employee is None:
        return redirect("/employees", err="Employee not found.")
    slips = storage.query(
        """
        SELECT p.*, r.status AS run_status FROM payslips p
        JOIN payroll_runs r ON r.id = p.run_id
        WHERE p.employee_id = ? ORDER BY p.period DESC
        """,
        (employee_id,),
    )
    return render(
        request, "employee_payslips.html", active="employees", user=user, employee=employee, slips=slips
    )


@router.post("/{employee_id}/portal")
def create_portal_login(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
    password: str = Form(...),
):
    """Create (or reset) the employee's self-service login.

    HR sets or accepts the password in the form, so it is POSTed rather than put
    in a redirect URL — nothing sensitive lands in a query string or access log.
    """
    from ..auth import ensure_employee_login, verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    if len(password) < 8:
        return redirect(back, err="Portal password must be at least 8 characters.")
    employee = employees_service.get_employee(storage, employee_id)
    if employee is None:
        return redirect("/employees", err="Employee not found.")
    existing = get_user_for_employee(storage, employee_id)
    if existing:
        require_manageable_login(storage, user, existing["id"])
    is_reset = existing is not None
    try:
        portal_user, _ = ensure_employee_login(storage, employee, password=password)
        delivery_note = ""
        link = _set_password_link(storage, portal_user) if employee.get("email") or employee.get("phone") else ""
        if employee.get("email"):
            notify.queue_email(
                storage, employee["email"], "welcome", settings=settings, category="welcome",
                name=employee["name"].split(" ")[0],
                username=portal_user["username"],
                link=link,
                hours=auth.PASSWORD_LINK_HOURS,
                email=employee["email"],
                phone=employee.get("phone"),
            )
            delivery_note = f" A link to set a password was emailed to {employee['email']}."
        if employee.get("phone"):
            try:
                notify.queue_whatsapp(
                    storage, employee["phone"], "welcome", settings=settings,
                    name=employee["name"].split(" ")[0],
                    username=portal_user["username"],
                    link=link,
                    hours=auth.PASSWORD_LINK_HOURS,
                    email=employee.get("email"),
                    phone=employee["phone"],
                )
            except Exception:
                pass
    except ValueError as exc:
        return redirect(back, err=str(exc))
    storage.audit(
        actor=user.username, action="ess_login", entity="employee", entity_id=employee_id,
        detail=f"username={portal_user['username']}",
    )
    # Only a hash is stored, so this response is the one chance to show the password.
    return render(
        request, "portal_password_set.html", active="employees", user=user, employee=employee,
        username=portal_user["username"], password=password, is_reset=is_reset,
        delivery_note=delivery_note.strip(),
    )


@router.post("/{employee_id}/portal/disable")
def disable_portal_login(
    request: Request,
    employee_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    return_to: str = Form(""),
):
    from ..auth import disable_employee_login, verify_form_csrf

    verify_form_csrf(user, csrf)
    back = return_target(return_to, f"/employees/{employee_id}?tab=overview")
    _require_emp_access(storage, user, employee_id, perm="employees.manage")
    disabled = disable_employee_login(storage, employee_id)
    storage.audit(actor=user.username, action="ess_login_disabled", entity="employee", entity_id=employee_id)
    if not disabled:
        return redirect(back, err="This employee has no portal login yet.")
    return redirect(back, ok="Portal login disabled — they can no longer sign in.")
