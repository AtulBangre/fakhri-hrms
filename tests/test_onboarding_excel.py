"""Tests for single-sheet Excel onboarding template, parser, logo, and atomic provisioning."""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.config import Settings
from app.main import create_app
from app.platform.bootstrap import bootstrap_saas
from app.platform.master_db import MasterStorage
from app.platform.onboarding_excel import (
    build_onboarding_template_xlsx,
    parse_and_validate_onboarding_xlsx,
)


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), (135, 8, 8, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _replace_template_employees(base_xlsx: bytes, extra_rows_xml: str) -> bytes:
    """Replace sample rows 51-52 in sheet1.xml with custom XML rows for testing."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(base_xlsx), "r") as zin, zipfile.ZipFile(buf, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                text = data.decode("utf-8")
                text = re.sub(r'<row r="51".*?</row>', "", text)
                text = re.sub(r'<row r="52".*?</row>', "", text)
                text = text.replace("</sheetData>", f"{extra_rows_xml}</sheetData>")
                data = text.encode("utf-8")
            zout.writestr(item, data)
    return buf.getvalue()


def test_template_xlsx_has_single_sheet_guide_and_dropdowns():
    raw = build_onboarding_template_xlsx()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = zf.namelist()
        assert "xl/worksheets/sheet1.xml" in names
        assert "xl/worksheets/sheet2.xml" not in names
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        styles_xml = zf.read("xl/styles.xml").decode("utf-8")
        assert "SECTION B" in sheet_xml
        assert "SECTION C" in sheet_xml
        assert "<dataValidations" in sheet_xml
        assert "full_time,part_time,contract,intern" in sheet_xml
        assert "retention_enabled" not in sheet_xml
        assert "retention_percent" not in sheet_xml
        assert "retention_months" not in sheet_xml
        assert '<fills count="8">' in styles_xml

    # Untouched sample rows are skipped when skip_samples=True, parsed when False
    skipped = parse_and_validate_onboarding_xlsx(raw, skip_samples=True)
    assert skipped.skipped_samples == 2
    assert len(skipped.employees) == 0
    assert skipped.settings["currency_symbol"] == "₹"
    assert len(skipped.holidays) == 3

    kept = parse_and_validate_onboarding_xlsx(raw, skip_samples=False)
    assert len(kept.employees) == 2
    assert kept.employees[0]["code"] == "EMP001"


def test_parser_handles_serial_dates_and_rejects_bad_inputs():
    base = build_onboarding_template_xlsx()
    # Serial date 46113 -> 2026-04-01; col I=joined_on, col N=monthly_gross, col AD=create_portal_login, col AE=portal_role
    row_xml = (
        '<row r="51">'
        '<c r="A51" t="inlineStr"><is><t>ACME01</t></is></c>'
        '<c r="B51" t="inlineStr"><is><t>Rohan Das</t></is></c>'
        '<c r="C51" t="inlineStr"><is><t>rohan@acme.in</t></is></c>'
        '<c r="G51" t="inlineStr"><is><t>full_time</t></is></c>'
        '<c r="H51" t="inlineStr"><is><t>active</t></is></c>'
        '<c r="I51"><v>46113</v></c>'
        '<c r="N51"><v>52000</v></c>'
        '<c r="S51" t="inlineStr"><is><t>abcde1234f</t></is></c>'
        '<c r="AD51" t="inlineStr"><is><t>yes</t></is></c>'
        '<c r="AE51" t="inlineStr"><is><t>manager</t></is></c>'
        "</row>"
    )
    custom_xlsx = _replace_template_employees(base, row_xml)
    parsed = parse_and_validate_onboarding_xlsx(custom_xlsx, skip_samples=True)
    assert len(parsed.employees) == 1
    assert parsed.employees[0]["joined_on"] == "2026-04-01"
    assert parsed.employees[0]["monthly_gross"] == 52000.0
    assert parsed.employees[0]["pan"] == "ABCDE1234F"
    assert parsed.employees[0]["portal_role"] == "staff"
    assert parsed.settings["week_off_days"] == "6"
    assert len(parsed.shifts) == 1

    with pytest.raises(ValueError, match="Invalid .xlsx"):
        parse_and_validate_onboarding_xlsx(b"not-a-zip")

    # XML DOCTYPE guard
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b'<!DOCTYPE foo><worksheet/>')
    with pytest.raises(ValueError, match="Unsafe XML"):
        parse_and_validate_onboarding_xlsx(bad_buf.getvalue())


def _make_platform_client(tmp_path: Path) -> tuple[TestClient, Settings]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    bootstrap_saas(
        data_dir,
        admin_email="owner@fakhri.test",
        admin_password="SuperSecretPassword123!",
    )
    settings = Settings(
        data_dir=data_dir,
        saas_mode=True,
        platform_host="platform.localhost",
        base_domain="localhost",
        secret_key="test-secret-key-for-onboarding-suite",
        secure_cookies=False,
    )
    app = create_app(settings)
    with TestClient(app, base_url="http://platform.localhost") as client:
        r = client.post(
            "/login",
            data={"email": "owner@fakhri.test", "password": "SuperSecretPassword123!"},
            follow_redirects=False,
        )
        assert r.status_code == 303, r.text
        yield client, settings


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


def test_e2e_provision_with_logo_excel_and_rollback(tmp_path: Path):
    gen = _make_platform_client(tmp_path)
    client, settings = next(gen)

    # 1. Download template endpoint
    tpl_resp = client.get("/tenants/onboarding-template.xlsx")
    assert tpl_resp.status_code == 200
    assert "spreadsheetml" in tpl_resp.headers["content-type"]

    # 2. Extract CSRF from /tenants
    page = client.get("/tenants?new=1")
    assert page.status_code == 200
    assert "Download Sample Excel (.xlsx)" in page.text
    csrf = _extract_csrf(page.text)

    master = MasterStorage(settings.data_dir / "master.db")
    starter = master.query_one("SELECT id, max_employees FROM plans WHERE slug = 'starter'")
    assert starter is not None
    master.close()

    # 2b. Test /tenants/onboarding-preview endpoint with mixed valid + error rows
    mixed_xml = (
        '<row r="51">'
        '<c r="A51" t="inlineStr"><is><t>OK01</t></is></c>'
        '<c r="B51" t="inlineStr"><is><t>Valid Emp</t></is></c>'
        '<c r="C51" t="inlineStr"><is><t>valid@acme.test</t></is></c>'
        "</row>"
        '<row r="52">'
        '<c r="A52" t="inlineStr"><is><t>BAD01</t></is></c>'
        '<c r="B52" t="inlineStr"><is><t></t></is></c>'
        '<c r="C52" t="inlineStr"><is><t>bad-email</t></is></c>'
        "</row>"
    )
    mixed_xlsx = _replace_template_employees(tpl_resp.content, mixed_xml)
    prev_resp = client.post(
        "/tenants/onboarding-preview",
        data={"_csrf": csrf, "plan_id": str(starter["id"]), "skip_sample_rows": "1"},
        files={"onboarding_excel": ("mixed.xlsx", mixed_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert prev_resp.status_code == 200
    pj = prev_resp.json()
    assert pj["ok"] is True
    assert len(pj["valid_rows"]) == 1
    assert len(pj["error_rows"]) >= 2

    # 3. Provision with custom Excel + PNG Logo (including manager_code linking)
    row_xml = (
        '<row r="51">'
        '<c r="A51" t="inlineStr"><is><t>ACME01</t></is></c>'
        '<c r="B51" t="inlineStr"><is><t>=CMD|A1</t></is></c>'
        '<c r="C51" t="inlineStr"><is><t>emp1@acme.test</t></is></c>'
        '<c r="L51" t="inlineStr"><is><t>General Shift</t></is></c>'
        '<c r="M51" t="inlineStr"><is><t>ACME02</t></is></c>'
        '<c r="AD51" t="inlineStr"><is><t>yes</t></is></c>'
        '<c r="AE51" t="inlineStr"><is><t>employee</t></is></c>'
        "</row>"
        '<row r="52">'
        '<c r="A52" t="inlineStr"><is><t>ACME02</t></is></c>'
        '<c r="B52" t="inlineStr"><is><t>Lead Manager</t></is></c>'
        '<c r="C52" t="inlineStr"><is><t>mgr@acme.test</t></is></c>'
        '<c r="AD52" t="inlineStr"><is><t>yes</t></is></c>'
        '<c r="AE52" t="inlineStr"><is><t>staff</t></is></c>'
        "</row>"
    )
    custom_xlsx = _replace_template_employees(tpl_resp.content, row_xml)
    resp = client.post(
        "/tenants",
        data={
            "_csrf": csrf,
            "org_name": "Acme Corp",
            "slug": "acme-corp",
            "plan_id": str(starter["id"]),
            "tenant_status": "active",
            "admin_name": "Acme Admin",
            "admin_email": "hr@acme.test",
            "org_tagline": "Acme People",
            "week_off_days": "5,6",
            "skip_sample_rows": "1",
        },
        files={
            "org_logo": ("logo.png", _make_png_bytes(), "image/png"),
            "onboarding_excel": ("setup.xlsx", custom_xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/tenants/acme-corp" in resp.headers["location"]

    # Verify logo saved, employee inserted, and one-time CSV credentials download neutralized
    tenant_dir = settings.data_dir / "tenants" / "acme-corp"
    assert (tenant_dir / "uploads" / "branding" / "org_logo.png").is_file()

    detail = client.get("/tenants/acme-corp")
    assert detail.status_code == 200
    assert "Download Credentials CSV" in detail.text
    tok_m = re.search(r"onboard-credentials\.csv\?tok=([^\"&]+)", detail.text)
    assert tok_m
    csv_resp = client.get(f"/tenants/acme-corp/onboard-credentials.csv?tok={tok_m.group(1)}")
    assert csv_resp.status_code == 200
    assert "'=CMD|A1" in csv_resp.text  # CSV formula injection neutralized

    # 4. Fail-fast / rollback check with invalid Excel -> no orphan folder left behind
    bad_resp = client.post(
        "/tenants",
        data={
            "_csrf": csrf,
            "org_name": "Broken Org",
            "slug": "broken-org",
            "plan_id": str(starter["id"]),
            "tenant_status": "trial",
            "admin_name": "Broken Admin",
            "admin_email": "hr@broken.test",
        },
        files={"onboarding_excel": ("bad.xlsx", b"corrupt", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert bad_resp.status_code == 303
    assert "err=" in bad_resp.headers["location"]  # platform portal keeps messages in the URL
    assert not (settings.data_dir / "tenants" / "broken-org").exists()

    # 5. Missing onboarding Excel is rejected (mandatory upload)
    missing_resp = client.post(
        "/tenants",
        data={
            "_csrf": csrf,
            "org_name": "Missing Excel Org",
            "slug": "missing-excel-org",
            "plan_id": str(starter["id"]),
            "tenant_status": "trial",
            "admin_name": "No Excel",
            "admin_email": "hr@noexcel.test",
        },
        follow_redirects=False,
    )
    assert missing_resp.status_code == 303
    assert "err=" in missing_resp.headers["location"]
    assert not (settings.data_dir / "tenants" / "missing-excel-org").exists()
