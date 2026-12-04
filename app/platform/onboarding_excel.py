"""Production-aligned single-sheet Organization Setup & Bulk Employee Onboarding Excel (.xlsx).

Matches the exact ``app_settings``, ``shifts``, ``holidays``, and ``employees`` schema
of Fakhri HRMS in ONE single worksheet (``HRMS_Setup``):
- Section A: Step-by-step Setup Guide
- Section B: Complete Organization, Attendance, Late Policy, Leave, Payroll & Shift Settings
- Section C: Complete 32-column Employee Master Table (Identity, Hierarchy, Bank, Statutory,
  Custom Quotas, Portal Access) with native Excel dropdowns (retention columns excluded)
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import xml.sax.saxutils as saxutils
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

MAX_XLSX_BYTES = 5 * 1024 * 1024
MAX_ZIP_ENTRIES = 30
MAX_UNCOMPRESSED_XML = 20 * 1024 * 1024

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DATE_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_DMY_RE = re.compile(r"^(\d{2})[/-](\d{2})[/-](\d{4})$")
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")
_EXCEL_EPOCH = date(1899, 12, 30)

# Human-friendly dropdown values -> exact DB app_settings week_off_days codes (Mon=0 .. Sun=6)
WEEK_OFF_MAP = {
    "sun": "6",
    "sunday": "6",
    "6": "6",
    "sat+sun": "5,6",
    "sat,sun": "5,6",
    "5,6": "5,6",
    "fri": "4",
    "friday": "4",
    "4": "4",
    "none": "",
}

# Section B: Exact production app_settings keys + onboarding helpers (key, default, dropdown, description)
SETTINGS_SPEC: list[tuple[str, str, str | None, str]] = [
    ("org_name", "", None, "Official legal company name (blank = use Provision Form Company Name)"),
    ("org_tagline", "People & Attendance Portal", None, "Subtitle shown on login & header"),
    ("currency_symbol", "₹", "₹,$,€,£,AED", "Currency symbol used across payroll & payslips"),
    ("hr_whatsapp_phone", "", None, "HR contact WhatsApp number (10 digits or E.164)"),
    ("week_off_days", "sun", "sun,sat+sun,fri,none", "Weekly off days (sun -> 6, sat+sun -> 5,6)"),
    ("saturday_off_weeks", "", None, "Alternate Saturdays off (e.g. 2,4 or leave blank)"),
    ("shift_start", "10:00", None, "Default shift start time (24-hr HH:MM)"),
    ("shift_end", "18:30", None, "Default shift end time (24-hr HH:MM)"),
    ("late_grace_minutes", "15", None, "Grace minutes after shift start before late mark"),
    ("half_day_min_minutes", "240", None, "Minimum worked minutes for a half day"),
    ("standard_work_minutes", "480", None, "Standard full-day work minutes (e.g. 480 = 8 hrs)"),
    (
        "late_policy_mode",
        "tiered_fine_only",
        "none,record_only,lop_count_only,tiered_fine_only,hybrid_both",
        "Late arrival deduction rule",
    ),
    ("late_slab_1_minutes", "15", None, "Late slab 1 threshold (minutes after grace)"),
    ("late_slab_1_penalty", "50", None, "Late slab 1 fine amount"),
    ("late_slab_2_minutes", "30", None, "Late slab 2 threshold (minutes after grace)"),
    ("late_slab_2_penalty", "100", None, "Late slab 2 fine amount"),
    ("late_marks_per_half_lop", "3", None, "Late marks per 0.5 LOP (for lop_count_only/hybrid)"),
    ("auto_half_day_late_minutes", "60", None, "Auto half-day if late by >= N minutes (0 = off)"),
    ("missing_punch_policy", "absent", "absent,half_day_lop,none", "Incomplete punch-in/out rule"),
    ("on_leave_punch_policy", "auto_reverse", "auto_reverse,block", "Punch-in on approved leave day"),
    ("pl_policy_mode", "fixed", "fixed,accrual", "Paid leave mode: fixed annual or monthly accrual"),
    ("pl_accrual_per_month", "0.5", None, "Paid leave accrued per month (if accrual mode)"),
    ("pl_annual_quota", "6.0", None, "Annual Paid Leave (PL) quota"),
    ("sl_annual_quota", "6.0", None, "Annual Sick Leave (SL) quota"),
    ("cl_annual_quota", "6.0", None, "Annual Casual Leave (CL) quota"),
    ("leave_carry_forward", "no", "no,yes", "Carry forward unused leaves to next cycle"),
    ("leave_carry_forward_cycle", "calendar_year", "calendar_year,financial_year", "Leave reset cycle"),
    ("leave_max_carry_forward", "0", None, "Max carry forward days (0 = unlimited when yes)"),
    ("annual_leave_types", "paid,sick,casual,unpaid", None, "Comma-separated enabled leave types"),
    ("notice_period_days", "30", None, "Default employee notice period (days)"),
    ("allow_employee_self_punch", "disabled", "disabled,enabled,field_only", "Mobile self check-in mode"),
    ("payroll_basis_days", "calendar", "calendar,30,working", "Payroll day divisor basis"),
    ("statutory_deductions_enabled", "no", "no,yes", "Enable PF / ESIC / PT statutory deductions"),
    ("payroll_auto_send_email", "no", "no,yes", "Auto-email PDF payslips on finalization"),
    ("payroll_auto_send_whatsapp", "no", "no,yes", "Auto-send WhatsApp payslips on finalization"),
    ("kiosk_scan_mode", "tap", "tap,auto", "Gate kiosk scan trigger mode"),
    ("kiosk_confirmation", "full", "full,quick", "Gate kiosk confirmation screen mode"),
    (
        "shifts_spec",
        "General Shift|10:00|18:30|15|240|default",
        None,
        "Shifts: Name|Start|End|GraceMin|HalfDayMin|default (comma-separated)",
    ),
    (
        "holidays_csv",
        "2026-01-26:Republic Day, 2026-08-15:Independence Day, 2026-10-02:Gandhi Jayanti",
        None,
        "Holidays: YYYY-MM-DD:Holiday Name (comma-separated)",
    ),
]

SETTINGS_ROW_START = 9
SETTINGS_KEYS = frozenset(item[0] for item in SETTINGS_SPEC)

EMP_SECTION_ROW = SETTINGS_ROW_START + len(SETTINGS_SPEC) + 1  # Row 49
EMP_HEADER_ROW = EMP_SECTION_ROW + 1                            # Row 50
EMP_DATA_START_ROW = EMP_HEADER_ROW + 1                         # Row 51
EMP_MAX_VALIDATION_ROW = 550

# Section C: Complete 32-column Employee Master (retention columns removed)
EMPLOYEE_COLS: list[tuple[str, str, int, str | None, bool]] = [
    ("emp_code", "emp_code *", 14, None, True),
    ("full_name", "full_name *", 22, None, True),
    ("email", "email", 26, None, True),
    ("phone", "phone", 15, None, True),
    (
        "department",
        "department",
        20,
        "Engineering,HR Department,Sales & Marketing,Finance & Accounts,Operations,Support,Management",
        True,
    ),
    ("designation", "designation", 22, None, True),
    ("employment_type", "employment_type", 16, "full_time,part_time,contract,intern", False),
    ("status", "status", 12, "active,inactive", False),
    ("joined_on", "joined_on (YYYY-MM-DD)", 21, None, True),
    ("date_of_birth", "date_of_birth (YYYY-MM-DD)", 23, None, True),
    ("anniversary", "anniversary (YYYY-MM-DD)", 22, None, True),
    ("shift_name", "shift_name", 18, None, True),
    ("manager_code", "manager_code", 16, None, True),
    ("monthly_gross", "monthly_gross", 15, None, True),
    ("bank_name", "bank_name", 18, None, True),
    ("account_holder", "account_holder", 20, None, True),
    ("account_number", "account_number", 20, None, True),
    ("ifsc", "ifsc", 14, None, True),
    ("pan", "pan", 14, None, True),
    ("aadhaar_last4", "aadhaar_last4", 15, None, True),
    ("uan", "uan", 15, None, True),
    ("esic_ip", "esic_ip", 15, None, True),
    ("address", "address", 28, None, True),
    ("emergency_contact", "emergency_contact", 20, None, True),
    ("self_punch_mode", "self_punch_mode", 17, "inherit,disabled,enabled,field_only", False),
    ("remote_work_enabled", "remote_work_enabled", 19, "no,yes", False),
    ("custom_pl_accrual", "custom_pl_accrual", 17, None, True),
    ("custom_sl_quota", "custom_sl_quota", 16, None, True),
    ("custom_cl_quota", "custom_cl_quota", 16, None, True),
    ("create_portal_login", "create_portal_login", 19, "yes,no", False),
    ("portal_role", "portal_role", 14, "employee,staff,hr,admin", False),
    ("notes", "notes", 26, None, True),
]

SAMPLE_EMPLOYEES: list[dict[str, str]] = [
    {
        "emp_code": "EMP001",
        "full_name": "Aarav Sharma",
        "email": "aarav.sharma@example.com",
        "phone": "9876543210",
        "department": "Engineering",
        "designation": "Operations Manager",
        "employment_type": "full_time",
        "status": "active",
        "joined_on": "2026-04-01",
        "date_of_birth": "1994-05-14",
        "anniversary": "",
        "shift_name": "General Shift",
        "manager_code": "",
        "monthly_gross": "65000",
        "bank_name": "HDFC Bank",
        "account_holder": "Aarav Sharma",
        "account_number": "50100234567890",
        "ifsc": "HDFC0001234",
        "pan": "ABCDE1234F",
        "aadhaar_last4": "4321",
        "uan": "",
        "esic_ip": "",
        "address": "Indore, MP",
        "emergency_contact": "9876500001",
        "self_punch_mode": "inherit",
        "remote_work_enabled": "no",
        "custom_pl_accrual": "",
        "custom_sl_quota": "",
        "custom_cl_quota": "",
        "create_portal_login": "yes",
        "portal_role": "staff",
        "notes": "Sample row - replace or remove before upload",
    },
    {
        "emp_code": "EMP002",
        "full_name": "Priya Verma",
        "email": "priya.verma@example.com",
        "phone": "9876543211",
        "department": "HR Department",
        "designation": "Software Developer",
        "employment_type": "full_time",
        "status": "active",
        "joined_on": "2026-04-01",
        "date_of_birth": "1997-11-20",
        "anniversary": "",
        "shift_name": "General Shift",
        "manager_code": "EMP001",
        "monthly_gross": "40000",
        "bank_name": "ICICI Bank",
        "account_holder": "Priya Verma",
        "account_number": "000123456789",
        "ifsc": "ICIC0000123",
        "pan": "FGHIJ5678K",
        "aadhaar_last4": "8765",
        "uan": "",
        "esic_ip": "",
        "address": "Bhopal, MP",
        "emergency_contact": "9876500002",
        "self_punch_mode": "inherit",
        "remote_work_enabled": "no",
        "custom_pl_accrual": "",
        "custom_sl_quota": "",
        "custom_cl_quota": "",
        "create_portal_login": "yes",
        "portal_role": "employee",
        "notes": "Sample row - replace or remove before upload",
    },
]


@dataclass
class OnboardingPayload:
    settings: dict[str, str] = field(default_factory=dict)
    shifts: list[dict[str, Any]] = field(default_factory=list)
    holidays: list[tuple[str, str]] = field(default_factory=list)
    employees: list[dict[str, Any]] = field(default_factory=list)
    skipped_samples: int = 0


@dataclass
class OnboardingAnalysis:
    payload: OnboardingPayload
    valid_rows: list[dict[str, Any]] = field(default_factory=list)
    error_rows: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _col_letter(idx_1based: int) -> str:
    res = []
    n = idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res.append(chr(65 + rem))
    return "".join(reversed(res))


def _col_index(letters: str) -> int:
    total = 0
    for ch in letters:
        total = total * 26 + (ord(ch) - 64)
    return total


def _xml_esc(val: Any) -> str:
    return saxutils.escape(str(val if val is not None else ""))


def _cell_inline(col_1based: int, row: int, val: Any, style_id: int = 0) -> str:
    ref = f"{_col_letter(col_1based)}{row}"
    txt = _xml_esc(val)
    return f'<c r="{ref}" s="{style_id}" t="inlineStr"><is><t>{txt}</t></is></c>'


def build_onboarding_template_xlsx() -> bytes:
    """Build single-sheet ``HRMS_Setup`` .xlsx aligned with production Fakhri HRMS DB."""
    rows_xml: list[str] = []
    last_col = _col_letter(len(EMPLOYEE_COLS))

    rows_xml.append(
        '<row r="1" ht="28" customHeight="1">'
        + _cell_inline(1, 1, "FAKHRI HRMS — COMPLETE ORGANIZATION SETUP & EMPLOYEE ONBOARDING", 1)
        + "</row>"
    )
    guide_lines = [
        "1. Single-Sheet Setup: Fill ALL Organization Settings (Section B) and Employee Records (Section C) in this single sheet (HRMS_Setup).",
        "2. Settings & Shifts: Use cell dropdowns in Column B. Define multiple shifts in 'shifts_spec' and holidays in 'holidays_csv'.",
        "3. Employees: * emp_code & full_name are required. Dates must be YYYY-MM-DD. Link reporting managers via 'manager_code' & shifts via 'shift_name'.",
        "4. Banking & Statutory: Bank account, IFSC, PAN, Aadhaar last 4, UAN, ESIC IP & custom leave quotas are ready for payroll from Day 1.",
        "5. Sample Rows (EMP001, EMP002): Replace or delete before uploading (or keep 'Skip untouched sample rows' checked in Platform Portal).",
    ]
    for i, line in enumerate(guide_lines, start=2):
        rows_xml.append(f'<row r="{i}" ht="20" customHeight="1">{_cell_inline(1, i, line, 2)}</row>')

    rows_xml.append('<row r="7" ht="24" customHeight="1">' + _cell_inline(1, 7, "SECTION B — ORGANIZATION, ATTENDANCE, LEAVE & PAYROLL SETTINGS", 3) + "</row>")
    rows_xml.append(
        '<row r="8" ht="22" customHeight="1">'
        + _cell_inline(1, 8, "Setting Key", 4)
        + _cell_inline(2, 8, "Value (Edit Here)", 4)
        + _cell_inline(3, 8, "Description & Allowed Options", 4)
        + "</row>"
    )

    validations: list[str] = []
    for offset, (key, default_val, dropdown, desc) in enumerate(SETTINGS_SPEC):
        r = SETTINGS_ROW_START + offset
        desc_full = f"{desc} [Options: {dropdown}]" if dropdown else desc
        rows_xml.append(
            f'<row r="{r}" ht="20" customHeight="1">'
            + _cell_inline(1, r, key, 6)
            + _cell_inline(2, r, default_val, 5)
            + _cell_inline(3, r, desc_full, 0)
            + "</row>"
        )
        if dropdown:
            validations.append(
                f'<dataValidation type="list" allowBlank="1" showInputMessage="1" showErrorMessage="1" '
                f'promptTitle="Select Option" prompt="{_xml_esc(desc)}" sqref="B{r}">'
                f'<formula1>"{_xml_esc(dropdown)}"</formula1></dataValidation>'
            )

    rows_xml.append(
        f'<row r="{EMP_SECTION_ROW}" ht="24" customHeight="1">'
        + _cell_inline(1, EMP_SECTION_ROW, "SECTION C — COMPLETE EMPLOYEE MASTER & PORTAL ONBOARDING (* Required)", 3)
        + "</row>"
    )
    hdr_cells = "".join(
        _cell_inline(ci, EMP_HEADER_ROW, label, 4)
        for ci, (_, label, _, _, _) in enumerate(EMPLOYEE_COLS, start=1)
    )
    rows_xml.append(f'<row r="{EMP_HEADER_ROW}" ht="24" customHeight="1">{hdr_cells}</row>')

    for idx, sample in enumerate(SAMPLE_EMPLOYEES):
        r = EMP_DATA_START_ROW + idx
        cells = "".join(
            _cell_inline(ci, r, sample.get(col_key, ""), 5)
            for ci, (col_key, _, _, _, _) in enumerate(EMPLOYEE_COLS, start=1)
        )
        rows_xml.append(f'<row r="{r}" ht="20" customHeight="1">{cells}</row>')

    for ci, (_, _, _, dropdown, allow_custom) in enumerate(EMPLOYEE_COLS, start=1):
        if dropdown:
            col = _col_letter(ci)
            show_err = "0" if allow_custom else "1"
            validations.append(
                f'<dataValidation type="list" allowBlank="1" showInputMessage="1" showErrorMessage="{show_err}" '
                f'sqref="{col}{EMP_DATA_START_ROW}:{col}{EMP_MAX_VALIDATION_ROW}">'
                f'<formula1>"{_xml_esc(dropdown)}"</formula1></dataValidation>'
            )

    cols_xml = (
        '<col min="1" max="1" width="28" customWidth="1"/>'
        '<col min="2" max="2" width="34" customWidth="1"/>'
        '<col min="3" max="3" width="50" customWidth="1"/>'
        + "".join(
            f'<col min="{ci}" max="{ci}" width="{w}" customWidth="1"/>'
            for ci, (_, _, w, _, _) in enumerate(EMPLOYEE_COLS[3:], start=4)
        )
    )

    merges = [
        f'<mergeCell ref="A1:{last_col}1"/>',
        f'<mergeCell ref="A2:{last_col}2"/>',
        f'<mergeCell ref="A3:{last_col}3"/>',
        f'<mergeCell ref="A4:{last_col}4"/>',
        f'<mergeCell ref="A5:{last_col}5"/>',
        f'<mergeCell ref="A6:{last_col}6"/>',
        f'<mergeCell ref="A7:{last_col}7"/>',
        f'<mergeCell ref="C8:{last_col}8"/>',
        f'<mergeCell ref="A{EMP_SECTION_ROW}:{last_col}{EMP_SECTION_ROW}"/>',
    ]

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetViews><sheetView tabSelected="1" workbookViewId="0"/></sheetViews>'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(rows_xml)}</sheetData>'
        f'<mergeCells count="{len(merges)}">{"".join(merges)}</mergeCells>'
        f'<dataValidations count="{len(validations)}">{"".join(validations)}</dataValidations>'
        "</worksheet>"
    )

    # Note: fills count="8" matches the exact 8 <fill> children below
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="5">
    <font><sz val="10"/><name val="Calibri"/><color rgb="FF1F2937"/></font>
    <font><b/><sz val="13"/><name val="Calibri"/><color rgb="FFFFFFFF"/></font>
    <font><sz val="10"/><name val="Calibri"/><color rgb="FF7C2D12"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/><color rgb="FFFFFFFF"/></font>
    <font><b/><sz val="10"/><name val="Calibri"/><color rgb="FF111827"/></font>
  </fonts>
  <fills count="8">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF870808"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFFF7ED"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF1E293B"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFE5E7EB"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFFFBEB"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/></patternFill></fill>
  </fills>
  <borders count="2">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border>
      <left style="thin"><color rgb="FFD1D5DB"/></left>
      <right style="thin"><color rgb="FFD1D5DB"/></right>
      <top style="thin"><color rgb="FFD1D5DB"/></top>
      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>
    </border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="7">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="0" xfId="0" applyFont="1" applyFill="1" applyAlignment="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="0" fillId="6" borderId="1" xfId="0" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="4" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>
  </cellXfs>
</styleSheet>"""

    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
</Types>"""

    rels_root = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""

    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="HRMS_Setup" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""

    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels_root)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


def _safe_xml_from_bytes(raw: bytes) -> ET.Element:
    if len(raw) > MAX_UNCOMPRESSED_XML:
        raise ValueError("Excel XML entry exceeds maximum allowed uncompressed size.")
    if b"<!DOCTYPE" in raw[:4096].upper() or b"<!ENTITY" in raw[:4096].upper():
        raise ValueError("Unsafe XML declarations are not allowed in Excel upload.")
    return ET.fromstring(raw)


def _extract_sheet_rows(raw_bytes: bytes) -> dict[int, dict[int, str]]:
    if not raw_bytes:
        raise ValueError("Uploaded Excel file is empty.")
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ValueError("Excel file exceeds 5 MB limit.")

    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid .xlsx file. Please upload the downloaded Excel (.xlsx) template.") from exc

    with zf_ctx as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("Excel archive contains too many entries.")
        if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_XML:
            raise ValueError("Excel archive uncompressed size exceeds safety limit.")

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst_root = _safe_xml_from_bytes(zf.read("xl/sharedStrings.xml"))
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            for si in sst_root.findall(f"{ns}si"):
                shared_strings.append("".join(t.text or "" for t in si.iter(f"{ns}t")))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                raise ValueError("No worksheet found inside uploaded Excel file.")
            sheet_name = sheets[0]

        sheet_root = _safe_xml_from_bytes(zf.read(sheet_name))
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        rows_out: dict[int, dict[int, str]] = {}

        for row_el in sheet_root.iter(f"{ns}row"):
            row_idx_attr = row_el.attrib.get("r")
            fallback_col = 0
            for c_el in row_el.findall(f"{ns}c"):
                fallback_col += 1
                ref = c_el.attrib.get("r", "")
                m = _CELL_REF_RE.match(ref)
                if m:
                    col_idx = _col_index(m.group(1))
                    row_idx = int(m.group(2))
                else:
                    col_idx = fallback_col
                    row_idx = int(row_idx_attr) if row_idx_attr and row_idx_attr.isdigit() else 0
                if row_idx <= 0:
                    continue

                ctype = c_el.attrib.get("t", "")
                val_str = ""
                if ctype == "inlineStr":
                    is_el = c_el.find(f"{ns}is")
                    if is_el is not None:
                        val_str = "".join(t.text or "" for t in is_el.iter(f"{ns}t"))
                elif ctype == "s":
                    v_el = c_el.find(f"{ns}v")
                    if v_el is not None and v_el.text and v_el.text.isdigit():
                        idx = int(v_el.text)
                        if 0 <= idx < len(shared_strings):
                            val_str = shared_strings[idx]
                elif ctype == "b":
                    v_el = c_el.find(f"{ns}v")
                    val_str = "yes" if (v_el is not None and v_el.text == "1") else "no"
                else:
                    v_el = c_el.find(f"{ns}v")
                    val_str = v_el.text or "" if v_el is not None else ""

                rows_out.setdefault(row_idx, {})[col_idx] = val_str.strip()
        return rows_out


def _normalize_date(raw: str, field_label: str, row_num: int) -> str:
    val = raw.strip()
    if not val:
        return ""
    if _DATE_YMD_RE.match(val):
        try:
            datetime.strptime(val, "%Y-%m-%d")
            return val
        except ValueError as exc:
            raise ValueError(f"Row {row_num}: invalid date '{val}' in {field_label}.") from exc
    m = _DATE_DMY_RE.match(val)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(y, mo, d).strftime("%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"Row {row_num}: invalid date '{val}' in {field_label}.") from exc
    try:
        serial = float(val)
        if 10000 <= serial <= 90000:
            return (_EXCEL_EPOCH + timedelta(days=int(serial))).strftime("%Y-%m-%d")
    except ValueError:
        pass
    raise ValueError(f"Row {row_num}: '{val}' in {field_label} must be YYYY-MM-DD.")


def _parse_bool_flag(raw: str, default: bool = False) -> bool:
    v = raw.strip().lower()
    if not v:
        return default
    if v in ("1", "true", "yes", "y"):
        return True
    if v in ("0", "false", "no", "n"):
        return False
    raise ValueError(f"Invalid yes/no value '{raw}'.")


def _opt_float(raw: str, field_label: str, row_num: int) -> float | None:
    if not raw.strip():
        return None
    try:
        v = float(raw)
        if v < 0:
            raise ValueError()
        return v
    except ValueError as exc:
        raise ValueError(f"Row {row_num}: {field_label} must be a non-negative number.") from exc


def analyze_onboarding_xlsx(
    raw_bytes: bytes,
    *,
    skip_samples: bool = True,
) -> OnboardingAnalysis:
    """Parse entire sheet, collecting all valid rows, row-level errors, and warnings."""
    rows = _extract_sheet_rows(raw_bytes)
    payload = OnboardingPayload()
    analysis = OnboardingAnalysis(payload=payload)

    emp_header_row_idx: int | None = None
    for r_idx in sorted(rows.keys()):
        r_map = rows[r_idx]
        col_a = r_map.get(1, "").strip()
        if col_a.lower().startswith("emp_code"):
            emp_header_row_idx = r_idx
            break
        if col_a in SETTINGS_KEYS:
            payload.settings[col_a] = r_map.get(2, "").strip()

    if "week_off_days" in payload.settings:
        wo_raw = payload.settings["week_off_days"].strip().lower()
        payload.settings["week_off_days"] = WEEK_OFF_MAP.get(wo_raw, wo_raw)

    for t_key in ("shift_start", "shift_end"):
        if payload.settings.get(t_key) and not _TIME_RE.match(payload.settings[t_key]):
            analysis.error_rows.append(
                {"row_num": 0, "emp_code": "-", "field": t_key, "message": f"Setting '{t_key}' must be 24-hour HH:MM."}
            )

    for int_key in (
        "late_grace_minutes",
        "half_day_min_minutes",
        "standard_work_minutes",
        "late_slab_1_minutes",
        "late_slab_2_minutes",
        "late_marks_per_half_lop",
        "auto_half_day_late_minutes",
        "leave_max_carry_forward",
        "notice_period_days",
    ):
        if payload.settings.get(int_key):
            try:
                v = int(float(payload.settings[int_key]))
                if v < 0:
                    raise ValueError()
                payload.settings[int_key] = str(v)
            except ValueError:
                analysis.error_rows.append(
                    {"row_num": 0, "emp_code": "-", "field": int_key, "message": f"Setting '{int_key}' must be a valid non-negative integer."}
                )

    for flt_key in (
        "pl_accrual_per_month",
        "pl_annual_quota",
        "sl_annual_quota",
        "cl_annual_quota",
        "late_slab_1_penalty",
        "late_slab_2_penalty",
    ):
        if payload.settings.get(flt_key):
            try:
                v = float(payload.settings[flt_key])
                if v < 0:
                    raise ValueError()
                payload.settings[flt_key] = str(v)
            except ValueError:
                analysis.error_rows.append(
                    {"row_num": 0, "emp_code": "-", "field": flt_key, "message": f"Setting '{flt_key}' must be a valid non-negative number."}
                )

    shifts_raw = payload.settings.pop("shifts_spec", "")
    if shifts_raw:
        for chunk in shifts_raw.split(","):
            item = chunk.strip()
            if not item:
                continue
            parts = [p.strip() for p in item.split("|")]
            if len(parts) < 3 or not parts[0] or not _TIME_RE.match(parts[1]) or not _TIME_RE.match(parts[2]):
                analysis.error_rows.append(
                    {"row_num": 0, "emp_code": "-", "field": "shifts_spec", "message": f"Shift '{item}' must be Name|HH:MM|HH:MM[|Grace|HalfDay|default]."}
                )
                continue
            grace = int(parts[3]) if len(parts) > 3 and parts[3] else int(payload.settings.get("late_grace_minutes") or 15)
            half_d = int(parts[4]) if len(parts) > 4 and parts[4] else int(payload.settings.get("half_day_min_minutes") or 240)
            is_def = 1 if (len(parts) > 5 and parts[5].lower() == "default") else 0
            payload.shifts.append(
                {
                    "name": parts[0],
                    "start_time": parts[1],
                    "end_time": parts[2],
                    "grace_minutes": grace,
                    "half_day_minutes": half_d,
                    "is_default": is_def,
                }
            )

    holidays_raw = payload.settings.pop("holidays_csv", "")
    if holidays_raw:
        for chunk in holidays_raw.split(","):
            item = chunk.strip()
            if not item:
                continue
            if ":" not in item:
                analysis.error_rows.append(
                    {"row_num": 0, "emp_code": "-", "field": "holidays_csv", "message": f"Holiday '{item}' must be YYYY-MM-DD:Holiday Name."}
                )
                continue
            d_part, h_name = item.split(":", 1)
            try:
                norm_day = _normalize_date(d_part, "holidays_csv", 47)
            except ValueError as exc:
                analysis.error_rows.append({"row_num": 0, "emp_code": "-", "field": "holidays_csv", "message": str(exc)})
                continue
            clean_name = h_name.strip()
            if not clean_name:
                analysis.error_rows.append(
                    {"row_num": 0, "emp_code": "-", "field": "holidays_csv", "message": f"Holiday name missing for '{norm_day}'."}
                )
                continue
            payload.holidays.append((norm_day, clean_name))

    if emp_header_row_idx is None:
        return analysis

    hdr_row = rows[emp_header_row_idx]
    col_map: dict[str, int] = {}
    for ci, raw_hdr in hdr_row.items():
        clean_hdr = raw_hdr.strip().lower().replace("*", "").split("(")[0].strip()
        if clean_hdr:
            col_map[clean_hdr] = ci
    if "emp_code" not in col_map or "full_name" not in col_map:
        analysis.error_rows.append(
            {"row_num": emp_header_row_idx, "emp_code": "-", "field": "header", "message": "Employee table must contain 'emp_code' and 'full_name' columns."}
        )
        return analysis

    seen_codes: set[str] = set()
    seen_emails: set[str] = set()
    sample_sigs = {(s["emp_code"].lower(), s["full_name"].lower(), s["email"].lower()) for s in SAMPLE_EMPLOYEES}

    for r_idx in sorted(k for k in rows.keys() if k > emp_header_row_idx):
        r_map = rows[r_idx]
        if not any(v.strip() for v in r_map.values()):
            continue

        def _get(key: str, default: str = "") -> str:
            ci = col_map.get(key)
            return r_map.get(ci, default).strip() if ci is not None else default

        code = _get("emp_code")
        name = _get("full_name")
        email = _get("email").lower()

        if skip_samples and (code.lower(), name.lower(), email) in sample_sigs:
            payload.skipped_samples += 1
            continue

        row_err = False
        if not code:
            analysis.error_rows.append({"row_num": r_idx, "emp_code": "-", "field": "emp_code", "message": "emp_code is required."})
            row_err = True
        elif code.lower() in seen_codes:
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code, "field": "emp_code", "message": f"Duplicate emp_code '{code}'."})
            row_err = True
        else:
            seen_codes.add(code.lower())

        if not name:
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "full_name", "message": "full_name is required."})
            row_err = True

        if email:
            if not _EMAIL_RE.match(email):
                analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "email", "message": f"Invalid email '{email}'."})
                row_err = True
            elif email in seen_emails:
                analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "email", "message": f"Duplicate email '{email}'."})
                row_err = True
            else:
                seen_emails.add(email)

        emp_type = (_get("employment_type", "full_time") or "full_time").lower()
        if emp_type not in ("full_time", "part_time", "contract", "intern"):
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "employment_type", "message": f"Invalid employment_type '{emp_type}'."})
            row_err = True

        status = (_get("status", "active") or "active").lower()
        if status not in ("active", "inactive"):
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "status", "message": f"Invalid status '{status}'."})
            row_err = True

        self_punch = (_get("self_punch_mode", "inherit") or "inherit").lower()
        if self_punch not in ("inherit", "disabled", "enabled", "field_only"):
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "self_punch_mode", "message": f"Invalid self_punch_mode '{self_punch}'."})
            row_err = True

        portal_role = (_get("portal_role", "employee") or "employee").lower()
        if portal_role == "manager":
            portal_role = "staff"
        if portal_role not in ("employee", "staff", "hr", "admin"):
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "portal_role", "message": f"Invalid portal_role '{portal_role}'."})
            row_err = True

        try:
            monthly_gross = _opt_float(_get("monthly_gross", "0") or "0", "monthly_gross", r_idx) or 0.0
            remote_enabled = 1 if _parse_bool_flag(_get("remote_work_enabled", "no"), False) else 0
            create_login = _parse_bool_flag(_get("create_portal_login", "yes"), True)
            joined_on = _normalize_date(_get("joined_on"), "joined_on", r_idx) or None
            dob = _normalize_date(_get("date_of_birth"), "date_of_birth", r_idx) or None
            anniv = _normalize_date(_get("anniversary"), "anniversary", r_idx) or None
            cpl = _opt_float(_get("custom_pl_accrual"), "custom_pl_accrual", r_idx)
            csl = _opt_float(_get("custom_sl_quota"), "custom_sl_quota", r_idx)
            ccl = _opt_float(_get("custom_cl_quota"), "custom_cl_quota", r_idx)
        except ValueError as exc:
            analysis.error_rows.append({"row_num": r_idx, "emp_code": code or "-", "field": "data", "message": str(exc)})
            row_err = True

        if row_err:
            continue

        emp_dict = {
            "code": code,
            "name": name,
            "email": email or None,
            "phone": _get("phone") or None,
            "department": _get("department") or None,
            "designation": _get("designation") or None,
            "employment_type": emp_type,
            "status": status,
            "joined_on": joined_on,
            "date_of_birth": dob,
            "anniversary": anniv,
            "shift_name": _get("shift_name") or None,
            "manager_code": _get("manager_code") or None,
            "monthly_gross": monthly_gross,
            "bank_name": _get("bank_name") or None,
            "account_holder": _get("account_holder") or None,
            "account_number": _get("account_number") or None,
            "ifsc": _get("ifsc").upper() or None,
            "pan": _get("pan").upper() or None,
            "aadhaar_last4": _get("aadhaar_last4") or None,
            "uan": _get("uan") or None,
            "esic_ip": _get("esic_ip") or None,
            "address": _get("address") or None,
            "emergency_contact": _get("emergency_contact") or None,
            "self_punch_mode": self_punch,
            "remote_work_enabled": remote_enabled,
            "custom_pl_accrual": cpl,
            "custom_sl_quota": csl,
            "custom_cl_quota": ccl,
            "create_portal_login": create_login,
            "portal_role": portal_role,
            "notes": _get("notes") or None,
        }
        payload.employees.append(emp_dict)
        analysis.valid_rows.append(
            {
                "row_num": r_idx,
                "emp_code": code,
                "name": name,
                "email": email or "-",
                "department": emp_dict["department"] or "-",
                "designation": emp_dict["designation"] or "-",
                "monthly_gross": monthly_gross,
                "portal_role": portal_role if create_login else "no login",
                "shift_name": emp_dict["shift_name"] or "Default",
                "manager_code": emp_dict["manager_code"] or "-",
            }
        )

    # Cross-check manager_code and shift_name warnings
    shift_names = {s["name"].strip().lower() for s in payload.shifts}
    for vr in analysis.valid_rows:
        if vr["manager_code"] != "-" and vr["manager_code"].lower() not in seen_codes:
            analysis.warnings.append(f"Row {vr['row_num']} ({vr['emp_code']}): manager_code '{vr['manager_code']}' not found in sheet.")
        if vr["shift_name"] != "Default" and shift_names and vr["shift_name"].lower() not in shift_names:
            analysis.warnings.append(f"Row {vr['row_num']} ({vr['emp_code']}): shift_name '{vr['shift_name']}' not defined in shifts_spec.")

    if payload.skipped_samples:
        analysis.warnings.append(f"{payload.skipped_samples} untouched sample row(s) (EMP001/EMP002) will be skipped.")

    return analysis


def parse_and_validate_onboarding_xlsx(
    raw_bytes: bytes,
    *,
    skip_samples: bool = True,
) -> OnboardingPayload:
    """Parse and strictly validate the ``HRMS_Setup`` .xlsx file (raises ValueError on errors)."""
    analysis = analyze_onboarding_xlsx(raw_bytes, skip_samples=skip_samples)
    if analysis.error_rows:
        first = analysis.error_rows[0]
        raise ValueError(first["message"])
    return analysis.payload
