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

from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fpdf import FPDF

from . import numfmt
from .config import Settings
from .logo import MAX_STORED_LOGO_PIXELS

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


def _format_ist_ts(value: Any, settings: Settings | None = None) -> str:
    """Format an ISO timestamp or datetime into Indian local time, e.g. '01 Dec 2026, 11:30 AM IST'."""
    if not value:
        return "—"
    tz_name = getattr(settings, "timezone", None) or "Asia/Kolkata"
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Asia/Kolkata")
    dt: datetime | None = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, tzinfo=tz)
    else:
        raw = str(value).strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                d = date.fromisoformat(raw[:10])
                return d.strftime("%d %b %Y")
            except ValueError:
                return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(tz)
    return local_dt.strftime("%d %b %Y, %I:%M %p IST")


def _build_attendance_calendar(
    slip: dict[str, Any],
    *,
    storage: Any = None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """Build a 7-column Mon–Sun calendar grid with status codes (P, A, ½, L, W, H, F)."""
    period = str(slip.get("period") or "").strip()
    if not period or len(period) != 7 or "-" not in period:
        period = "2026-11"
    try:
        year, month = int(period[:4]), int(period[5:7])
        first_day = date(year, month, 1)
    except ValueError:
        return None

    from .services import attendance as attendance_service
    from .services import orgtime

    emp_id = slip.get("employee_id")
    day_records: list[dict[str, Any]] = []
    if storage is not None and emp_id:
        emp = storage.query_one("SELECT * FROM employees WHERE id = ?", (emp_id,))
        if emp is not None:
            try:
                day_records = attendance_service.employee_month_days(
                    storage, settings or Settings(), emp, period
                )
            except Exception:
                day_records = []

    cells_by_day: dict[int, dict[str, Any]] = {}
    if day_records:
        for rec in day_records:
            d = rec["day"]
            st = rec.get("status")
            fine = float(rec.get("late_fine") or 0)
            if st == orgtime.STATUS_PRESENT and fine > 0:
                code, kind = "F", "fine"
            elif st == orgtime.STATUS_PRESENT:
                code, kind = "P", "present"
            elif st == orgtime.STATUS_ABSENT:
                code, kind = "A", "absent"
            elif st == orgtime.STATUS_HALF_DAY:
                code, kind = "½", "half"
            elif st == orgtime.STATUS_LEAVE:
                code, kind = "L", "leave"
            elif st == orgtime.STATUS_WEEK_OFF:
                code, kind = "W", "weekoff"
            elif st == orgtime.STATUS_HOLIDAY:
                code, kind = "H", "holiday"
            else:
                code, kind = "·", "muted"
            cells_by_day[d.day] = {"day": d.day, "code": code, "kind": kind, "fine": fine > 0}
    else:
        # Sample calendar for template live preview
        for d in orgtime.days_in_period(period):
            wd = d.weekday()
            if wd == 6:
                code, kind = "W", "weekoff"
            elif d.day in (4, 19):
                code, kind = "H", "holiday"
            elif d.day == 12:
                code, kind = "A", "absent"
            elif d.day == 18:
                code, kind = "½", "half"
            elif d.day == 21:
                code, kind = "L", "leave"
            elif d.day == 9:
                code, kind = "F", "fine"
            else:
                code, kind = "P", "present"
            cells_by_day[d.day] = {"day": d.day, "code": code, "kind": kind, "fine": kind == "fine"}

    # Pad Mon (0) .. Sun (6)
    lead = first_day.weekday()
    flat: list[dict[str, Any] | None] = [None] * lead
    for day_num in sorted(cells_by_day):
        flat.append(cells_by_day[day_num])
    while len(flat) % 7 != 0:
        flat.append(None)
    weeks = [flat[i : i + 7] for i in range(0, len(flat), 7)]
    return {
        "period_label": first_day.strftime("%B %Y"),
        "weekdays": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "weeks": weeks,
        "legend": [
            ("P", "Present", "present"),
            ("A", "Absent", "absent"),
            ("½", "Half day", "half"),
            ("L", "Leave", "leave"),
            ("W", "Week off", "weekoff"),
            ("H", "Holiday", "holiday"),
            ("F", "Late fine", "fine"),
        ],
    }


def payslip_branding(
    storage: Any = None,
    overrides: dict[str, Any] | None = None,
    *,
    template_id: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """The payslip look from payslip_templates (default or selected id), merged with ``overrides``."""
    from .services import payslip_templates

    brand: dict[str, Any] | None = None
    if storage is not None:
        tpl = None
        if template_id is not None:
            tpl = payslip_templates.get_template(storage, int(template_id))
        if tpl is None:
            tpl = payslip_templates.get_default_template(storage)
        if tpl is not None:
            brand = payslip_templates.template_to_branding(tpl, settings=settings)
            # Backwards-compatibility: if legacy app_settings were modified directly while the
            # seeded default template is still untouched, respect those legacy settings.
            if tpl.get("is_default") and tpl.get("created_at") == tpl.get("updated_at"):
                sub = storage.get_setting("payslip_subtitle", None)
                if sub:
                    brand["subtitle"] = str(sub)
                col = storage.get_setting("payslip_brand_color", None)
                if col:
                    brand["brand"] = str(col)
                ftr = storage.get_setting("payslip_footer_note", None)
                if ftr is not None and ftr != "":
                    brand["footer_note"] = str(ftr)
                sb = storage.get_setting("payslip_show_bank", None)
                if sb is not None:
                    brand["show_bank"] = str(sb) != "0"
                sa = storage.get_setting("payslip_show_attendance", None)
                if sa is not None:
                    brand["show_attendance"] = str(sa) != "0"

    if brand is None:
        brand = {
            "template_id": None,
            "template_name": "Standard Corporate",
            "subtitle": _setting(storage, "payslip_subtitle", "") or DEFAULT_PAYSLIP_SUBTITLE,
            "brand": _setting(storage, "payslip_brand_color", "") or DEFAULT_BRAND,
            "footer_note": _setting(storage, "payslip_footer_note", ""),
            "logo_filename": None,
            "logo_path": None,
            "logo_url": None,
            "show_logo": True,
            "show_org_name": True,
            "show_bank": _setting(storage, "payslip_show_bank", "1") != "0",
            "show_attendance": _setting(storage, "payslip_show_attendance", "1") != "0",
            "show_attendance_calendar": True,
            "show_pf_esi_pt": True,
            "show_tds": True,
            "show_deduction_notes": True,
            "show_deduction_explanation": True,
            "show_generated_ts": True,
            "show_downloaded_ts": True,
            "show_verification_code": True,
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
    template_id: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Everything a payslip shows, in display order, with amounts already formatted."""
    tpl_id = template_id if template_id is not None else slip.get("template_id")
    look = branding or payslip_branding(storage, template_id=tpl_id, settings=settings)
    num = numfmt.number
    from .services.payroll import intern_payslip_mode, is_intern_or_trainee
    is_stipend = (
        storage is not None
        and is_intern_or_trainee(slip.get("employment_type"))
        and intern_payslip_mode(storage) == "stipend_statement"
    )

    left = [
        ("Name", slip.get("name") or "—"),
        ("Employee code", slip.get("code") or "—"),
        ("Department", slip.get("department") or "—"),
        ("Designation", slip.get("designation") or "—"),
    ]
    account = str(slip.get("account_number") or slip.get("bank_account") or "").strip()
    if look.get("show_bank", True) and account:
        masked = ("XXXX" + account[-4:]) if len(account) > 4 else account
        left.append(("Bank account", f"{slip.get('bank_name') or 'Bank'} · {masked}"))
        if slip.get("ifsc"):
            left.append(("IFSC", slip["ifsc"]))
    right = [("Date of joining", doc_date(slip.get("joined_on")))]
    if look.get("show_attendance", True):
        right += [
            ("Payable days", f"{num(slip.get('present_days'))} present + {num(slip.get('paid_leave_days'))} paid leave"),
            ("Loss of pay days", num(slip.get("lop_days"))),
            ("Days in month", num(slip.get('basis_days'))),
        ]
    right.append(("Per day rate", numfmt.inr(slip.get("per_day_rate"), paise="always")))

    monthly = float(slip.get("monthly_gross") or 0)
    earned = float(slip.get("earned_gross") or 0)
    gap = max(0.0, monthly - earned)
    lop_amount = min(gap, float(slip.get("lop_days") or 0) * float(slip.get("per_day_rate") or 0))
    bonus = float(slip.get("bonus") or 0)
    arrears = float(slip.get("arrears") or 0)
    reimbursement = float(slip.get("reimbursement") or 0)

    earnings = [_row("Monthly stipend" if is_stipend else "Monthly gross", monthly)]
    if gap - lop_amount > 0.5:
        earnings.append(_row("Not active (joined or left mid-month)" if is_stipend else "Not employed (joined or left mid-month)", gap - lop_amount, minus=True))
    earnings.append(_row(f"Loss of pay ({num(slip.get('lop_days'))} days)", lop_amount, minus=True))
    earnings.append(_row("Earned stipend" if is_stipend else "Earned gross", earned, total=True))
    earnings.append(_row("Bonus / incentive", bonus, note=slip.get("bonus_note") or ""))
    if arrears:
        earnings.append(_row("Stipend arrears" if is_stipend else "Salary arrears", arrears, note=slip.get("arrears_note") or ""))
    if reimbursement:
        earnings.append(_row("Expense reimbursement", reimbursement))
    earnings.append(_row("Total stipend & additions" if is_stipend else "Total earnings", earned + bonus + arrears + reimbursement, total=True))

    show_notes = bool(look.get("show_deduction_notes", True))
    show_pf_esi_pt = bool(look.get("show_pf_esi_pt", True)) and not is_stipend
    show_tds = bool(look.get("show_tds", True))

    deductions: list[dict[str, Any]] = []
    pf_val = float(slip.get("pf") or 0)
    esi_val = float(slip.get("esi") or 0)
    pt_val = float(slip.get("professional_tax") or 0)
    if show_pf_esi_pt:
        deductions.append(_row("Provident fund (PF)", pf_val))
        deductions.append(_row("Employees' State Insurance (ESI)", esi_val))
        deductions.append(_row("Professional tax", pt_val))

    tds_val = float(slip.get("tds") or 0)
    if show_tds and tds_val > 0:
        deductions.append(_row("Income tax (TDS)", tds_val, note=(slip.get("tds_note") or "") if show_notes else ""))

    fine_val = float(slip.get("late_fine") or 0)
    if fine_val > 0:
        deductions.append(_row("Late arrival fines", fine_val))

    adv_val = float(slip.get("advance") or 0)
    deductions.append(_row("Salary advance recovered", adv_val,
                           note=(slip.get("advance_note") or "") if show_notes else ""))

    ret_val = float(slip.get("retention_amount") or 0)
    if ret_val > 0:
        month = slip.get("retention_month_num")
        deductions.append(_row("Salary retention fund" + (f" (month {month})" if month else ""),
                               ret_val,
                               note="Refundable at full and final settlement" if show_notes else ""))

    other_val = float(slip.get("other_deduction") or 0)
    deductions.append(_row("Other deductions", other_val,
                           note=(slip.get("other_deduction_note") or "") if show_notes else ""))
    deductions.append(_row("Total deductions", float(slip.get("total_deductions") or 0), total=True))

    deduction_explanations: list[str] = []
    if look.get("show_deduction_explanation", True):
        if lop_amount > 0:
            deduction_explanations.append(
                f"Loss of pay: {num(slip.get('lop_days'))} day(s) × {numfmt.inr(slip.get('per_day_rate'), paise='always')}/day = {numfmt.inr(lop_amount, paise='always')}."
            )
        if show_pf_esi_pt and pf_val > 0:
            deduction_explanations.append(f"Provident fund (PF): {numfmt.inr(pf_val, paise='always')} statutory employee contribution.")
        if show_pf_esi_pt and esi_val > 0:
            deduction_explanations.append(f"ESI: {numfmt.inr(esi_val, paise='always')} statutory medical insurance contribution.")
        if show_pf_esi_pt and pt_val > 0:
            deduction_explanations.append(f"Professional tax: {numfmt.inr(pt_val, paise='always')} state slab deduction.")
        if show_tds and tds_val > 0:
            extra = f" ({slip['tds_note']})" if slip.get("tds_note") else ""
            deduction_explanations.append(f"Income tax (TDS): {numfmt.inr(tds_val, paise='always')}{extra}.")
        if fine_val > 0:
            deduction_explanations.append(f"Late arrival fines: {numfmt.inr(fine_val, paise='always')} applied as per attendance policy.")
        if adv_val > 0:
            extra = f" ({slip['advance_note']})" if slip.get("advance_note") else ""
            deduction_explanations.append(f"Salary advance recovered: {numfmt.inr(adv_val, paise='always')}{extra}.")
        if ret_val > 0:
            deduction_explanations.append(f"Salary retention fund: {numfmt.inr(ret_val, paise='always')} held and refundable at full & final settlement.")
        if other_val > 0:
            extra = f" ({slip['other_deduction_note']})" if slip.get("other_deduction_note") else ""
            deduction_explanations.append(f"Other deductions: {numfmt.inr(other_val, paise='always')}{extra}.")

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
    if look.get("show_attendance", True) and slip.get("worked_minutes"):
        minutes = int(slip["worked_minutes"])
        notes.append(f"Recorded working time this month: {minutes // 60} h {minutes % 60:02d} min.")

    status = None
    slip_status = slip.get("status")
    if slip_status == "on_hold":
        status = "On hold – not released"
    elif (run_status or slip_status) == "draft":
        status = "Draft – not final"

    from .services.payslip_templates import verification_code

    slip_no = slip.get("payslip_number") or slip.get("id") or ""
    verify_code = verification_code(settings, slip) if settings is not None else ""
    meta = [
        f"{'Statement' if is_stipend else 'Payslip'} no. {slip_no}",
        f"Dated {doc_date(slip.get('updated_at') or slip.get('created_at'))}",
    ]
    if look.get("show_generated_ts", True):
        gen_raw = slip.get("finalized_at") or slip.get("updated_at") or slip.get("created_at")
        meta.append(f"Generated: {_format_ist_ts(gen_raw, settings)}")
    if look.get("show_downloaded_ts", True):
        meta.append(f"Downloaded: {_format_ist_ts(datetime.now(timezone.utc), settings)}")

    att_cal = None
    if look.get("show_attendance_calendar", True):
        att_cal = _build_attendance_calendar(slip, storage=storage, settings=settings)

    net = float(slip.get("net_pay") or 0)
    footer = (look.get("footer_note") or "").strip() or (
        f"This is a computer-generated stipend statement from {org_name}. Errors and omissions excepted."
        if is_stipend else
        f"This is a computer-generated payslip from {org_name}. Errors and omissions excepted."
    )
    show_logo = bool(look.get("show_logo", True))
    show_org_name = bool(look.get("show_org_name", True))
    return {
        "kind": "payslip",
        "template_id": look.get("template_id"),
        "template_name": look.get("template_name") or "Standard Corporate",
        "brand": look["brand"],
        "org_name": org_name,
        "show_org_name": show_org_name,
        "show_logo": show_logo,
        "logo_path": look.get("logo_path") if show_logo else None,
        "logo_url": look.get("logo_url") if show_logo else None,
        "subtitle": "Internship / Trainee Stipend Breakdown" if is_stipend else (look.get("subtitle") or DEFAULT_PAYSLIP_SUBTITLE),
        "title": f"{'Stipend Statement' if is_stipend else 'Payslip'} for {period_label}",
        "meta": meta,
        "status": status,
        "fields_title": "Intern / Trainee details" if is_stipend else "Employee details",
        "fields_left": left,
        "fields_right": right,
        "table_title": "Stipend breakdown" if is_stipend else "Earnings and deductions",
        "left_head": "Stipend & additions" if is_stipend else "Earnings",
        "right_head": "Adjustments / deductions" if is_stipend else "Deductions",
        "left_rows": earnings,
        "right_rows": deductions,
        "deduction_explanations": deduction_explanations,
        "attendance_calendar": att_cal,
        "show_verification_code": bool(look.get("show_verification_code", True)),
        "verification_number": str(slip_no) if look.get("show_verification_code", True) else "",
        "verification_code": verify_code,
        "verify_url": (f"{getattr(settings, 'public_base_url', '').rstrip('/')}/verify-payslip"
                       f"?number={quote(str(slip_no))}&code={verify_code}") if slip_no else "",
        "net_label": f"Net pay for {period_label}",
        "net_amount_text": numfmt.inr(net, paise="always"),
        "net_words": numfmt.in_words(net),
        "notes": notes,
        "footer": footer,
        "sign_left": "Employee signature",
        "sign_right": f"For {org_name}" if show_org_name else "Authorised signatory",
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

    def __init__(
        self,
        org_name: str,
        subtitle: str = DEFAULT_PAYSLIP_SUBTITLE,
        brand_color: tuple[int, int, int] = MAROON,
        footer_note: str | None = None,
        show_org_name: bool = True,
        show_logo: bool = False,
        logo_path: str | None = None,
    ):
        super().__init__(orientation="P", unit="mm", format="A4")
        self._setup_unicode_fonts()
        self.org_name = org_name
        self.subtitle = subtitle
        self.brand_color = brand_color
        self.footer_note = footer_note
        self.show_org_name = show_org_name
        self.show_logo = show_logo
        self.logo_path = logo_path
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
        text_x = MARGIN
        if self.show_logo and self.logo_path and Path(self.logo_path).is_file():
            try:
                from PIL import Image

                with Image.open(self.logo_path) as im:
                    img_w, img_h = im.size
                if img_w * img_h > MAX_STORED_LOGO_PIXELS:
                    raise ValueError("logo too large to draw")
                if img_w > 0 and img_h > 0:
                    scale = min(44.0 / img_w, 13.0 / img_h)
                    draw_w = img_w * scale
                    draw_h = img_h * scale
                else:
                    draw_w, draw_h = 14.0, 14.0
                box_w = draw_w + 4.0
                box_h = 16.0
                self.set_fill_color(255, 255, 255)
                self.rect(MARGIN, 4, box_w, box_h, style="F")
                self.image(
                    self.logo_path,
                    x=MARGIN + 2.0,
                    y=4.0 + (box_h - draw_h) / 2.0,
                    w=draw_w,
                    h=draw_h,
                )
                text_x = MARGIN + box_w + 4.0
            except Exception:
                pass
        avail_w = PAGE_W - MARGIN - text_x
        self.set_text_color(255, 255, 255)
        if self.show_org_name:
            self.set_xy(text_x, 6)
            self.set_font("Helvetica", "B", 16)
            self.cell(avail_w, 7, self._fit(self.org_name, avail_w), new_x="LEFT", new_y="NEXT")
            self.set_x(text_x)
            self.set_font("Helvetica", "", 9)
            self.cell(avail_w, 5, self._fit(self.subtitle, avail_w), new_x="LEFT", new_y="NEXT")
        else:
            self.set_xy(text_x, 8.5)
            self.set_font("Helvetica", "B", 13)
            self.cell(avail_w, 7, self._fit(self.subtitle, avail_w), new_x="LEFT", new_y="NEXT")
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
    """Draw a document dict (see ``payslip_document``) as an A4 PDF."""
    brand = _hex_to_rgb(doc.get("brand"))
    pdf = PayslipPDF(
        doc["org_name"],
        subtitle=doc.get("subtitle") or "",
        brand_color=brand,
        show_org_name=doc.get("show_org_name", True),
        show_logo=doc.get("show_logo", False),
        logo_path=doc.get("logo_path"),
    )
    pdf.add_page()
    pdf.brand_bar()

    # title row
    pdf.set_x(MARGIN)
    pdf.set_font("Helvetica", "B", 13)
    pdf.cell(104, 8, pdf._fit(doc["title"], 104), new_x="LEFT", new_y="NEXT")
    if doc.get("status"):
        pdf.set_x(MARGIN)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(*brand)
        pdf.cell(104, 5, _text(doc["status"]), new_x="LEFT", new_y="NEXT")
    title_bottom = pdf.get_y()
    pdf.set_xy(MARGIN + 104, 30)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*MUTED)
    for line in doc.get("meta") or []:
        pdf.set_x(MARGIN + 104)
        pdf.cell(PAGE_W - 2 * MARGIN - 104, 4.5, _text(line), align="R", new_x="LEFT", new_y="NEXT")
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
    pdf.set_y(max(left_end, pdf.get_y()) + 4)

    # net pay band
    y = pdf.get_y()
    pdf.set_fill_color(*brand)
    pdf.rect(MARGIN, y, PAGE_W - 2 * MARGIN, 13, style="F")   # one band, no seam
    pdf.set_xy(MARGIN, y)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(110, 13, "  " + pdf._fit(doc["net_label"], 106), new_x="RIGHT")
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(PAGE_W - 2 * MARGIN - 110, 13, _text(doc["net_amount_text"]) + "  ", align="R",
             new_x="LEFT", new_y="NEXT")
    pdf.set_x(MARGIN)
    pdf.set_text_color(*MUTED)
    pdf.set_font("Helvetica", "I", 8.5)
    pdf.cell(0, 5.5, _text(doc["net_words"]), new_x="LEFT", new_y="NEXT")
    pdf.set_text_color(*INK)

    # deduction explanations
    explanations = doc.get("deduction_explanations") or []
    if explanations:
        pdf.section("Deduction explanation")
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*INK)
        for item in explanations:
            pdf.set_x(MARGIN)
            pdf.multi_cell(0, 4.2, _text(f"{BULLET} {item}"), new_x="LEFT", new_y="NEXT")

    # attendance calendar
    cal = doc.get("attendance_calendar")
    if cal and cal.get("weeks"):
        pdf.section(f"Attendance calendar — {cal['period_label']}")
        cell_w = (PAGE_W - 2 * MARGIN) / 7.0
        cell_h = 5.5
        kind_fills = {
            "present": (232, 246, 236),
            "absent": (253, 232, 232),
            "half": (254, 243, 199),
            "leave": (224, 242, 254),
            "weekoff": (243, 244, 246),
            "holiday": (237, 233, 254),
            "fine": (255, 237, 213),
            "muted": (249, 250, 251),
        }
        kind_inks = {
            "present": (21, 128, 61),
            "absent": (185, 28, 28),
            "half": (180, 83, 9),
            "leave": (3, 105, 161),
            "weekoff": (107, 114, 128),
            "holiday": (109, 40, 217),
            "fine": (194, 65, 12),
            "muted": (156, 163, 175),
        }
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.set_text_color(*MUTED)
        pdf.set_x(MARGIN)
        for wd in cal["weekdays"]:
            pdf.cell(cell_w, 4.5, wd, align="C", border=1, new_x="RIGHT")
        pdf.ln(4.5)
        for week in cal["weeks"]:
            pdf.set_x(MARGIN)
            for cell in week:
                if cell is None:
                    pdf.set_fill_color(250, 250, 250)
                    pdf.cell(cell_w, cell_h, "", border=1, fill=True, new_x="RIGHT")
                else:
                    fill = kind_fills.get(cell["kind"], (255, 255, 255))
                    ink = kind_inks.get(cell["kind"], INK)
                    pdf.set_fill_color(*fill)
                    pdf.set_text_color(*ink)
                    pdf.set_font("Helvetica", "B", 7.5)
                    pdf.cell(cell_w, cell_h, _text(f"{cell['day']} {cell['code']}"), align="C", border=1, fill=True, new_x="RIGHT")
            pdf.ln(cell_h)
        pdf.set_text_color(*MUTED)
        pdf.set_font("Helvetica", "", 7)
        pdf.set_x(MARGIN)
        legend_txt = "   ".join(f"{code} = {label}" for code, label, _ in cal.get("legend") or [])
        pdf.cell(0, 4.5, _text(legend_txt), new_x="LEFT", new_y="NEXT")
        pdf.set_text_color(*INK)

    # notes and footer
    pdf.ln(2)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(*MUTED)
    for note in doc.get("notes") or []:
        pdf.set_x(MARGIN)
        pdf.multi_cell(0, 4.2, _text(note), new_x="LEFT", new_y="NEXT")
    if doc.get("verification_number"):
        verify_url = doc.get("verify_url") or f"/verify-payslip?number={doc['verification_number']}"
        pdf.set_x(MARGIN)
        pdf.set_font("Helvetica", "B", 7.8)
        pdf.multi_cell(
            0,
            4.2,
            _text(f"Verification: Payslip no. {doc['verification_number']}, code {doc.get('verification_code') or '-'}. Verify at {verify_url}"),
            new_x="LEFT",
            new_y="NEXT",
        )
    pdf.ln(1.5)
    pdf.set_x(MARGIN)
    pdf.set_font("Helvetica", "", 7.8)
    pdf.multi_cell(0, 4.2, _text(doc["footer"]), new_x="LEFT", new_y="NEXT")

    # signatures
    pdf.ln(10)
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
    template_id: int | None = None,
) -> bytes:
    """The payslip PDF — same content and layout as the on-screen / printed payslip."""
    if run_status is None and storage is not None and slip.get("period"):
        row = storage.query_one("SELECT status FROM payroll_runs WHERE period = ?", (slip["period"],))
        run_status = row["status"] if row else None
    return render_document_pdf(
        payslip_document(
            slip,
            org_name=org_name,
            period_label=period_label,
            storage=storage,
            run_status=run_status,
            template_id=template_id,
            settings=settings,
        )
    )


def filename_for(slip: dict[str, Any]) -> str:
    code = str(slip.get("code") or "employee").replace(" ", "")
    period = str(slip.get("period") or "").replace("/", "-")
    return f"payslip-{code}-{period}.pdf"


def render_fnf(fnf: dict[str, Any], *, settings: Settings | None = None, org_name: str, ref: str,
               status: str | None = "settled", dated: Any = None) -> bytes:
    """The full and final settlement statement as a PDF (same layout as the printed one)."""
    return render_document_pdf(fnf_document(fnf, org_name=org_name, ref=ref, status=status, dated=dated))
