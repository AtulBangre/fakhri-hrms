"""Tests for All Payslips Hub, Per-Template Manager, Configurable Numbering, and Verification."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import pdf
from app.services import orgtime, payroll, payslip_templates as tpl_svc
from tests.helpers import csrf_of


def test_default_template_seeded_and_crud(hr_client: TestClient, storage):
    templates = tpl_svc.list_templates(storage)
    assert len(templates) >= 1
    default = tpl_svc.get_default_template(storage)
    assert default is not None and default["is_default"] == 1

    # Create a second template via HTTP
    csrf = csrf_of(hr_client, "/payslips?tab=settings")
    r = hr_client.post(
        "/payslips/templates/create",
        data={
            "_csrf": csrf,
            "name": "Minimal No-PF",
            "subtitle": "Compact Salary Statement",
            "brand_color": "#0f766e",
            "make_default": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)

    new_default = tpl_svc.get_default_template(storage)
    assert new_default is not None and new_default["name"] == "Minimal No-PF"

    # Update toggles on Minimal No-PF
    r2 = hr_client.post(
        f"/payslips/templates/{new_default['id']}/update",
        data={
            "_csrf": csrf,
            "name": "Minimal No-PF",
            "subtitle": "Compact Salary Statement",
            "brand_color": "#0f766e",
            "footer_note": "Custom footer note",
            "show_logo": "",
            "show_org_name": "",
            "show_bank": "1",
            "show_attendance": "1",
            "show_attendance_calendar": "",
            "show_pf_esi_pt": "",
            "show_tds": "",
            "show_deduction_notes": "",
            "show_deduction_explanation": "",
            "show_generated_ts": "",
            "show_downloaded_ts": "",
            "show_verification_code": "1",
        },
        follow_redirects=False,
    )
    assert r2.status_code in (302, 303)

    updated = tpl_svc.get_template(storage, new_default["id"])
    assert updated is not None
    assert updated["show_logo"] == 0
    assert updated["show_org_name"] == 0
    assert updated["show_pf_esi_pt"] == 0
    assert updated["show_attendance_calendar"] == 0
    assert updated["show_deduction_explanation"] == 0

    # Duplicate and delete
    dup = tpl_svc.duplicate_template(storage, updated["id"], actor="hr")
    assert "(Copy)" in dup["name"]
    tpl_svc.delete_template(storage, dup["id"], actor="hr")
    assert tpl_svc.get_template(storage, dup["id"]) is None


def test_configurable_numbering_and_payroll_binding(hr_client: TestClient, storage, staff):
    csrf = csrf_of(hr_client, "/payslips?tab=settings")
    r = hr_client.post(
        "/payslips/numbering",
        data={
            "_csrf": csrf,
            "payslip_number_format": "FIS-{YYYY}-{SEQ:4}",
            "payslip_number_next_seq": "508",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 303)

    hr_client.post(
        "/payroll/generate",
        data={"_csrf": csrf_of(hr_client, "/payroll"), "period": "2026-10"},
        follow_redirects=False,
    )
    slips = payroll.list_slips(storage, "2026-10")
    assert len(slips) == 3
    nums = sorted(s["payslip_number"] for s in slips)
    assert nums == ["FIS-2026-0508", "FIS-2026-0509", "FIS-2026-0510"]

    default_tpl = tpl_svc.get_default_template(storage)
    assert all(s["template_id"] == default_tpl["id"] for s in slips)

    # Re-running draft payroll must preserve existing payslip numbers
    hr_client.post(
        "/payroll/generate",
        data={"_csrf": csrf_of(hr_client, "/payroll"), "period": "2026-10"},
        follow_redirects=False,
    )
    slips_rerun = payroll.list_slips(storage, "2026-10")
    assert sorted(s["payslip_number"] for s in slips_rerun) == ["FIS-2026-0508", "FIS-2026-0509", "FIS-2026-0510"]


def test_template_toggles_render_in_html_and_pdf(hr_client: TestClient, storage, staff):
    hr_client.post(
        "/payroll/generate",
        data={"_csrf": csrf_of(hr_client, "/payroll"), "period": "2026-10"},
        follow_redirects=False,
    )
    slips = payroll.list_slips(storage, "2026-10")
    slip = payroll.get_slip(storage, slips[0]["id"])
    assert slip is not None

    # Standard template (id=1): should have PF, attendance calendar, timestamps, deduction explanation
    doc_std = pdf.payslip_document(
        slip,
        org_name="Fakhri IT Services",
        period_label=orgtime.month_label(slip["period"]),
        storage=storage,
        template_id=1,
    )
    assert any("Provident fund" in r["label"] for r in doc_std["right_rows"])
    assert doc_std["attendance_calendar"] is not None
    assert any(m.startswith("Generated:") for m in doc_std["meta"])
    assert any(m.startswith("Downloaded:") for m in doc_std["meta"])
    assert len(doc_std["deduction_explanations"]) >= 1
    pdf_bytes = pdf.render_document_pdf(doc_std)
    assert pdf_bytes.startswith(b"%PDF")

    # Minimal template with toggles off
    tpl_min = tpl_svc.create_template(
        storage,
        name="No PF Minimal",
        subtitle="Pay Statement",
        brand_color="#1e3a8a",
        flags={
            "show_logo": False,
            "show_org_name": False,
            "show_bank": True,
            "show_attendance": True,
            "show_attendance_calendar": False,
            "show_pf_esi_pt": False,
            "show_tds": False,
            "show_deduction_notes": False,
            "show_deduction_explanation": False,
            "show_generated_ts": False,
            "show_downloaded_ts": False,
            "show_verification_code": True,
        },
        make_default=False,
    )
    doc_min = pdf.payslip_document(
        slip,
        org_name="Fakhri IT Services",
        period_label=orgtime.month_label(slip["period"]),
        storage=storage,
        template_id=tpl_min["id"],
    )
    assert not any("Provident fund" in r["label"] for r in doc_min["right_rows"])
    assert doc_min["attendance_calendar"] is None
    assert doc_min["deduction_explanations"] == []
    assert not any(m.startswith("Generated:") for m in doc_min["meta"])
    assert not any(m.startswith("Downloaded:") for m in doc_min["meta"])
    assert doc_min["show_org_name"] is False
    assert doc_min["show_logo"] is False
    assert pdf.render_document_pdf(doc_min).startswith(b"%PDF")

    # Slip view has Download PDF as primary and Print as desktop-only
    slip_page = hr_client.get(f"/payroll/slip/{slip['id']}").text
    assert "btn btn-primary" in slip_page and "Download PDF" in slip_page
    assert "desktop-only" in slip_page


def test_all_payslips_hub_and_verification(hr_client: TestClient, storage, staff):
    tpl_svc.save_numbering_settings(storage, fmt="FIS-{SEQ:4}", next_seq=508, actor="hr")
    hr_client.post(
        "/payroll/generate",
        data={"_csrf": csrf_of(hr_client, "/payroll"), "period": "2026-10"},
        follow_redirects=False,
    )
    slips = payroll.list_slips(storage, "2026-10")
    slip_no = slips[0]["payslip_number"]

    # Hub search & filter
    hub_resp = hr_client.get(f"/payslips?tab=list&q={slip_no}")
    assert hub_resp.status_code == 200
    assert slip_no in hub_resp.text

    # Draft verification
    ver_draft = hr_client.get(f"/verify-payslip?number={slip_no}")
    assert ver_draft.status_code == 200
    assert "Draft" in ver_draft.text
    assert slips[0]["name"] in ver_draft.text

    # Finalize and verify publicly (anonymous client)
    payroll.set_run_status(storage, "2026-10", "finalized", actor="hr")
    anon = TestClient(hr_client.app)
    ver_valid = anon.get(f"/verify-payslip?number={slip_no}")
    assert ver_valid.status_code == 200
    assert "Valid" in ver_valid.text and "finalised" in ver_valid.text
    assert slips[0]["name"] in ver_valid.text
    # Must not leak salary figures on verification page
    assert "60,000" not in ver_valid.text

    # Unknown payslip number
    ver_bad = anon.get("/verify-payslip?number=DOES-NOT-EXIST-999")
    assert ver_bad.status_code == 200
    assert "Not Found" in ver_bad.text

    # Employees page has Verify Payslip quick search button & modal
    emp_page = hr_client.get("/employees").text
    assert "Verify payslip" in emp_page and "verifyPayslipModal" in emp_page


def test_wide_logo_pdf_renders_cleanly(tmp_path):
    from PIL import Image

    logo_file = tmp_path / "wide_logo.png"
    Image.new("RGBA", (360, 100), (153, 27, 27, 255)).save(logo_file)

    doc = pdf.payslip_document(
        {
            "id": 99,
            "payslip_number": "FIS-2026-0099",
            "employee_code": "EMP099",
            "employee_name": "Wide Logo User",
            "department": "Engineering",
            "designation": "Developer",
            "joined_on": "2024-01-01",
            "period": "2026-11",
            "basis_days": 30,
            "present_days": 30,
            "paid_leave_days": 0,
            "lop_days": 0,
            "monthly_gross": 50000,
            "earned_gross": 50000,
            "net_pay": 48000,
            "status": "finalized",
        },
        org_name="Fakhri IT Services",
        period_label="November 2026",
        branding={
            "brand": "#991b1b",
            "subtitle": "Salary slip",
            "show_logo": True,
            "show_org_name": False,
            "logo_path": str(logo_file),
            "logo_url": "/payslips/logo/wide_logo.png",
        },
    )
    rendered = pdf.render_document_pdf(doc)
    assert rendered.startswith(b"%PDF")
    assert len(rendered) > 1500
