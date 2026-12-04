"""Single-sheet Organization Setup & Bulk Employee Onboarding Excel (.xlsx) generator & parser.

Generates a styled, self-documented ``HRMS_Setup`` worksheet containing:
- Section A: Step-by-step Setup Guide
- Section B: Organization & HRMS Settings (with Excel dropdown validations)
- Section C: Employee Master Onboarding Table (with Excel dropdown validations + sample rows)

Uses pure Python stdlib (zipfile + xml) matching ``app/services/employees_export.py``
with strict ZIP-bomb, XML entity, and formula-injection guards.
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

# Section B: Settings definitions (key, default, dropdown_csv_or_none, description)
SETTINGS_SPEC: list[tuple[str, str, str | None, str]] = [
    ("org_tagline", "People & Attendance Portal", None, "Subtitle shown on login & header"),
    ("currency_symbol", "₹", "₹,$,€,£,AED", "Currency symbol for payroll & payslips"),
    ("weekly_off_days", "sun", "sun,sat+sun,fri,none", "Weekly off days (sat+sun = Saturday & Sunday)"),
    ("alternate_saturdays_off", "", None, "e.g. 2,4 (leave blank if all Saturdays working or off)"),
    ("default_shift_name", "General Shift", None, "Primary work shift name"),
    ("shift_start", "09:30", None, "24-hr HH:MM shift start time"),
    ("shift_end", "18:30", None, "24-hr HH:MM shift end time"),
    ("late_grace_minutes", "15", None, "Grace period in minutes before late mark"),
    ("half_day_min_minutes", "240", None, "Minimum worked minutes for half-day"),
    (
        "late_arrival_policy",
        "tiered_fine_only",
        "none,record_only,lop_count_only,tiered_fine_only,hybrid_both",
        "Late arrival deduction rule",
    ),
    ("paid_leave_monthly", "1.5", None, "Paid leave accrued per month"),
    ("sick_leave_yearly", "6", None, "Annual sick leave quota"),
    ("casual_leave_yearly", "6", None, "Annual casual leave quota"),
    ("carry_forward_leaves", "no", "no,yes", "Carry forward unused leaves at year end"),
    ("payslip_auto_email", "no", "no,yes", "Auto-email PDF payslips on payroll finalization"),
    ("employee_self_punch", "disabled", "disabled,enabled,field_only", "Mobile self check-in mode"),
    (
        "holidays_csv",
        "2026-01-26:Republic Day, 2026-08-15:Independence Day, 2026-10-02:Gandhi Jayanti",
        None,
        "Comma-separated YYYY-MM-DD:Holiday Name",
    ),
]

SETTINGS_ROW_START = 9
SETTINGS_KEYS = frozenset(item[0] for item in SETTINGS_SPEC)

# Section C: Employee columns (key, header_label, width, dropdown_csv_or_none, allow_custom)
EMPLOYEE_COLS: list[tuple[str, str, int, str | None, bool]] = [
    ("emp_code", "emp_code *", 14, None, True),
    ("full_name", "full_name *", 22, None, True),
    ("email", "email", 26, None, True),
    ("phone", "phone", 16, None, True),
    (
        "department",
        "department",
        20,
        "Engineering,HR & Admin,Sales & Marketing,Finance & Accounts,Operations,Support,Management",
        True,
    ),
    ("designation", "designation", 20, None, True),
    ("employment_type", "employment_type", 17, "full_time,part_time,contract,intern", False),
    ("status", "status", 12, "active,inactive", False),
    ("joined_on", "joined_on (YYYY-MM-DD)", 21, None, True),
    ("date_of_birth", "date_of_birth (YYYY-MM-DD)", 23, None, True),
    ("anniversary", "anniversary (YYYY-MM-DD)", 22, None, True),
    ("monthly_gross", "monthly_gross", 15, None, True),
    ("retention_enabled", "retention_enabled", 18, "no,yes", False),
    ("retention_percent", "retention_percent", 17, None, True),
    ("retention_months", "retention_months", 17, None, True),
    ("create_portal_login", "create_portal_login", 19, "yes,no", False),
    ("portal_role", "portal_role", 14, "employee,manager,hr", False),
    ("notes", "notes", 26, None, True),
]

EMP_SECTION_ROW = 27
EMP_HEADER_ROW = 28
EMP_DATA_START_ROW = 29
EMP_MAX_VALIDATION_ROW = 500

SAMPLE_EMPLOYEES: list[dict[str, str]] = [
    {
        "emp_code": "EMP001",
        "full_name": "Aarav Sharma",
        "email": "aarav.sharma@example.com",
        "phone": "9876543210",
        "department": "Engineering",
        "designation": "Software Engineer",
        "employment_type": "full_time",
        "status": "active",
        "joined_on": "2026-04-01",
        "date_of_birth": "1996-05-14",
        "anniversary": "",
        "monthly_gross": "45000",
        "retention_enabled": "no",
        "retention_percent": "20",
        "retention_months": "3",
        "create_portal_login": "yes",
        "portal_role": "employee",
        "notes": "Sample row - replace or remove before upload",
    },
    {
        "emp_code": "EMP002",
        "full_name": "Priya Verma",
        "email": "priya.verma@example.com",
        "phone": "9876543211",
        "department": "HR & Admin",
        "designation": "HR Executive",
        "employment_type": "full_time",
        "status": "active",
        "joined_on": "2026-04-01",
        "date_of_birth": "1995-11-20",
        "anniversary": "",
        "monthly_gross": "38000",
        "retention_enabled": "no",
        "retention_percent": "20",
        "retention_months": "3",
        "create_portal_login": "yes",
        "portal_role": "manager",
        "notes": "Sample row - replace or remove before upload",
    },
]


@dataclass
class OnboardingPayload:
    settings: dict[str, str] = field(default_factory=dict)
    holidays: list[tuple[str, str]] = field(default_factory=list)
    employees: list[dict[str, Any]] = field(default_factory=list)
    skipped_samples: int = 0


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
    """Build a single-sheet ``HRMS_Setup`` .xlsx template with guide, settings, and dropdowns."""
    rows_xml: list[str] = []

    # Section A: Setup Guide (Rows 1-6)
    rows_xml.append(
        '<row r="1" ht="28" customHeight="1">'
        + _cell_inline(1, 1, "FAKHRI HRMS — ONE-CLICK ORGANIZATION SETUP & EMPLOYEE ONBOARDING TEMPLATE", 1)
        + "</row>"
    )
    guide_lines = [
        "1. Complete Setup Guide: Fill ALL details in this single sheet (HRMS_Setup) — no extra tabs needed.",
        "2. Section B (Rows 9-25): Review Organization & HRMS Settings. Use the cell dropdowns in Column B where provided.",
        "3. Section C (Rows 29+): Enter Employee rows (* emp_code & full_name are required). Dates must be YYYY-MM-DD (e.g. 2026-04-01).",
        "4. Sample Rows (EMP001, EMP002): Replace or delete them before uploading (or keep 'Skip untouched sample rows' checked during upload).",
        "5. Upload: Go to Platform Portal -> + Provision Organization -> upload this .xlsx + Company Logo -> Create Isolated Tenant.",
    ]
    for i, line in enumerate(guide_lines, start=2):
        rows_xml.append(f'<row r="{i}" ht="20" customHeight="1">{_cell_inline(1, i, line, 2)}</row>')

    # Section B Header (Row 7-8)
    rows_xml.append('<row r="7" ht="24" customHeight="1">' + _cell_inline(1, 7, "SECTION B — ORGANIZATION & HRMS SETTINGS", 3) + "</row>")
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
                f'<dataValidation type="list" allowBlank="1" showInputMessage="1" showErrorMessage="1" sqref="B{r}">'
                f'<formula1>"{_xml_esc(dropdown)}"</formula1></dataValidation>'
            )

    # Section C Header (Row 27-28)
    rows_xml.append(
        f'<row r="{EMP_SECTION_ROW}" ht="24" customHeight="1">'
        + _cell_inline(1, EMP_SECTION_ROW, "SECTION C — EMPLOYEE ONBOARDING DATA (* Required Fields)", 3)
        + "</row>"
    )
    hdr_cells = "".join(_cell_inline(ci, EMP_HEADER_ROW, label, 4) for ci, (_, label, _, _, _) in enumerate(EMPLOYEE_COLS, start=1))
    rows_xml.append(f'<row r="{EMP_HEADER_ROW}" ht="24" customHeight="1">{hdr_cells}</row>')

    # Sample Employee Rows (Rows 29-30)
    for idx, sample in enumerate(SAMPLE_EMPLOYEES):
        r = EMP_DATA_START_ROW + idx
        cells = "".join(
            _cell_inline(ci, r, sample.get(col_key, ""), 5)
            for ci, (col_key, _, _, _, _) in enumerate(EMPLOYEE_COLS, start=1)
        )
        rows_xml.append(f'<row r="{r}" ht="20" customHeight="1">{cells}</row>')

    # Employee column dropdown validations (Rows 29-500)
    for ci, (_, _, _, dropdown, allow_custom) in enumerate(EMPLOYEE_COLS, start=1):
        if dropdown:
            col = _col_letter(ci)
            show_err = "0" if allow_custom else "1"
            validations.append(
                f'<dataValidation type="list" allowBlank="1" showInputMessage="1" showErrorMessage="{show_err}" '
                f'sqref="{col}{EMP_DATA_START_ROW}:{col}{EMP_MAX_VALIDATION_ROW}">'
                f'<formula1>"{_xml_esc(dropdown)}"</formula1></dataValidation>'
            )

    cols_xml = "".join(
        f'<col min="{ci}" max="{ci}" width="{max(w, 24 if ci in (1,2,3) else w)}" customWidth="1"/>'
        for ci, (_, _, w, _, _) in enumerate(EMPLOYEE_COLS, start=1)
    )
    # Widen cols 1-3 to comfortably fit Section B Settings Key, Value, Description
    cols_xml = (
        '<col min="1" max="1" width="26" customWidth="1"/>'
        '<col min="2" max="2" width="30" customWidth="1"/>'
        '<col min="3" max="3" width="46" customWidth="1"/>'
        + "".join(
            f'<col min="{ci}" max="{ci}" width="{w}" customWidth="1"/>'
            for ci, (_, _, w, _, _) in enumerate(EMPLOYEE_COLS[3:], start=4)
        )
    )

    merges = [
        '<mergeCell ref="A1:R1"/>',
        '<mergeCell ref="A2:R2"/>',
        '<mergeCell ref="A3:R3"/>',
        '<mergeCell ref="A4:R4"/>',
        '<mergeCell ref="A5:R5"/>',
        '<mergeCell ref="A6:R6"/>',
        '<mergeCell ref="A7:R7"/>',
        '<mergeCell ref="C8:R8"/>',
        f'<mergeCell ref="A{EMP_SECTION_ROW}:R{EMP_SECTION_ROW}"/>',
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

    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="5">
    <font><sz val="10"/><name val="Calibri"/><color rgb="FF1F2937"/></font>
    <font><b/><sz val="13"/><name val="Calibri"/><color rgb="FFFFFFFF"/></font>
    <font><sz val="10"/><name val="Calibri"/><color rgb="FF7C2D12"/></font>
    <font><b/><sz val="11"/><name val="Calibri"/><color rgb="FFFFFFFF"/></font>
    <font><b/><sz val="10"/><name val="Calibri"/><color rgb="FF111827"/></font>
  </fonts>
  <fills count="7">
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
    """Parse first worksheet into {row_num: {col_1based: str_value}} safely."""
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
        total_uncompressed = sum(info.file_size for info in infos)
        if total_uncompressed > MAX_UNCOMPRESSED_XML:
            raise ValueError("Excel archive uncompressed size exceeds safety limit.")

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst_root = _safe_xml_from_bytes(zf.read("xl/sharedStrings.xml"))
            ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
            for si in sst_root.findall(f"{ns}si"):
                parts = [t.text or "" for t in si.iter(f"{ns}t")]
                shared_strings.append("".join(parts))

        sheet_name = "xl/worksheets/sheet1.xml"
        if sheet_name not in zf.namelist():
            sheets = sorted(
                n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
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
                elif ctype == "str":
                    v_el = c_el.find(f"{ns}v")
                    val_str = v_el.text or "" if v_el is not None else ""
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
    # Excel serial date number (e.g. 46113 or 46113.0)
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


def parse_and_validate_onboarding_xlsx(
    raw_bytes: bytes,
    *,
    skip_samples: bool = True,
) -> OnboardingPayload:
    """Parse and strictly validate the single-sheet ``HRMS_Setup`` .xlsx file."""
    rows = _extract_sheet_rows(raw_bytes)
    payload = OnboardingPayload()

    # 1. Parse Section B Settings (any row before Section C header whose col A is a known setting key)
    emp_header_row_idx: int | None = None
    for r_idx in sorted(rows.keys()):
        r_map = rows[r_idx]
        col_a = r_map.get(1, "").strip()
        if col_a.lower().startswith("emp_code"):
            emp_header_row_idx = r_idx
            break
        if col_a in SETTINGS_KEYS:
            payload.settings[col_a] = r_map.get(2, "").strip()

    # Validate & normalize settings
    if "weekly_off_days" in payload.settings:
        wo = payload.settings["weekly_off_days"].lower().replace("+", ",")
        payload.settings["weekly_off_days"] = wo or "sun"
    if "shift_start" in payload.settings and payload.settings["shift_start"]:
        if not _TIME_RE.match(payload.settings["shift_start"]):
            raise ValueError("Setting 'shift_start' must be 24-hour HH:MM (e.g. 09:30).")
    if "shift_end" in payload.settings and payload.settings["shift_end"]:
        if not _TIME_RE.match(payload.settings["shift_end"]):
            raise ValueError("Setting 'shift_end' must be 24-hour HH:MM (e.g. 18:30).")
    for int_key in ("late_grace_minutes", "half_day_min_minutes"):
        if payload.settings.get(int_key):
            try:
                v = int(float(payload.settings[int_key]))
                if v < 0 or v > 1440:
                    raise ValueError()
                payload.settings[int_key] = str(v)
            except ValueError as exc:
                raise ValueError(f"Setting '{int_key}' must be a valid non-negative integer.") from exc
    for flt_key in ("paid_leave_monthly", "sick_leave_yearly", "casual_leave_yearly"):
        if payload.settings.get(flt_key):
            try:
                v = float(payload.settings[flt_key])
                if v < 0 or v > 365:
                    raise ValueError()
                payload.settings[flt_key] = str(v)
            except ValueError as exc:
                raise ValueError(f"Setting '{flt_key}' must be a valid non-negative number.") from exc

    holidays_raw = payload.settings.pop("holidays_csv", "")
    if holidays_raw:
        for chunk in holidays_raw.split(","):
            item = chunk.strip()
            if not item:
                continue
            if ":" not in item:
                raise ValueError(f"Holiday '{item}' must be in YYYY-MM-DD:Holiday Name format.")
            d_part, h_name = item.split(":", 1)
            norm_day = _normalize_date(d_part, "holidays_csv", 25)
            clean_name = h_name.strip()
            if not clean_name:
                raise ValueError(f"Holiday name missing for date '{norm_day}'.")
            payload.holidays.append((norm_day, clean_name))

    if emp_header_row_idx is None:
        return payload

    # 2. Map Employee header columns dynamically (allows column reordering safety)
    hdr_row = rows[emp_header_row_idx]
    col_map: dict[str, int] = {}
    for ci, raw_hdr in hdr_row.items():
        clean_hdr = raw_hdr.strip().lower().replace("*", "").split("(")[0].strip()
        if clean_hdr:
            col_map[clean_hdr] = ci
    if "emp_code" not in col_map or "full_name" not in col_map:
        raise ValueError("Employee table must contain 'emp_code' and 'full_name' columns.")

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

        if not code:
            raise ValueError(f"Row {r_idx}: emp_code is required.")
        if not name:
            raise ValueError(f"Row {r_idx}: full_name is required.")
        if code.lower() in seen_codes:
            raise ValueError(f"Row {r_idx}: duplicate emp_code '{code}' in Excel.")
        seen_codes.add(code.lower())

        if email:
            if not _EMAIL_RE.match(email):
                raise ValueError(f"Row {r_idx}: invalid email '{email}'.")
            if email in seen_emails:
                raise ValueError(f"Row {r_idx}: duplicate email '{email}' in Excel.")
            seen_emails.add(email)

        emp_type = (_get("employment_type", "full_time") or "full_time").lower()
        if emp_type not in ("full_time", "part_time", "contract", "intern"):
            raise ValueError(f"Row {r_idx}: invalid employment_type '{emp_type}'.")

        status = (_get("status", "active") or "active").lower()
        if status not in ("active", "inactive"):
            raise ValueError(f"Row {r_idx}: invalid status '{status}' (use active or inactive).")

        portal_role = (_get("portal_role", "employee") or "employee").lower()
        if portal_role not in ("employee", "manager", "hr"):
            raise ValueError(f"Row {r_idx}: invalid portal_role '{portal_role}'.")

        try:
            monthly_gross = float(_get("monthly_gross", "0") or 0)
            if monthly_gross < 0:
                raise ValueError()
        except ValueError as exc:
            raise ValueError(f"Row {r_idx}: monthly_gross must be a non-negative number.") from exc

        try:
            ret_enabled = 1 if _parse_bool_flag(_get("retention_enabled", "no"), False) else 0
            create_login = _parse_bool_flag(_get("create_portal_login", "yes"), True)
        except ValueError as exc:
            raise ValueError(f"Row {r_idx}: {exc}") from exc

        try:
            ret_pct = float(_get("retention_percent", "20") or 20)
            ret_months = int(float(_get("retention_months", "3") or 3))
        except ValueError as exc:
            raise ValueError(f"Row {r_idx}: invalid retention_percent or retention_months.") from exc

        payload.employees.append(
            {
                "code": code,
                "name": name,
                "email": email or None,
                "phone": _get("phone") or None,
                "department": _get("department") or None,
                "designation": _get("designation") or None,
                "employment_type": emp_type,
                "status": status,
                "joined_on": _normalize_date(_get("joined_on"), "joined_on", r_idx) or None,
                "date_of_birth": _normalize_date(_get("date_of_birth"), "date_of_birth", r_idx) or None,
                "anniversary": _normalize_date(_get("anniversary"), "anniversary", r_idx) or None,
                "monthly_gross": monthly_gross,
                "retention_enabled": ret_enabled,
                "retention_percent": ret_pct,
                "retention_months": ret_months,
                "create_portal_login": create_login,
                "portal_role": portal_role,
                "notes": _get("notes") or None,
            }
        )

    return payload
