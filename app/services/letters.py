"""HR Letter generation and templates: Offer, Appointment, Increment, Relieving."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from fpdf import FPDF

from ..config import Settings
from ..db import Storage, utcnow_iso
from ..pdf import BULLET, UnicodeFontsMixin, _text
from .. import numfmt
from . import employees as employees_service
from . import orgtime

# Official Brand Palette
MAROON = (0x87, 0x08, 0x08)
INK = (0x14, 0x14, 0x14)
MUTED = (0x55, 0x55, 0x55)
LIGHT_BG = (0xFD, 0xF2, 0xF2)
BORDER = (0xD8, 0xD3, 0xD0)


STANDARD_SLUGS = {"offer", "appointment", "increment", "relieving"}


def list_templates(storage: Storage) -> list[dict[str, Any]]:
    return storage.query("SELECT * FROM letter_templates ORDER BY id ASC")


def get_template(storage: Storage, slug: str) -> dict[str, Any] | None:
    return storage.query_one("SELECT * FROM letter_templates WHERE slug = ?", (slug,))


def update_template(storage: Storage, slug: str, title: str, subject: str, body_text: str) -> None:
    storage.execute(
        "UPDATE letter_templates SET title = ?, subject = ?, body_text = ?, updated_at = ? WHERE slug = ?",
        (title.strip(), subject.strip(), body_text.strip(), utcnow_iso(), slug),
    )


def create_template(storage: Storage, slug: str, title: str, subject: str, body_text: str) -> None:
    clean_slug = re.sub(r"[^a-z0-9_-]", "", slug.lower().strip().replace(" ", "_"))
    if not clean_slug:
        raise ValueError("Invalid template slug.")
    existing = get_template(storage, clean_slug)
    if existing:
        raise ValueError(f"Template with slug '{clean_slug}' already exists.")
    storage.execute(
        "INSERT INTO letter_templates (slug, title, subject, body_text, updated_at) VALUES (?, ?, ?, ?, ?)",
        (clean_slug, title.strip(), subject.strip(), body_text.strip(), utcnow_iso()),
    )


def delete_template(storage: Storage, slug: str) -> bool:
    if slug in STANDARD_SLUGS:
        return False
    storage.execute("DELETE FROM letter_templates WHERE slug = ?", (slug,))
    return True


def list_generated_letters(storage: Storage, employee_id: int | None = None, limit: int = 100,
                           departments: list[str] | None = None) -> list[dict[str, Any]]:
    """Newest first. ``departments`` limits the list to employees of those departments, which
    leaves out candidate letters: a candidate belongs to no department yet."""
    if departments and not employee_id:
        from .employees import department_clause

        dept_sql, params = department_clause(departments)
        return storage.query(
            "SELECT g.*, e.name AS employee_name, e.code AS employee_code FROM generated_letters g "
            f"JOIN employees e ON e.id = g.employee_id WHERE {dept_sql} ORDER BY g.id DESC LIMIT ?",
            (*params, limit),
        )
    if employee_id:
        return storage.query(
            "SELECT g.*, COALESCE(e.name, g.candidate_name, 'Candidate') AS employee_name, "
            "COALESCE(e.code, 'PROSPECT') AS employee_code "
            "FROM generated_letters g LEFT JOIN employees e ON e.id = g.employee_id "
            "WHERE g.employee_id = ? ORDER BY g.id DESC LIMIT ?",
            (employee_id, limit),
        )
    return storage.query(
        "SELECT g.*, COALESCE(e.name, g.candidate_name, 'Candidate') AS employee_name, "
        "COALESCE(e.code, 'PROSPECT') AS employee_code "
        "FROM generated_letters g LEFT JOIN employees e ON e.id = g.employee_id "
        "ORDER BY g.id DESC LIMIT ?",
        (limit,),
    )


def record_generated_letter(
    storage: Storage,
    *,
    employee_id: int | None = None,
    candidate_name: str | None = None,
    candidate_email: str | None = None,
    candidate_phone: str | None = None,
    candidate_data_json: str | None = None,
    template_slug: str,
    title: str,
    subject: str = "",
    body_text: str = "",
    pdf_filename: str,
    created_by: str,
    ref_no: str | None = None,
    letter_date: str | None = None,
) -> int:
    cursor = storage.execute(
        "INSERT INTO generated_letters (employee_id, candidate_name, candidate_email, candidate_phone, candidate_data_json, template_slug, title, subject, body_text, pdf_filename, created_by, created_at, ref_no, letter_date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (employee_id, candidate_name, candidate_email, candidate_phone, candidate_data_json, template_slug, title, subject, body_text, pdf_filename, created_by, utcnow_iso(), ref_no, letter_date),
    )
    return int(cursor.lastrowid)


def stored_letter_pdf(storage: Storage, letter: dict[str, Any], org_name: str) -> bytes:
    """Re-create a generated letter exactly as it was first issued (same reference and date).

    Letters issued before ``ref_no``/``letter_date`` were stored get the same reference
    pattern and a date formatted like the original (``30 Nov 2026``), not an ISO date.
    """
    ref_no = letter.get("ref_no")
    letter_date = letter.get("letter_date")
    created = (letter.get("created_at") or "")[:10]
    if not ref_no:
        slug = (letter.get("template_slug") or "letter").upper()
        year = created[:4] or str(date.today().year)
        ref_no = f"FITS/HR/{slug}/{year}/{letter.get('employee_code') or 'CAND'}"
    if not letter_date:
        try:
            letter_date = date.fromisoformat(created).strftime("%d %b %Y")
        except ValueError:
            letter_date = date.today().strftime("%d %b %Y")
    return render_letter_pdf(
        org_name=org_name,
        ref_no=ref_no,
        letter_date=letter_date,
        subject=letter.get("subject") or "",
        body_text=letter.get("body_text") or "",
    )


def get_generated_letter(storage: Storage, letter_id: int) -> dict[str, Any] | None:
    return storage.query_one(
        "SELECT g.*, COALESCE(e.name, g.candidate_name, 'Candidate') AS employee_name, "
        "COALESCE(e.code, 'PROSPECT') AS employee_code, "
        "COALESCE(e.email, g.candidate_email) AS employee_email "
        "FROM generated_letters g LEFT JOIN employees e ON e.id = g.employee_id "
        "WHERE g.id = ?",
        (letter_id,),
    )


def build_candidate_context(
    storage: Storage,
    *,
    candidate_name: str,
    designation: str = "Associate",
    department: str = "General",
    monthly_gross: float = 0.0,
    joined_on: str | None = None,
    probation_months: str = "3",
    notice_period: str = "30",
    custom_data: dict[str, Any] | None = None,
) -> dict[str, str]:
    settings = storage.settings
    org_name = storage.get_setting("org_name", settings.org_name) or "Fakhri IT Services"
    annual = monthly_gross * 12
    today_formatted = orgtime.today(settings).strftime("%d %b %Y")
    proposed_joining = joined_on or today_formatted

    ctx: dict[str, str] = {
        "company_name": org_name,
        "employee_name": candidate_name.strip(),
        "employee_code": "PROSPECT",
        "designation": designation.strip() or "Associate",
        "department": department.strip() or "General",
        "joined_on": proposed_joining,
        "monthly_gross": f"{numfmt.group(monthly_gross, 2)}",
        "annual_ctc": f"{numfmt.group(annual, 2)}",
        "relieving_date": today_formatted,
        "effective_date": today_formatted,
        "today": today_formatted,
        "probation_months": str(probation_months),
        "notice_period": str(notice_period),
        "email": "",
        "phone": "",
        "pan": "",
        "uan": "",
        "bank_name": "",
        "bank_account": "",
        "ifsc": "",
    }
    if custom_data:
        for k, v in custom_data.items():
            if v is not None and str(v).strip():
                ctx[k] = str(v).strip()
    return ctx


def build_employee_context(storage: Storage, employee_id: int, custom_data: dict[str, Any] | None = None) -> dict[str, str]:
    emp = employees_service.require_employee(storage, employee_id)
    settings = storage.settings
    org_name = storage.get_setting("org_name", settings.org_name) or "Fakhri IT Services"
    gross = float(emp.get("monthly_gross") or 0)
    annual = gross * 12
    today_formatted = orgtime.today(settings).strftime("%d %b %Y")

    ctx: dict[str, str] = {
        "company_name": org_name,
        "employee_name": emp.get("name") or "",
        "employee_code": emp.get("code") or "",
        "designation": emp.get("designation") or "Associate",
        "department": emp.get("department") or "General",
        "joined_on": emp.get("joined_on") or today_formatted,
        "monthly_gross": f"{numfmt.group(gross, 2)}",
        "annual_ctc": f"{numfmt.group(annual, 2)}",
        "relieving_date": today_formatted,
        "effective_date": today_formatted,
        "today": today_formatted,
        "probation_months": "3",
        "notice_period": storage.get_setting("notice_period_days", "30"),
        "email": emp.get("email") or "",
        "phone": emp.get("phone") or "",
        "pan": emp.get("pan") or "",
        "uan": emp.get("uan") or "",
        "bank_name": emp.get("bank_name") or "",
        "bank_account": emp.get("account_number") or emp.get("bank_account") or "",
        "ifsc": emp.get("ifsc") or emp.get("bank_ifsc") or "",
    }
    if custom_data:
        for k, v in custom_data.items():
            if v is not None and str(v).strip():
                ctx[k] = str(v).strip()
    return ctx


def render_tokens(text: str, context: dict[str, str]) -> str:
    rendered = text
    for key, val in context.items():
        pattern = re.compile(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", re.IGNORECASE)
        rendered = pattern.sub(val, rendered)
    return rendered


class LetterPDF(UnicodeFontsMixin, FPDF):
    def __init__(self, org_name: str) -> None:
        super().__init__(orientation="P", unit="mm", format="A4")
        self._setup_unicode_fonts()
        self.org_name = org_name
        self.set_auto_page_break(auto=True, margin=20)

    def header(self) -> None:
        # Top Maroon accent bar
        self.set_fill_color(*MAROON)
        self.rect(0, 0, 210, 6, "F")

        # Company Header
        self.set_xy(18, 14)
        self.set_font("Helvetica", "B", 18)
        self.set_text_color(*MAROON)
        self.cell(174, 8, self.org_name, ln=True)

        self.set_xy(18, 22)
        self.set_font("Helvetica", "", 9)
        self.set_text_color(*MUTED)
        self.cell(174, 4, "Official Human Resources Communication", ln=True)

        self.set_draw_color(*BORDER)
        self.set_line_width(0.4)
        self.line(18, 29, 192, 29)
        self.ln(8)

    def footer(self) -> None:
        self.set_y(-18)
        self.set_draw_color(*BORDER)
        self.set_line_width(0.3)
        self.line(18, self.get_y(), 192, self.get_y())

        self.set_y(-14)
        self.set_font("Helvetica", "", 8)
        self.set_text_color(*MUTED)
        self.cell(100, 6, f"{self.org_name} - Strictly Private & Confidential", align="L")
        self.cell(74, 6, f"Page {self.page_no()}", align="R")


def render_letter_pdf(
    *,
    org_name: str,
    ref_no: str,
    letter_date: str,
    subject: str,
    body_text: str,
) -> bytes:
    # B8: Sanitize unicode characters (₹, —, curly quotes, Hindi) for core Latin font
    org_name = _text(org_name)
    ref_no = _text(ref_no)
    letter_date = _text(letter_date)
    subject = _text(subject)
    body_text = _text(body_text)

    pdf = LetterPDF(org_name=org_name)
    pdf.add_page()
    pdf.set_left_margin(18)
    pdf.set_right_margin(18)

    # Date and Ref No Block
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(*INK)
    pdf.cell(100, 6, f"Ref: {ref_no}", align="L")
    pdf.cell(74, 6, f"Date: {letter_date}", align="R", ln=True)
    pdf.ln(4)

    # Subject
    if subject:
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(*MAROON)
        pdf.multi_cell(174, 6, f"Subject: {subject}")
        pdf.ln(3)

    # Body paragraphs
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(*INK)

    paragraphs = body_text.replace("\r\n", "\n").split("\n\n")
    for para in paragraphs:
        cleaned = para.strip()
        if not cleaned:
            continue
        # Check if line-broken list
        lines = cleaned.split("\n")
        if len(lines) > 1 and any(l.strip().startswith(("-", "*", "1.", "2.", "3.", "4.", "5.", "6.")) for l in lines):
            for line in lines:
                l_strip = line.strip()
                if l_strip.startswith(("-", "*")):
                    pdf.set_x(24)
                    pdf.multi_cell(168, 5.5, BULLET + " " + l_strip[1:].strip())
                elif re.match(r"^\d+\.", l_strip):
                    pdf.set_x(24)
                    pdf.multi_cell(168, 5.5, l_strip)
                else:
                    pdf.multi_cell(174, 5.5, line)
            pdf.ln(3)
        else:
            pdf.multi_cell(174, 5.5, cleaned)
            pdf.ln(3)

    return bytes(pdf.output())

