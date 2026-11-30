"""Payslip and full-and-final statement documents.

Each document is built **once** as a plain dict (``payslip_document`` / ``fnf_document``)
and then drawn twice from that same dict:

* ``render_document_pdf`` draws it with fpdf2 for **Download PDF** and email attachments;
* ``templates/_document.html`` draws it as HTML for the on-screen view and **Print**.

Both use the same labels, rows, amounts (pre-formatted strings), colours, sizes (mm/pt)
and the same Noto Sans typeface (``app/static/fonts``), so a printed payslip and a
downloaded one look the same. If the font files are missing, PDFs fall back to the
built-in Helvetica (``₹`` becomes ``Rs``) instead of failing.
"""

from __future__ import annotations

from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from fpdf import FPDF

from . import numfmt
from .config import Settings

#: the brand maroon (#870808), as an RGB tuple
MAROON = (0x87, 0x08, 0x08)
INK = (0x14, 0x14, 0x14)
MUTED = (0x6B, 0x6B, 0x6B)
BORDER = (0xD8, 0xD3, 0xD0)
TINT = (0xFD, 0xF2, 0xF2)
DEFAULT_BRAND = "#870808"
DEFAULT_PAYSLIP_SUBTITLE = "Salary slip (computer-generated)"

FONT_DIR = Path(__file__).resolve().parent / "static" / "fonts"
UNICODE_FONT_FILES = ("NotoSans-Regular.ttf", "NotoSans-Bold.ttf", "NotoSans-Italic.ttf")


def _unicode_pdf_available() -> bool:
    """True when the bundled Noto Sans files are present (they carry ₹, dashes and quotes)."""
    return all((FONT_DIR / name).is_file() for name in UNICODE_FONT_FILES)


UNICODE_PDF = _unicode_pdf_available()
BULLET = "•" if UNICODE_PDF else chr(149)


@lru_cache(maxsize=1)
def _font_charset() -> frozenset[int]:
    try:
        from fontTools.ttLib import TTFont

        return frozenset(TTFont(str(FONT_DIR / "NotoSans-Regular.ttf")).getBestCmap())
    except Exception:  # pragma: no cover - fontTools ships with fpdf2
        return frozenset(range(32, 256))


class UnicodeFontsMixin:
    """Use Noto Sans in place of Helvetica whenever the bundled font files are present."""

    def _setup_unicode_fonts(self) -> None:
        if not UNICODE_PDF:
            return
        self.add_font("NotoSans", "", str(FONT_DIR / "NotoSans-Regular.ttf"))
        self.add_font("NotoSans", "B", str(FONT_DIR / "NotoSans-Bold.ttf"))
        self.add_font("NotoSans", "I", str(FONT_DIR / "NotoSans-Italic.ttf"))

    def set_font(self, family=None, style="", size=0):
        if UNICODE_PDF and family and str(family).lower() in ("helvetica", "arial"):
            family = "NotoSans"
        return super().set_font(family, style, size)


def _text(value: Any) -> str:
    """Text the PDF font can draw: anything it has no glyph for becomes ``?``."""
    text = str(value if value is not None else "")
    if UNICODE_PDF:
        charset = _font_charset()
        return "".join(ch if (ord(ch) in charset or ch in "\n\r\t") else "?" for ch in text)
    for source, target in (("₹", "Rs "), ("–", "-"), ("—", "-"), ("’", "'"), ("‘", "'"),
                           ("“", '"'), ("”", '"'), ("•", chr(149)), ("…", "...")):
        text = text.replace(source, target)
    return text.encode("cp1252", "replace").decode("cp1252")


def _hex_to_rgb(hex_str: str | None, default: tuple[int, int, int] = MAROON) -> tuple[int, int, int]:
    if not hex_str:
        return default
    s = str(hex_str).strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return default


def _clean_hex(hex_str: str | None) -> str:
    r, g, b = _hex_to_rgb(hex_str)
    return f"#{r:02x}{g:02x}{b:02x}"


def doc_date(value: Any) -> str:
    """``2026-11-30`` / ``2026-11-30T10:00:00`` → ``30 Nov 2026`` (Indian day-month-year)."""
    if not value:
        return "—"
    if isinstance(value, (date, datetime)):
        return value.strftime("%d %b %Y")
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return str(value)


def _row(label: str, amount: float, *, note: str = "", minus: bool = False, total: bool = False) -> dict[str, Any]:
    text = numfmt.inr(amount, paise="always")
    return {"label": label, "amount": float(amount or 0), "amount_text": ("− " + text) if minus else text,
            "note": note or "", "total": total}


def _setting(storage: Any, key: str, default: str) -> str:
    if storage is None:
        return default
    value = storage.get_setting(key, default)
    return default if value is None else str(value)


def payslip_branding(storage: Any = None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """The payslip look set under Letters → Payslip format (``overrides`` drive the live preview)."""
    brand = {
        "subtitle": _setting(storage, "payslip_subtitle", "") or DEFAULT_PAYSLIP_SUBTITLE,
        "brand": _setting(storage, "payslip_brand_color", "") or DEFAULT_BRAND,
        "footer_note": _setting(storage, "payslip_footer_note", ""),
        "show_bank": _setting(storage, "payslip_show_bank", "1") != "0",
        "show_attendance": _setting(storage, "payslip_show_attendance", "1") != "0",
    }
    for key, value in (overrides or {}).items():
        if value is not None and key in brand:
            brand[key] = value
    brand["brand"] = _clean_hex(brand["brand"])
    return brand


def payslip_document(
    slip: dict[str, Any],
    *,
    org_name: str,
    period_label: str,
    storage: Any = None,
    run_status: str | None = None,
    branding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Everything a payslip shows, in display order, with amounts already formatted."""
    look = branding or payslip_branding(storage)
    num = numfmt.number

    left = [
        ("Name", slip.get("name") or "—"),
        ("Employee code", slip.get("code") or "—"),
        ("Department", slip.get("department") or "—"),
        ("Designation", slip.get("designation") or "—"),
    ]
    account = str(slip.get("account_number") or slip.get("bank_account") or "").strip()
    if look["show_bank"] and account:
        masked = ("XXXX" + account[-4:]) if len(account) > 4 else account
        left.append(("Bank account", f"{slip.get('bank_name') or 'Bank'} · {masked}"))
        if slip.get("ifsc"):
            left.append(("IFSC", slip["ifsc"]))
    right = [("Date of joining", doc_date(slip.get("joined_on")))]
    if look["show_attendance"]:
        right += [
            ("Payable days", f"{num(slip.get('present_days'))} present + {num(slip.get('paid_leave_days'))} paid leave"),
            ("Loss of pay days", num(slip.get("lop_days"))),
            ("Days in month", num(slip.get("basis_days"))),
        ]
    right.append(("Per day rate", numfmt.inr(slip.get("per_day_rate"), paise="always")))

    monthly = float(slip.get("monthly_gross") or 0)
    earned = float(slip.get("earned_gross") or 0)
    gap = max(0.0, monthly - earned)
    lop_amount = min(gap, float(slip.get("lop_days") or 0) * float(slip.get("per_day_rate") or 0))
    bonus = float(slip.get("bonus") or 0)
    arrears = float(slip.get("arrears") or 0)
    reimbursement = float(slip.get("reimbursement") or 0)

    earnings = [_row("Monthly gross", monthly)]
    if gap - lop_amount > 0.5:
        earnings.append(_row("Not employed (joined or left mid-month)", gap - lop_amount, minus=True))
    earnings.append(_row(f"Loss of pay ({num(slip.get('lop_days'))} days)", lop_amount, minus=True))
    earnings.append(_row("Earned gross", earned, total=True))
    earnings.append(_row("Bonus / incentive", bonus, note=slip.get("bonus_note") or ""))
    if arrears:
        earnings.append(_row("Salary arrears", arrears, note=slip.get("arrears_note") or ""))
    if reimbursement:
        earnings.append(_row("Expense reimbursement", reimbursement))
    earnings.append(_row("Total earnings", earned + bonus + arrears + reimbursement, total=True))

    deductions = [
        _row("Provident fund (PF)", float(slip.get("pf") or 0)),
        _row("Employees' State Insurance (ESI)", float(slip.get("esi") or 0)),
        _row("Professional tax", float(slip.get("professional_tax") or 0)),
    ]
    if float(slip.get("tds") or 0) > 0:
        deductions.append(_row("Income tax (TDS)", float(slip["tds"]), note=slip.get("tds_note") or ""))
    if float(slip.get("late_fine") or 0) > 0:
        deductions.append(_row("Late arrival fines", float(slip["late_fine"])))
    deductions.append(_row("Salary advance recovered", float(slip.get("advance") or 0),
                           note=slip.get("advance_note") or ""))
    if float(slip.get("retention_amount") or 0) > 0:
        month = slip.get("retention_month_num")
        deductions.append(_row("Salary retention fund" + (f" (month {month})" if month else ""),
                               float(slip["retention_amount"]),
                               note="Refundable at full and final settlement"))
    deductions.append(_row("Other deductions", float(slip.get("other_deduction") or 0),
                           note=slip.get("other_deduction_note") or ""))
    deductions.append(_row("Total deductions", float(slip.get("total_deductions") or 0), total=True))

    formula = "Net pay = earned gross + bonus"
    if arrears:
        formula += " + arrears"
    if reimbursement:
        formula += " + reimbursement"
    formula += " − total deductions"
    rounding = float(slip.get("rounding") or 0)
    if abs(rounding) >= 0.005:
        formula += f", rounded to the nearest rupee ({rounding:+.2f})"
    notes = []
    if slip.get("note"):
        notes.append(f"Note: {slip['note']}")
    notes.append(formula + ".")
    if look["show_attendance"] and slip.get("worked_minutes"):
        minutes = int(slip["worked_minutes"])
        notes.append(f"Recorded working time this month: {minutes // 60} h {minutes % 60:02d} min.")

    status = None
    slip_status = slip.get("status")
    if slip_status == "on_hold":
        status = "On hold – not released"
    elif (run_status or slip_status) == "draft":
        status = "Draft – not final"

    net = float(slip.get("net_pay") or 0)
    footer = look["footer_note"].strip() or (
        f"This is a computer-generated payslip from {org_name}. Errors and omissions excepted.")
    return {
        "kind": "payslip",
        "brand": look["brand"],
        "org_name": org_name,
        "subtitle": look["subtitle"],
        "title": f"Payslip for {period_label}",
        "meta": [f"Payslip no. {slip.get('id', '')}", f"Dated {doc_date(slip.get('updated_at') or slip.get('created_at'))}"],
        "status": status,
        "fields_title": "Employee details",
        "fields_left": left,
        "fields_right": right,
        "table_title": "Earnings and deductions",
        "left_head": "Earnings",
        "right_head": "Deductions",
        "left_rows": earnings,
        "right_rows": deductions,
        "net_label": f"Net pay for {period_label}",
        "net_amount_text": numfmt.inr(net, paise="always"),
        "net_words": numfmt.in_words(net),
        "notes": notes,
        "footer": footer,
        "sign_left": "Employee signature",
        "sign_right": f"For {org_name}",
    }


def fnf_document(fnf: dict[str, Any], *, org_name: str, ref: str, status: str | None = None,
                 dated: Any = None) -> dict[str, Any]:
    """The full and final settlement statement, in the same layout as a payslip."""
    employee = fnf.get("employee") or {}
    left = [("Name", employee.get("name") or "—"), ("Employee code", employee.get("code") or "—"),
            ("Designation", employee.get("designation") or "—"), ("PAN", employee.get("pan") or "—")]
    right = [("Date of joining", doc_date(employee.get("joined_on"))),
             ("Resignation / notice", doc_date(fnf.get("resignation_date"))),
             ("Last working day", doc_date(fnf.get("last_working_day"))),
             ("Length of service", f"{numfmt.number(fnf.get('service_years'))} years")]
    earnings = [_row(line["label"], line["amount"], note=line.get("note") or "") for line in fnf.get("earnings") or []]
    earnings.append(_row("Total earnings", fnf.get("total_earnings") or 0, total=True))
    deductions = [_row(line["label"], line["amount"], note=line.get("note") or "") for line in fnf.get("deductions") or []]
    deductions.append(_row("Total deductions", fnf.get("total_deductions") or 0, total=True))
    net = float(fnf.get("net") or 0)
    notes = list(fnf.get("notes") or [])
    if employee.get("account_number"):
        notes.append(f"Payable to {employee.get('bank_name') or 'the bank'} account ending "
                     f"{str(employee['account_number'])[-4:]}"
                     + (f", IFSC {employee['ifsc']}" if employee.get("ifsc") else "") + ".")
    return {
        "kind": "fnf",
        "brand": DEFAULT_BRAND,
        "org_name": org_name,
        "subtitle": "Full and final settlement statement",
        "title": "Full and final settlement",
        "meta": [f"Ref. {ref}", f"Dated {doc_date(dated or fnf.get('computed_at') or date.today())}"],
        "status": None if status in (None, "settled") else "Draft – not settled yet",
        "fields_title": "Employee details",
        "fields_left": left,
        "fields_right": right,
        "table_title": "Earnings and deductions",
        "left_head": "Earnings",
        "right_head": "Deductions",
        "left_rows": earnings,
        "right_rows": deductions,
        "net_label": "Net amount payable to the employee" if net >= 0 else "Net amount recoverable from the employee",
        "net_amount_text": numfmt.inr(abs(net), paise="always"),
        "net_words": numfmt.in_words(abs(net)),
        "notes": notes,
        "footer": f"This statement is computer-generated by {org_name}. Errors and omissions excepted.",
        "sign_left": "Employee signature",
        "sign_right": f"For {org_name}",
    }


# ---------------------------------------------------------------- PDF drawing
# Geometry shared with templates/_document.html (A4, 14 mm margins, two 89 mm columns).
PAGE_W, MARGIN, COL_W, GAP = 210, 14, 89, 4
RIGHT_X = MARGIN + COL_W + GAP


class PayslipPDF(UnicodeFontsMixin, FPDF):
    """A4 document with the organisation's brand bar."""

    def __init__(self, org_name: str, subtitle: str = DEFAULT_PAYSLIP_SUBTITLE,
                 brand_color: tuple[int, int, int] = MAROON, footer_note: str | None = None):
        super().__init__(orientation="P", unit="mm", format="A4")
        self._setup_unicode_fonts()
        self.org_name = org_name
        self.subtitle = subtitle
        self.brand_color = brand_color
        self.footer_note = footer_note
        self.set_auto_page_break(auto=True, margin=16)
        self.set_margins(MARGIN, MARGIN, MARGIN)

    def _fit(self, text: str, width: float) -> str:
        text = _text(text)
        if self.get_string_width(text) <= width - 1:
            return text
        ellipsis = "…" if UNICODE_PDF else "..."
        while text and self.get_string_width(text + ellipsis) > width - 1:
            text = text[:-1]
        return text.rstrip() + ellipsis

    def brand_bar(self) -> None:
        self.set_fill_color(*self.brand_color)
        self.rect(0, 0, PAGE_W, 24, style="F")
        self.set_xy(MARGIN, 6)
        self.set_font("Helvetica", "B", 16)
        self.set_text_color(255, 255, 255)
        self.cell(0, 7, self._fit(self.org_name, PAGE_W - 2 * MARGIN), new_x="LEFT", new_y="NEXT")
        self.set_x(MARGIN)
        self.set_font("Helvetica", "", 9)
        self.cell(0, 5, self._fit(self.subtitle, PAGE_W - 2 * MARGIN), new_x="LEFT", new_y="NEXT")
        self.set_text_color(*INK)
        self.set_y(30)

    def section(self, title: str) -> None:
        self.ln(2)
        self.set_x(MARGIN)
        self.set_font("Helvetica", "B", 10)
        self.set_text_color(*self.brand_color)
        self.cell(0, 6, _text(title.upper()), new_x="LEFT", new_y="NEXT")
        self.set_draw_color(*BORDER)
        y = self.get_y()
        self.line(MARGIN, y, PAGE_W - MARGIN, y)
        self.ln(2)
        self.set_text_color(*INK)

    def field(self, x: float, label: str, value: str) -> None:
        self.set_x(x)
        self.set_font("Helvetica", "", 9)
        self.set_text_color(*MUTED)
        self.cell(34, 6, self._fit(label, 34), new_x="RIGHT")
        self.set_font("Helvetica", "B", 10)
        self.set_text_color(*INK)
        self.cell(COL_W - 34, 6, self._fit(value, COL_W - 34), new_x="LEFT", new_y="NEXT")

    def table_head(self, x: float, title: str) -> None:
        self.set_xy(x, self.get_y())
        self.set_font("Helvetica", "B", 9)
        self.set_text_color(*MUTED)
        self.cell(COL_W - 30, 7, _text(title.upper()), border="B", new_x="RIGHT")
        self.cell(30, 7, "AMOUNT", border="B", align="R", new_x="LEFT", new_y="NEXT")
        self.set_text_color(*INK)

    def amount_row(self, x: float, row: dict[str, Any]) -> None:
        label_w = COL_W - 30
        height = 7 if not row.get("note") else 10.5
        y = self.get_y()
        if row.get("total"):
            self.set_fill_color(*TINT)
            self.rect(x, y, COL_W, height, style="F")
        self.set_draw_color(*BORDER)
        self.line(x, y + height, x + COL_W, y + height)
        self.set_xy(x, y)
        self.set_font("Helvetica", "B" if row.get("total") else "", 9.5)
        self.set_text_color(*INK)
        self.cell(label_w, 7, self._fit(row["label"], label_w), new_x="RIGHT")
        self.cell(30, 7, _text(row["amount_text"]), align="R", new_x="LEFT", new_y="NEXT")
        if row.get("note"):
            self.set_xy(x, y + 6)
            self.set_font("Helvetica", "", 7.5)
            self.set_text_color(*MUTED)
            self.cell(COL_W, 4, self._fit(row["note"], COL_W), new_x="LEFT", new_y="NEXT")
            self.set_text_color(*INK)
        self.set_xy(x, y + height)


def render_document_pdf(doc: dict[str, Any]) -> bytes:
    """Draw a document dict (see ``payslip_document``) as a one-page A4 PDF."""
    brand = _hex_to_rgb(doc.get("brand"))
    pdf = PayslipPDF(doc["org_name"], subtitle=doc.get("subtitle") or "", brand_color=brand)
    pdf.add_page()
    pdf.brand_bar()

    # title row
    pdf.set_x(MARGIN)
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(120, 8, pdf._fit(doc["title"], 120), new_x="LEFT", new_y="NEXT")
    if doc.get("status"):
        pdf.set_x(MARGIN)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*brand)
        pdf.cell(120, 5, _text(doc["status"]), new_x="LEFT", new_y="NEXT")
    title_bottom = pdf.get_y()
    pdf.set_xy(MARGIN + 120, 30)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(*MUTED)
    for line in doc.get("meta") or []:
        pdf.set_x(MARGIN + 120)
        pdf.cell(PAGE_W - 2 * MARGIN - 120, 5, _text(line), align="R", new_x="LEFT", new_y="NEXT")
    pdf.set_text_color(*INK)
    pdf.set_y(max(title_bottom, pdf.get_y()) + 2)

    # employee details
    pdf.section(doc["fields_title"])
    start = pdf.get_y()
    for label, value in doc["fields_left"]:
        pdf.field(MARGIN, label, str(value))
    left_end = pdf.get_y()
    pdf.set_y(start)
    for label, value in doc["fields_right"]:
        pdf.field(RIGHT_X, label, str(value))
    pdf.set_y(max(left_end, pdf.get_y()) + 1)

    # earnings | deductions
    pdf.section(doc["table_title"])
    start = pdf.get_y()
    pdf.table_head(MARGIN, doc["left_head"])
    for row in doc["left_rows"]:
        pdf.amount_row(MARGIN, row)
    left_end = pdf.get_y()
    pdf.set_y(start)
    pdf.table_head(RIGHT_X, doc["right_head"])
    for row in doc["right_rows"]:
        pdf.amount_row(RIGHT_X, row)
    pdf.set_y(max(left_end, pdf.get_y()) + 5)

    # net pay band
    y = pdf.get_y()
    pdf.set_fill_color(*brand)
    pdf.rect(MARGIN, y, PAGE_W - 2 * MARGIN, 14, style="F")   # one band, no seam
    pdf.set_xy(MARGIN, y)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(110, 14, "  " + pdf._fit(doc["net_label"], 106), new_x="RIGHT")
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(PAGE_W - 2 * MARGIN - 110, 14, _text(doc["net_amount_text"]) + "  ", align="R",
             new_x="LEFT", new_y="NEXT")
    pdf.set_x(MARGIN)
    pdf.set_text_color(*MUTED)
    pdf.set_font("Helvetica", "I", 9)
    pdf.cell(0, 6, _text(doc["net_words"]), new_x="LEFT", new_y="NEXT")
    pdf.set_text_color(*INK)

    # notes and footer
    pdf.ln(2)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(*MUTED)
    for note in doc.get("notes") or []:
        pdf.set_x(MARGIN)
        pdf.multi_cell(0, 4.5, _text(note), new_x="LEFT", new_y="NEXT")
    pdf.ln(2)
    pdf.set_x(MARGIN)
    pdf.set_font("Helvetica", "", 8)
    pdf.multi_cell(0, 4.5, _text(doc["footer"]), new_x="LEFT", new_y="NEXT")

    # signatures
    pdf.ln(14)
    pdf.set_draw_color(*BORDER)
    y = pdf.get_y()
    pdf.line(MARGIN, y, MARGIN + 66, y)
    pdf.line(PAGE_W - MARGIN - 66, y, PAGE_W - MARGIN, y)
    pdf.set_xy(MARGIN, y + 1)
    pdf.set_font("Helvetica", "", 8)
    pdf.cell(66, 5, _text(doc["sign_left"]), align="C", new_x="RIGHT")
    pdf.set_x(PAGE_W - MARGIN - 66)
    pdf.cell(66, 5, pdf._fit(doc["sign_right"], 66), align="C")
    pdf.set_text_color(*INK)
    return bytes(pdf.output())


def render_payslip(
    slip: dict[str, Any],
    *,
    settings: Settings | None = None,
    org_name: str,
    period_label: str,
    currency: str = "₹",
    storage: Any = None,
    run_status: str | None = None,
) -> bytes:
    """The payslip PDF — same content and layout as the on-screen / printed payslip."""
    if run_status is None and storage is not None and slip.get("period"):
        row = storage.query_one("SELECT status FROM payroll_runs WHERE period = ?", (slip["period"],))
        run_status = row["status"] if row else None
    return render_document_pdf(payslip_document(slip, org_name=org_name, period_label=period_label,
                                                storage=storage, run_status=run_status))


def filename_for(slip: dict[str, Any]) -> str:
    code = str(slip.get("code") or "employee").replace(" ", "")
    period = str(slip.get("period") or "").replace("/", "-")
    return f"payslip-{code}-{period}.pdf"


def render_fnf(fnf: dict[str, Any], *, settings: Settings | None = None, org_name: str, ref: str,
               status: str | None = "settled", dated: Any = None) -> bytes:
    """The full and final settlement statement as a PDF (same layout as the printed one)."""
    return render_document_pdf(fnf_document(fnf, org_name=org_name, ref=ref, status=status, dated=dated))
