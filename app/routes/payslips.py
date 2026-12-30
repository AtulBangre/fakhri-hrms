"""All Payslips Hub, Per-Template Settings & Manager, Numbering Sequence, and Verification."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import FileResponse

from .. import uploads
from ..auth import SessionUser, current_user, get_session, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, redirect, render
from ..forms import MonthOrBlank
from ..pdf import payslip_branding, payslip_document, render_document_pdf
from ..services import payslip_templates as tpl_svc

router = APIRouter(tags=["payslips"])

ALLOWED_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2 MB

SAMPLE_SLIP: dict[str, Any] = {
    "id": 508,
    "payslip_number": "FIS-2026-0508",
    "period": "2026-11",
    "name": "Aarav Sharma",
    "code": "EMP014",
    "department": "Engineering",
    "designation": "Senior Software Engineer",
    "joined_on": "2023-04-03",
    "account_number": "00001234567890",
    "bank_name": "HDFC Bank",
    "ifsc": "HDFC0000123",
    "present_days": 24,
    "paid_leave_days": 1,
    "lop_days": 1,
    "basis_days": 30,
    "per_day_rate": 2500.0,
    "monthly_gross": 75000.0,
    "earned_gross": 72500.0,
    "bonus": 5000.0,
    "bonus_note": "Quarterly milestone bonus",
    "arrears": 0.0,
    "reimbursement": 1200.0,
    "pf": 1800.0,
    "esi": 0.0,
    "professional_tax": 200.0,
    "tds": 3500.0,
    "tds_note": "New tax regime",
    "late_fine": 250.0,
    "advance": 2000.0,
    "advance_note": "Instalment 2 of 4",
    "other_deduction": 0.0,
    "total_deductions": 7750.0,
    "net_pay": 70950.0,
    "worked_minutes": 11520,
    "status": "finalized",
    "created_at": "2026-11-30T10:30:00Z",
    "updated_at": "2026-11-30T11:15:00Z",
    "finalized_at": "2026-11-30T11:15:00Z",
}


def _preview_doc(request: Request, storage: Any, settings: Any, template_id: int | None = None) -> dict[str, Any]:
    q = request.query_params
    tid = template_id
    if tid is None and q.get("template_id", "").isdigit():
        tid = int(q["template_id"])
    overrides: dict[str, Any] = {}
    for text_key in ("subtitle", "footer_note"):
        if text_key in q:
            overrides[text_key] = q[text_key]
    if "brand" in q:
        overrides["brand"] = q["brand"]
    for bkey in tpl_svc.TEMPLATE_BOOL_FIELDS:
        if bkey in q:
            overrides[bkey] = q[bkey] != "0"
    if overrides.get("subtitle") is not None and not str(overrides["subtitle"]).strip():
        overrides["subtitle"] = None
    look = payslip_branding(storage, overrides, template_id=tid, settings=settings)
    sample = dict(SAMPLE_SLIP)
    sample["payslip_number"] = tpl_svc.format_payslip_number(
        tpl_svc.get_numbering_settings(storage)["format"],
        seq=508,
        period="2026-11",
        emp_code="EMP014",
    )
    return payslip_document(
        sample,
        org_name=storage.get_setting("org_name", settings.org_name),
        period_label="November 2026",
        storage=storage,
        branding=look,
        settings=settings,
    )


from ..entitlements import require_module
from ..rbac import check_employee_dept_scope, get_user_rbac, holds, require_staff_permission


@router.get("/payslips", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def payslips_hub(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    tab: str = "list",
    q: str = "",
    period: MonthOrBlank = "",
    department: str = "",
    status: str = "",
    template_id: str = "",
    sort: str = "period",
    dir: str = "desc",
    page: int = 1,
    per_page: int = 25,
    edit_template: int | None = None,
    ok: str | None = None,
    err: str | None = None,
):
    templates = tpl_svc.list_templates(storage)
    tid_filter = int(template_id) if template_id.strip().isdigit() else None
    hub = tpl_svc.list_all_payslips(
        storage,
        q=q,
        period=period,
        department=department,
        status=status,
        template_id=tid_filter,
        sort=sort,
        direction=dir,
        page=page,
        per_page=per_page,
    )
    if user.is_limited and hub.get("rows"):
        from ..rbac import filter_by_dept_scope, get_user_dept_scope
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            hub["rows"] = filter_by_dept_scope(hub["rows"], scope)
    selected_tpl = None
    if edit_template is not None:
        selected_tpl = tpl_svc.get_template(storage, edit_template)
    if selected_tpl is None and templates:
        selected_tpl = next((t for t in templates if t.get("is_default")), templates[0])
    numbering = tpl_svc.get_numbering_settings(storage)
    sample_number = tpl_svc.format_payslip_number(
        numbering["format"],
        seq=numbering["next_seq"],
        period="2026-11",
        emp_code="EMP014",
    )
    return render(
        request,
        "payslips_hub.html",
        active="payslips",
        user=user,
        tab=tab if tab in ("list", "settings") else "list",
        hub=hub,
        filters={
            "q": q,
            "period": period,
            "department": department,
            "status": status,
            "template_id": template_id,
            "sort": sort,
            "dir": dir,
            "per_page": hub["per_page"],
        },
        templates=templates,
        selected_tpl=selected_tpl,
        numbering=numbering,
        sample_number=sample_number,
        ok=ok,
        err=err,
    )


@router.get("/payslips/preview", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def payslips_preview_html(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    doc = _preview_doc(request, storage, settings)
    return render(
        request,
        "payslip_preview.html",
        active="payslips",
        user=user,
        doc=doc,
        pdf_url=f"/payslips/preview.pdf?{request.url.query}" if request.url.query else "/payslips/preview.pdf",
    )


@router.get("/payslips/preview.pdf", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def payslips_preview_pdf(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    data = render_document_pdf(_preview_doc(request, storage, settings))
    return Response(
        content=data,
        media_type="application/pdf",
        headers={"Content-Disposition": 'inline; filename="payslip-preview.pdf"'},
    )


@router.get("/payslips/logo/{filename}")
def payslip_logo(
    filename: str,
    user: SessionUser = Depends(current_user),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    clean = Path(filename).name
    if clean != filename or ".." in filename:
        return Response(status_code=404)
    path = Path(settings.data_dir) / "uploads" / "branding" / clean
    if not path.is_file():
        return Response(status_code=404)
    return FileResponse(path)


@router.post("/payslips/templates/create", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def create_payslip_template(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    name: str = Form(...),
    subtitle: str = Form("Salary slip"),
    brand_color: str = Form("#991b1b"),
    make_default: str = Form(""),
):
    verify_form_csrf(user, csrf)
    try:
        tpl = tpl_svc.create_template(
            storage,
            name=name,
            subtitle=subtitle,
            brand_color=brand_color,
            make_default=make_default == "1",
            actor=user.username,
        )
    except ValueError as exc:
        return redirect("/payslips", tab="settings", err=str(exc))
    return redirect("/payslips", tab="settings", edit_template=tpl["id"], ok=f"Template '{tpl['name']}' created.")


@router.post("/payslips/templates/{template_id}/update", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def update_payslip_template(
    request: Request,
    template_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    name: str = Form(...),
    subtitle: str = Form("Salary slip"),
    brand_color: str = Form("#991b1b"),
    footer_note: str = Form(""),
    clear_logo: str = Form(""),
    logo: UploadFile | None = File(None),
    show_logo: str = Form(""),
    show_org_name: str = Form(""),
    show_bank: str = Form(""),
    show_attendance: str = Form(""),
    show_attendance_calendar: str = Form(""),
    show_pf_esi_pt: str = Form(""),
    show_tds: str = Form(""),
    show_deduction_notes: str = Form(""),
    show_deduction_explanation: str = Form(""),
    show_generated_ts: str = Form(""),
    show_downloaded_ts: str = Form(""),
    show_verification_code: str = Form(""),
):
    verify_form_csrf(user, csrf)
    logo_filename: str | None = None
    if logo is not None and logo.filename:
        try:
            content = uploads.read_capped(logo.file, limit=MAX_LOGO_BYTES)
        except uploads.UploadError as exc:
            return redirect("/payslips", tab="settings", edit_template=template_id, err=str(exc))
        if content:
            sniffed = uploads.sniff(content)
            if sniffed is None or sniffed[0] not in ("image/png", "image/jpeg", "image/webp"):
                return redirect("/payslips", tab="settings", edit_template=template_id,
                                err="Logo must be a valid PNG, JPG, or WEBP image.")
            try:
                uploads.enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(content))
            except uploads.UploadError as exc:
                return redirect("/payslips", tab="settings", edit_template=template_id, err=str(exc))
            branding_dir = uploads.upload_dir(settings, "branding")
            logo_filename = f"tpl-{template_id}-{secrets.token_hex(6)}{sniffed[1]}"
            (branding_dir / logo_filename).write_bytes(content)

    flags = {
        "show_logo": show_logo == "1",
        "show_org_name": show_org_name == "1",
        "show_bank": show_bank == "1",
        "show_attendance": show_attendance == "1",
        "show_attendance_calendar": show_attendance_calendar == "1",
        "show_pf_esi_pt": show_pf_esi_pt == "1",
        "show_tds": show_tds == "1",
        "show_deduction_notes": show_deduction_notes == "1",
        "show_deduction_explanation": show_deduction_explanation == "1",
        "show_generated_ts": show_generated_ts == "1",
        "show_downloaded_ts": show_downloaded_ts == "1",
        "show_verification_code": show_verification_code == "1",
    }
    try:
        tpl = tpl_svc.update_template(
            storage,
            template_id,
            name=name,
            subtitle=subtitle,
            brand_color=brand_color,
            footer_note=footer_note,
            logo_filename=logo_filename,
            clear_logo=clear_logo == "1",
            flags=flags,
            actor=user.username,
        )
    except ValueError as exc:
        return redirect("/payslips", tab="settings", edit_template=template_id, err=str(exc))
    return redirect("/payslips", tab="settings", edit_template=tpl["id"], ok=f"Template '{tpl['name']}' saved.")


@router.post("/payslips/templates/{template_id}/default", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def set_default_payslip_template(
    template_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    try:
        tpl = tpl_svc.set_default_template(storage, template_id, actor=user.username)
    except ValueError as exc:
        return redirect("/payslips", tab="settings", err=str(exc))
    return redirect("/payslips", tab="settings", edit_template=tpl["id"], ok=f"'{tpl['name']}' is now the default template.")


@router.post("/payslips/templates/{template_id}/duplicate", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def duplicate_payslip_template(
    template_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    try:
        tpl = tpl_svc.duplicate_template(storage, template_id, actor=user.username)
    except ValueError as exc:
        return redirect("/payslips", tab="settings", err=str(exc))
    return redirect("/payslips", tab="settings", edit_template=tpl["id"], ok=f"Template duplicated as '{tpl['name']}'.")


@router.post("/payslips/templates/{template_id}/delete", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def delete_payslip_template(
    template_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    try:
        tpl_svc.delete_template(storage, template_id, actor=user.username)
    except ValueError as exc:
        return redirect("/payslips", tab="settings", edit_template=template_id, err=str(exc))
    return redirect("/payslips", tab="settings", ok="Template deleted.")


@router.post("/payslips/numbering", dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payslips.release"))])
def save_payslip_numbering(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    payslip_number_format: str = Form("{SEQ}"),
    payslip_number_next_seq: str = Form("1"),
):
    verify_form_csrf(user, csrf)
    try:
        next_seq = int(payslip_number_next_seq)
        tpl_svc.save_numbering_settings(
            storage,
            fmt=payslip_number_format,
            next_seq=next_seq,
            actor=user.username,
        )
    except ValueError as exc:
        return redirect("/payslips", tab="settings", err=str(exc))
    return redirect("/payslips", tab="settings", ok="Payslip numbering format updated.")


@router.get("/verify-payslip")
def verify_payslip_page(
    request: Request,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    number: str = "",
    code: str = "",
):
    from ..rate_limit import _LIMITER
    from ..deps import get_client_ip

    user = get_session(request)
    if number.strip():
        ip = get_client_ip(request) or "unknown"
        _LIMITER.check(f"verify-payslip:{ip}", limit=30, window_seconds=60)
    # Payroll staff look slips up by number; anyone else also needs the code printed on the slip.
    may_open = bool(user and user.is_hr and holds(get_user_rbac(storage, user.id)["permissions"], "payslips.release"))
    result = None
    if number.strip():
        result = (tpl_svc.verify_payslip(storage, number) if may_open
                  else tpl_svc.verify_payslip_public(storage, settings, number, code))
        if may_open and result.get("found"):
            check_employee_dept_scope(storage, user, int(result["employee_id"]))
    return render(
        request,
        "verify_payslip.html",
        active="payslips" if user else "",
        user=user,
        query_number=number.strip(),
        query_code=code.strip(),
        may_open=may_open,
        result=result,
    )
