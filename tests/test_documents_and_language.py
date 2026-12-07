"""Documents look the same on screen, in print and as PDF; the app speaks Indian English.

- Payslip / F&F: the HTML page and the PDF are drawn from one document dict.
- Letters: a re-downloaded letter keeps its original reference and date.
- Amounts use Indian grouping (₹1,23,456) and words (Rupees ... only).
- No Hindi or Hinglish wording in the UI; stored codes show as Indian English labels.
- Incomplete forms send the user back with a message instead of raw JSON.
"""

from __future__ import annotations

import html
import re
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app import numfmt, pdf
from app.deps import money, status_label
from app.services import exits, letters, orgtime, payroll
from tests.helpers import csrf_of
from tests.conftest import flash_of

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"


def _generate(hr_client: TestClient, period: str = "2026-10") -> dict:
    hr_client.post("/payroll/generate", data={"_csrf": csrf_of(hr_client, "/payroll"), "period": period})
    return payroll.list_slips(hr_client.app.state.storage, period)[0]


# ------------------------------------------------------------------ numbers
def test_indian_grouping_and_words():
    assert numfmt.inr(1234567.5) == "₹12,34,567.50"
    assert numfmt.inr(100000) == "₹1,00,000"
    assert numfmt.inr(50000, paise="always") == "₹50,000.00"
    assert money(-250000) == "-₹2,50,000"
    assert numfmt.in_words(123456.5) == ("Rupees One Lakh Twenty Three Thousand Four Hundred Fifty Six "
                                         "and Fifty Paise only")
    assert numfmt.in_words(25000000) == "Rupees Two Crore Fifty Lakh only"


# ----------------------------------------------------------------- payslips
def test_payslip_page_and_pdf_come_from_the_same_document(hr_client: TestClient, storage, staff):
    slip = payroll.get_slip(storage, _generate(hr_client)["id"])
    page = html.unescape(hr_client.get(f"/payroll/slip/{slip['id']}").text)
    doc = pdf.payslip_document(slip, org_name=storage.get_setting("org_name", "Fakhri IT Services"),
                               period_label=orgtime.month_label(slip["period"]), storage=storage,
                               run_status="draft")
    for row in doc["left_rows"] + doc["right_rows"]:
        assert row["label"] in page and row["amount_text"] in page
    for label, value in doc["fields_left"] + doc["fields_right"]:
        assert label in page and str(value) in page
    assert doc["net_amount_text"] in page and doc["net_words"] in page and "Draft – not final" in page
    assert 'data-print' in page and "@page { size: A4; margin: 0; }" in page

    download = hr_client.get(f"/payroll/slip/{slip['id']}.pdf")
    assert download.status_code == 200 and download.content.startswith(b"%PDF")
    assert pdf.UNICODE_PDF  # ₹ is printed, not "Rs"


def test_payslip_branding_applies_to_page_pdf_and_preview(hr_client: TestClient, storage, staff):
    storage.set_setting("payslip_subtitle", "Monthly pay statement")
    storage.set_setting("payslip_brand_color", "#123456")
    storage.set_setting("payslip_show_bank", "0")
    slip = _generate(hr_client)
    page = hr_client.get(f"/payroll/slip/{slip['id']}").text
    assert "Monthly pay statement" in page and "--doc-brand: #123456" in page and "Bank account" not in page

    preview = hr_client.get("/letters/templates/payslip/preview?subtitle=Draft+look&brand_color=%23abcdef"
                            "&show_bank=1&show_attendance=0")
    assert preview.status_code == 200
    assert "Draft look" in preview.text and "#abcdef" in preview.text and "Payable days" not in preview.text
    assert hr_client.get("/letters/templates/payslip/preview.pdf").content.startswith(b"%PDF")
    assert 'id="payslipPreviewFrame"' in hr_client.get("/letters/templates?tab=payslip").text


def test_emailed_and_zipped_payslips_use_the_branding(hr_client: TestClient, storage, settings, staff, monkeypatch):
    import json as _json

    from app import notify

    storage.set_setting("org_name", "Fakhri Sample Pvt Ltd")
    slip = _generate(hr_client)
    seen = []
    real = pdf.payslip_document

    def spy(*args, **kwargs):
        doc = real(*args, **kwargs)
        seen.append(doc)
        return doc

    monkeypatch.setattr(pdf, "payslip_document", spy)
    attachments = notify._attachments_for(storage, settings, {"meta": _json.dumps({"slip_id": slip["id"]})})
    assert attachments and attachments[0][1].startswith(b"%PDF")
    assert payroll.export_payslips_zip(storage, settings, "2026-10")[:2] == b"PK"
    assert seen and all(doc["org_name"] == "Fakhri Sample Pvt Ltd" for doc in seen)


def test_employee_payslip_buttons_point_to_their_own_pdf(ess_client: TestClient, storage, staff, ess_credentials):
    period = "2026-10"
    payroll.generate_run(storage, ess_client.app.state.settings, period, actor="hr")
    payroll.set_run_status(storage, period, "finalized", actor="hr")
    slip = next(s for s in payroll.list_slips(storage, period) if s["employee_id"] == ess_credentials["employee"]["id"])
    page = ess_client.get(f"/me/payslips/{slip['id']}").text
    assert f'href="/me/payslips/{slip["id"]}.pdf"' in page and 'href="/me/payslips"' in page
    assert ess_client.get(f"/me/payslips/{slip['id']}.pdf").content.startswith(b"%PDF")


# ---------------------------------------------------------------------- F&F
def test_fnf_statement_has_matching_pdf_download(hr_client: TestClient, storage, settings, staff):
    today = orgtime.today(settings)
    row = exits.record_exit(storage, settings, employee_id=staff[0]["id"], exit_type="termination",
                            resignation_date=today.isoformat(), last_working_day=today.isoformat(), actor="hr")
    page = html.unescape(hr_client.get(f"/exits/{row['id']}/statement").text)
    assert f'href="/exits/{row["id"]}/statement.pdf"' in page and "Rupees" in page
    fnf = exits.compute_fnf(storage, settings, exits.get(storage, row["id"]))
    doc = pdf.fnf_document(fnf, org_name="x", ref=f"FNF-{row['id']}")
    assert doc["net_amount_text"] in page and doc["net_label"] in page
    download = hr_client.get(f"/exits/{row['id']}/statement.pdf")
    assert download.status_code == 200 and download.content.startswith(b"%PDF")
    assert "full-and-final-" in download.headers["content-disposition"]


# ------------------------------------------------------------------ letters
def test_redownloaded_letter_keeps_reference_and_date(storage):
    letter_id = letters.record_generated_letter(
        storage, employee_id=None, candidate_name="Neha Gupta", template_slug="offer", title="Offer",
        subject="Offer", body_text="Dear Neha,\n\n- Salary: ₹40,000", pdf_filename="x.pdf", created_by="hr",
        ref_no="FITS/HR/OFFER/2026/CAND-NEHA_GUPTA", letter_date="30 Nov 2026")
    row = letters.get_generated_letter(storage, letter_id)
    assert row["ref_no"] == "FITS/HR/OFFER/2026/CAND-NEHA_GUPTA" and row["letter_date"] == "30 Nov 2026"
    assert letters.stored_letter_pdf(storage, row, "Fakhri").startswith(b"%PDF")
    # an older letter without stored values gets a readable date, not 2026-11-30
    storage.execute("UPDATE generated_letters SET ref_no = NULL, letter_date = NULL WHERE id = ?", (letter_id,))
    assert letters.stored_letter_pdf(storage, letters.get_generated_letter(storage, letter_id), "F").startswith(b"%PDF")


def test_letter_templates_use_indian_english(storage):
    storage.execute("UPDATE letter_templates SET body_text = 'Kindly note the terms summarized below. "
                    "Authorized Signatory. Rs {{monthly_gross}}' WHERE slug = 'offer'")
    storage._seed_letter_templates()
    body = letters.get_template(storage, "offer")["body_text"]
    assert "summarised" in body and "Authorised" in body and "₹{{monthly_gross}}" in body


# ----------------------------------------------------------------- language
HINGLISH = re.compile(r"\b(kya|karo|karein|karna|nahi|nahin|hain|hai|aap|liye|kaise|daalein|dijiye|"
                      r"jayega|jayenge|rahenge|hisab|mahine|pichhle|sirf|chutti|tankhwah|hinglish)\b", re.I)


def test_no_hindi_or_hinglish_in_templates_or_messages():
    offenders = []
    for path in list(TEMPLATES.glob("*.html")) + list((TEMPLATES.parent).rglob("*.py")):
        if "__pycache__" in str(path):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"[ऀ-ॿ]", line) or HINGLISH.search(line):
                offenders.append(f"{path.name}:{number}: {line.strip()[:80]}")
    assert not offenders, offenders


def test_pages_declare_indian_english_and_british_spellings(hr_client: TestClient):
    page = hr_client.get("/employees/chart").text
    assert '<html lang="en-IN">' in page and "Organisation hierarchy" in page
    assert status_label("finalized") == "Finalised" and status_label("on_hold") == "On hold"


def test_ask_hr_no_longer_advertises_hinglish(hr_client: TestClient):
    assert "Hinglish" not in hr_client.get("/dashboard").text


# ---------------------------------------------------------------- broken UI
def test_incomplete_form_returns_to_the_page_with_a_message(hr_client: TestClient, staff):
    token = csrf_of(hr_client, "/employees/bulk-update")
    response = hr_client.post("/employees/bulk-update", data={"_csrf": token},
                              headers={"referer": "http://testserver/employees/bulk-update"},
                              follow_redirects=False)
    assert response.status_code == 303
    assert (response.headers["location"].startswith("/employees/bulk-update") and "err" in flash_of(response))
    # API callers still get JSON
    api = hr_client.post("/api/ai-hr/query", json={}, headers={"accept": "application/json"})
    assert api.status_code in (400, 403, 422)
