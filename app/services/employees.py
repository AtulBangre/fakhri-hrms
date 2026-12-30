"""Employee records: onboarding, salary structure and face enrolment."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..config import BRAND
from ..db import Storage, utcnow_iso
from ..face import EnrolmentResult, FaceService, FaceServiceError, IdentificationResult
from . import orgtime

logger = logging.getLogger("hrms.employees")

EMPLOYMENT_TYPES = ("full_time", "part_time", "intern", "contract", "trainee")
EMPLOYMENT_LABELS = {
    "full_time": "Full time",
    "part_time": "Part time",
    "intern": "Intern",
    "contract": "Contract",
    "trainee": "Trainee",
}

EDITABLE_FIELDS = (
    "code", "name", "email", "phone", "department", "designation",
    "joined_on", "employment_type", "status", "notes",
    "custom_grace_minutes", "custom_shift_start", "custom_shift_end",
)

#: Personal / bank fields an employee may request to change (approved by HR).
PROFILE_FIELDS = (
    "email", "phone", "address", "bank_name", "account_holder",
    "account_number", "ifsc", "pan", "aadhaar_last4", "emergency_contact",
    "date_of_birth", "anniversary", "uan", "esic_ip",
)


#: Where an employee may punch from (Feature 3). "inherit" follows the global setting.
SELF_PUNCH_MODES = ("inherit", "disabled", "geofence_only", "always_allowed")
SELF_PUNCH_LABELS = {
    "inherit": "Company default",
    "disabled": "Gate kiosk only",
    "geofence_only": "Mobile, inside an allowed location",
    "always_allowed": "Mobile, from anywhere",
}


def self_punch_mode(storage: Storage, employee: dict[str, Any]) -> str:
    """The effective self-punch mode for one employee: their override, else the company setting."""
    own = (employee or {}).get("self_punch_mode") or "inherit"
    if own != "inherit":
        return own
    mode = storage.get_setting("allow_employee_self_punch", "disabled")
    return mode if mode in SELF_PUNCH_MODES[1:] else "disabled"


class ValidationError(ValueError):
    """User-facing validation failure (shown as a form error).

    ``field`` names the form field at fault, when there is one, so the form can be
    re-rendered with the message next to that field (see :mod:`app.forms`).
    """

    def __init__(self, message: str = "", *, field: str | None = None):
        super().__init__(message)
        self.field = field


def default_code_prefix(storage: Storage) -> str:
    """The prefix for a workspace's first employee code (Settings → employee code prefix)."""
    chosen = (storage.get_setting("employee_code_prefix", "") or "").strip().upper()
    if chosen:
        return chosen
    settings = storage.settings
    own = not getattr(settings, "saas_mode", False) or settings.org_name == BRAND["org_name"]
    return "FITS" if own else "EMP"


def letter_ref_prefix(storage: Storage) -> str:
    """Start of the reference on a new letter: the workspace's own choice, else its code prefix."""
    chosen = (storage.get_setting("letter_ref_prefix", "") or "").strip().strip("/").upper()
    if chosen:
        return chosen
    prefix = default_code_prefix(storage)
    return f"{prefix}/HR" if prefix != "EMP" else "HR"


def next_employee_code(storage: Storage, prefix: str | None = None) -> str:
    """Suggest the next code in the workspace's own pattern (``E041`` → ``E042``).

    The pattern is the prefix and width most employees share; ``prefix`` forces one.
    """
    pattern = re.compile(r"^(.*?)(\d+)$")
    groups: dict[str, list[tuple[int, int]]] = {}
    for row in storage.query("SELECT code FROM employees"):
        match = pattern.match(str(row["code"] or "").strip().upper())
        if match:
            groups.setdefault(match.group(1), []).append((int(match.group(2)), len(match.group(2))))
    if prefix is None:
        chosen = (storage.get_setting("employee_code_prefix", "") or "").strip().upper()
        prefix = chosen or (max(groups, key=lambda key: len(groups[key])) if groups else default_code_prefix(storage))
    used = groups.get(prefix.upper(), [])
    highest, width = max(used) if used else (0, 3)
    return f"{prefix}{highest + 1:0{width}d}"


# ------------------------------------------------------------------ queries
def search_clause(q: str | None, columns: tuple[str, ...]) -> tuple[str, list[Any]]:
    """Every word must appear in some column, in any order. ``%`` and ``_`` are plain text."""
    clauses: list[str] = []
    params: list[Any] = []
    for word in (q or "").split():
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append("(" + " OR ".join(f"COALESCE({column}, '') LIKE ? ESCAPE '\\'" for column in columns) + ")")
        params.extend([f"%{escaped}%"] * len(columns))
    return " AND ".join(clauses), params


EMPLOYEE_SORTS = {
    "name": "e.name COLLATE NOCASE", "code": "e.code COLLATE NOCASE", "department": "e.department COLLATE NOCASE",
    "joined": "e.joined_on", "gross": "e.monthly_gross", "face": "e.face_id IS NULL", "status": "e.status",
    "shift": "shift_name COLLATE NOCASE",
}


PROFILE_COMPLETENESS_FIELDS: tuple[tuple[str, str], ...] = (
    ("email", "Email"),
    ("phone", "Phone"),
    ("face_id", "Face"),
    ("department", "Department"),
    ("designation", "Designation"),
    ("joined_on", "Joined date"),
    ("date_of_birth", "DOB"),
    ("bank_name", "Bank name"),
    ("account_number", "Account no."),
    ("ifsc", "IFSC"),
    ("pan", "PAN"),
    ("aadhaar_last4", "Aadhaar"),
    ("address", "Address"),
    ("emergency_contact", "Emergency contact"),
)

_INCOMPLETE_PROFILE_SQL = "(" + " OR ".join(
    f"COALESCE(trim(CAST(e.{col} AS TEXT)), '') = ''" for col, _ in PROFILE_COMPLETENESS_FIELDS
) + ")"


def employee_profile_completeness(emp: dict[str, Any] | None) -> dict[str, Any]:
    """Compute profile completion percentage and missing field labels for an employee."""
    if not emp:
        total = len(PROFILE_COMPLETENESS_FIELDS)
        return {
            "percent": 0,
            "completed": 0,
            "total": total,
            "missing_count": total,
            "missing_keys": [k for k, _ in PROFILE_COMPLETENESS_FIELDS],
            "missing_labels": [lbl for _, lbl in PROFILE_COMPLETENESS_FIELDS],
            "is_complete": False,
        }
    missing_keys: list[str] = []
    missing_labels: list[str] = []
    for key, label in PROFILE_COMPLETENESS_FIELDS:
        val = emp.get(key)
        if val is None or str(val).strip() == "":
            missing_keys.append(key)
            missing_labels.append(label)
    total = len(PROFILE_COMPLETENESS_FIELDS)
    missing_count = len(missing_keys)
    completed = total - missing_count
    percent = int(round((completed * 100.0) / total)) if total else 100
    return {
        "percent": percent,
        "completed": completed,
        "total": total,
        "missing_count": missing_count,
        "missing_keys": missing_keys,
        "missing_labels": missing_labels,
        "is_complete": missing_count == 0,
    }


def department_clause(departments: str | list[str] | None, column: str = "e.department") -> tuple[str, list[Any]]:
    """``("LOWER(TRIM(e.department)) IN (?, ?)", [...])`` for one or several departments."""
    if not departments:
        return "", []
    names = [departments] if isinstance(departments, str) else list(departments)
    names = [str(name).strip().lower() for name in names if str(name).strip()]
    if not names:
        return "", []
    return f"LOWER(TRIM(COALESCE({column}, ''))) IN ({','.join('?' for _ in names)})", names


def _employee_filters(
    storage: Storage,
    q: str | None,
    department: str | None,
    status: str,
    shift_id: str | int | None = None,
    work_mode: str | None = None,
    profile: str | None = None,
) -> tuple[str, list[Any]]:
    """Shared WHERE clause, so a list and its count always agree."""
    clauses: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        clauses.append("e.status = ?")
        params.append(status)
    dept_sql, dept_params = department_clause(department)
    if dept_sql:
        clauses.append(dept_sql)
        params.extend(dept_params)
    if work_mode:
        wm = str(work_mode).strip().lower()
        if wm in ("remote", "wfh"):
            clauses.append("e.remote_work_enabled = 1")
        elif wm in ("office", "onsite", "on_site"):
            clauses.append("COALESCE(e.remote_work_enabled, 0) = 0")
    if profile:
        pf = str(profile).strip().lower()
        if pf == "incomplete":
            clauses.append(_INCOMPLETE_PROFILE_SQL)
        elif pf == "complete":
            clauses.append(f"NOT {_INCOMPLETE_PROFILE_SQL}")
    if shift_id is not None and str(shift_id).strip() and str(shift_id).strip().lower() != "all":
        try:
            sid = int(str(shift_id).strip())
            default_shift = storage.query_one("SELECT id FROM shifts WHERE is_default = 1")
            is_def = default_shift and default_shift["id"] == sid
            if is_def:
                clauses.append("(e.shift_id = ? OR e.shift_id IS NULL)")
                params.append(sid)
            else:
                clauses.append("e.shift_id = ?")
                params.append(sid)
        except ValueError:
            pass
    clause, words = search_clause(q, ("e.name", "e.code", "e.email", "e.phone", "e.designation", "e.department"))
    if clause:
        clauses.append(clause)
        params.extend(words)
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def list_employees(
    storage: Storage,
    *,
    q: str | None = None,
    department: str | None = None,
    shift_id: str | int | None = None,
    work_mode: str | None = None,
    profile: str | None = None,
    status: str = "active",
    limit: int = 50,
    offset: int = 0,
    sort: str = "name",
    direction: str = "asc",
) -> list[dict[str, Any]]:
    where, params = _employee_filters(storage, q, department, status, shift_id, work_mode=work_mode, profile=profile)
    params.extend([limit, offset])
    # Only names from our own table reach the SQL. Blanks stay last in both directions.
    column = EMPLOYEE_SORTS.get(sort, EMPLOYEE_SORTS["name"])
    order = "DESC" if direction == "desc" else "ASC"
    sql = f"""
        SELECT e.*,
               COALESCE(s.name, (SELECT name FROM shifts WHERE is_default = 1 LIMIT 1), 'General Shift') AS shift_name,
               COALESCE(s.start_time, (SELECT start_time FROM shifts WHERE is_default = 1 LIMIT 1), '10:00') AS shift_start,
               COALESCE(s.end_time, (SELECT end_time FROM shifts WHERE is_default = 1 LIMIT 1), '18:30') AS shift_end
        FROM employees e
        LEFT JOIN shifts s ON s.id = e.shift_id
        {where}
        ORDER BY {column.split()[0]} IS NULL, {column} {order}, e.name COLLATE NOCASE
        LIMIT ? OFFSET ?
    """
    return storage.query(sql, params)


def count_employees(
    storage: Storage,
    *,
    status: str = "active",
    q: str | None = None,
    department: str | None = None,
    shift_id: str | int | None = None,
    work_mode: str | None = None,
    profile: str | None = None,
) -> int:
    where, params = _employee_filters(storage, q, department, status, shift_id, work_mode=work_mode, profile=profile)
    return int(storage.scalar(f"SELECT COUNT(*) AS n FROM employees e {where}", params))


def get_employee(storage: Storage, employee_id: int) -> dict[str, Any] | None:
    return storage.query_one("SELECT * FROM employees WHERE id = ?", (employee_id,))


def face_key_for(employee_id: int) -> str:
    return f"emp-{employee_id}"


def get_employee_by_face_key(storage: Storage, external_id: str) -> dict[str, Any] | None:
    """Resolve a face-collection id: ``emp-<id>`` today, the employee code for older enrolments."""
    if external_id.startswith("emp-") and external_id[4:].isdigit():
        return get_employee(storage, int(external_id[4:]))
    return get_employee_by_code(storage, external_id)


def get_employee_by_code(storage: Storage, code: str) -> dict[str, Any] | None:
    return storage.query_one("SELECT * FROM employees WHERE code = ?", (code,))


def require_employee(storage: Storage, employee_id: int) -> dict[str, Any]:
    employee = get_employee(storage, employee_id)
    if employee is None:
        raise ValidationError(f"Employee #{employee_id} not found.")
    return employee


def normalise_department(storage: Storage, value: str | None) -> str | None:
    """``'  sales '`` → ``'Sales'`` when "Sales" already exists (ATT-04)."""
    text = " ".join((value or "").split())
    if not text:
        return None
    existing = storage.query_one(
        "SELECT department FROM employees WHERE department = ? COLLATE NOCASE "
        "GROUP BY department ORDER BY COUNT(*) DESC LIMIT 1",
        (text,),
    )
    return existing["department"] if existing else text


def departments(storage: Storage) -> list[str]:
    rows = storage.query(
        "SELECT DISTINCT department FROM employees WHERE department IS NOT NULL AND department != '' "
        "ORDER BY department COLLATE NOCASE"
    )
    return [row["department"] for row in rows]


def stats(storage: Storage, departments: str | list[str] | None = None) -> dict[str, Any]:
    inc_expr = _INCOMPLETE_PROFILE_SQL.replace("e.", "")
    dept_sql, dept_params = department_clause(departments, "department")
    row = storage.query_one(
        f"""
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END), 0) AS active,
            COALESCE(SUM(CASE WHEN status = 'active' AND remote_work_enabled = 1 THEN 1 ELSE 0 END), 0) AS remote_work,
            COALESCE(SUM(CASE WHEN status = 'active' AND face_id IS NOT NULL THEN 1 ELSE 0 END), 0) AS face_enrolled,
            COALESCE(SUM(CASE WHEN status = 'active' THEN monthly_gross ELSE 0 END), 0) AS monthly_payroll,
            COALESCE(SUM(CASE WHEN status = 'active' AND {inc_expr} THEN 1 ELSE 0 END), 0) AS incomplete_profiles
        FROM employees {"WHERE " + dept_sql if dept_sql else ""}
        """,
        dept_params,
    ) or {}
    total = int(row.get("total") or 0)
    active = int(row.get("active") or 0)
    remote = int(row.get("remote_work") or 0)
    enrolled = int(row.get("face_enrolled") or 0)
    payroll = float(row.get("monthly_payroll") or 0)
    incomplete_profiles = int(row.get("incomplete_profiles") or 0)
    return {
        "total": total,
        "active": active,
        "inactive": total - active,
        "remote_work": remote,
        "face_enrolled": enrolled,
        "missing_face": active - enrolled,
        "monthly_payroll": payroll,
        "incomplete_profiles": incomplete_profiles,
    }


# ------------------------------------------------------- identity & bank (C1)
import re as _re

_PAN = _re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_IFSC = _re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")

# Verhoeff tables (the checksum Aadhaar numbers carry)
_V_D = [[0,1,2,3,4,5,6,7,8,9],[1,2,3,4,0,6,7,8,9,5],[2,3,4,0,1,7,8,9,5,6],[3,4,0,1,2,8,9,5,6,7],
        [4,0,1,2,3,9,5,6,7,8],[5,9,8,7,6,0,4,3,2,1],[6,5,9,8,7,1,0,4,3,2],[7,6,5,9,8,2,1,0,4,3],
        [8,7,6,5,9,3,2,1,0,4],[9,8,7,6,5,4,3,2,1,0]]
_V_P = [[0,1,2,3,4,5,6,7,8,9],[1,5,7,6,2,8,3,0,9,4],[5,8,0,3,7,9,6,1,4,2],[8,9,1,6,0,4,3,5,2,7],
        [9,4,5,3,1,2,6,8,7,0],[4,2,8,6,5,7,3,9,0,1],[2,7,9,3,8,0,6,4,1,5],[7,0,4,6,9,1,3,2,5,8]]


def verhoeff_ok(number: str) -> bool:
    check = 0
    for index, digit in enumerate(reversed(number)):
        check = _V_D[check][_V_P[index % 8][int(digit)]]
    return check == 0


def clean_identity(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise PAN, Aadhaar, IFSC and account number in ``data`` (in place).

    Aadhaar: the full 12-digit number is checked (length + Verhoeff checksum) and
    then **only the last four digits** are kept — the full number is never stored
    (UIDAI rules); the card itself can be uploaded as a KYC document.
    """
    if data.get("pan"):
        pan = str(data["pan"]).strip().upper().replace(" ", "")
        if not _PAN.match(pan):
            raise ValidationError("PAN must look like ABCDE1234F.", field="pan")
        data["pan"] = pan
    if data.get("ifsc"):
        ifsc = str(data["ifsc"]).strip().upper().replace(" ", "")
        if not _IFSC.match(ifsc):
            raise ValidationError("IFSC must look like HDFC0001234 (4 letters, 0, then 6 letters/digits).", field="ifsc")
        data["ifsc"] = ifsc
    if data.get("account_number"):
        account = str(data["account_number"]).replace(" ", "").replace("-", "")
        if not account.isdigit() or not 9 <= len(account) <= 18:
            raise ValidationError("Bank account number must be 9–18 digits.", field="account_number")
        data["account_number"] = account
    aadhaar = str(data.pop("aadhaar", "") or "").replace(" ", "").replace("-", "")
    if aadhaar:
        if not aadhaar.isdigit() or len(aadhaar) != 12 or aadhaar[0] in "01" or not verhoeff_ok(aadhaar):
            raise ValidationError("That Aadhaar number is not valid — check the 12 digits.", field="aadhaar")
        data["aadhaar_last4"] = aadhaar[-4:]
    if data.get("uan"):
        uan = str(data["uan"]).strip().replace(" ", "").replace("-", "")
        if uan and (not uan.isdigit() or len(uan) != 12):
            raise ValidationError("UAN must be a 12-digit number.", field="uan")
        data["uan"] = uan or None
    if data.get("esic_ip"):
        esic = str(data["esic_ip"]).strip().replace(" ", "").replace("-", "")
        if esic and (not esic.isdigit() or not 10 <= len(esic) <= 17):
            raise ValidationError("ESIC Insurance Number must be 10–17 digits.", field="esic_ip")
        data["esic_ip"] = esic or None
    if data.get("date_of_birth"):
        data["date_of_birth"] = _clean_date(str(data["date_of_birth"]), "date_of_birth")
    if data.get("anniversary"):
        data["anniversary"] = _clean_date(str(data["anniversary"]), "anniversary")
    return data


def masked_aadhaar(last4: str | None) -> str:
    return f"XXXX-XXXX-{last4}" if last4 else ""


# ------------------------------------------------------------------ mutation
def _clean_date(value: str | None, field: str | None = None) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError as exc:
        raise ValidationError(f"'{value}' is not a valid date (expected YYYY-MM-DD).", field=field) from exc


def create_employee(storage: Storage, data: dict[str, Any]) -> int:
    name = (data.get("name") or "").strip()
    if not name:
        raise ValidationError("Employee name is required.", field="name")

    code = (data.get("code") or "").strip().upper() or next_employee_code(storage)
    if get_employee_by_code(storage, code):
        raise ValidationError(f"Employee code '{code}' is already used.", field="code")

    employment_type = data.get("employment_type") or "full_time"
    if employment_type not in EMPLOYMENT_TYPES:
        raise ValidationError(f"Unknown employment type '{employment_type}'.")

    gross = float(data.get("monthly_gross") or 0)
    if gross < 0:
        raise ValidationError("Monthly salary cannot be negative.", field="monthly_gross")
    clean_identity(data)

    now = utcnow_iso()
    cursor = storage.execute(
        """
        INSERT INTO employees (code, name, email, phone, department, designation, joined_on,
                               employment_type, status, monthly_gross, notes, created_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            code, name, (data.get("email") or "").strip() or None, (data.get("phone") or "").strip() or None,
            normalise_department(storage, data.get("department")), (data.get("designation") or "").strip() or None,
            _clean_date(data.get("joined_on"), "joined_on"), employment_type,
            data.get("status") or "active", gross, (data.get("notes") or "").strip() or None, now, now,
        ),
    )
    employee_id = int(cursor.lastrowid)

    extra = {field: data[field] for field in PROFILE_FIELDS
             if field not in ("email", "phone") and data.get(field)}
    for field in (
        "shift_id", "manager_id", "custom_pl_accrual", "custom_sl_quota", "custom_cl_quota",
        "self_punch_mode", "remote_work_enabled", "custom_grace_minutes", "custom_shift_start", "custom_shift_end",
        "retention_enabled", "retention_percent", "retention_months",
    ):
        if field in data and data[field] is not None and str(data[field]).strip() != "":
            extra[field] = data[field]
    if extra:
        try:
            update_employee(storage, employee_id, extra)
        except Exception:
            # e.g. an invalid reporting manager: do not leave a half-created employee behind
            storage.execute("DELETE FROM employees WHERE id = ?", (employee_id,))
            raise

    if gross > 0:
        set_salary(
            storage,
            employee_id,
            monthly_gross=gross,
            basic=float(data.get("basic") or 0),
            hra=float(data.get("hra") or 0),
            other_allowances=float(data.get("other_allowances") or 0),
            pf=float(data.get("pf") or 0),
            esi=float(data.get("esi") or 0),
            professional_tax=float(data.get("professional_tax") or 0),
            effective_from=data.get("joined_on") or orgtime.today_str(storage.settings),
            note="Initial salary on joining",
            actor=data.get("_actor"),
            statutory_mode=data.get("statutory_mode") or "fixed",
        )
    return employee_id


def update_employee(storage: Storage, employee_id: int, data: dict[str, Any]) -> None:
    employee = require_employee(storage, employee_id)
    data = clean_identity(dict(data))
    updates: dict[str, Any] = {}

    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            raise ValidationError("Employee name is required.", field="name")
        updates["name"] = name

    if "code" in data:
        code = (data.get("code") or "").strip().upper()
        if not code:
            raise ValidationError("Employee code is required.", field="code")
        clash = get_employee_by_code(storage, code)
        if clash and clash["id"] != employee_id:
            raise ValidationError(f"Employee code '{code}' is already used.", field="code")
        if code != employee["code"] and employee.get("face_id") and not employee.get("face_key"):
            raise ValidationError(
                "This person's face was enrolled under the old code. Remove the face enrolment (or re-enrol it) "
                "before changing the code, otherwise the gate scanner can no longer find them."
            )
        updates["code"] = code

    if "self_punch_mode" in data and data["self_punch_mode"] not in SELF_PUNCH_MODES:
        raise ValidationError("Unknown self-punch mode.")
    if "employment_type" in data and data["employment_type"] not in EMPLOYMENT_TYPES:
        raise ValidationError(f"Unknown employment type '{data['employment_type']}'.")
    if "status" in data and data["status"] not in ("active", "inactive"):
        raise ValidationError("Status must be active or inactive.")

    text_fields = ("department", "designation", "employment_type", "status", "notes",
                   "self_punch_mode") + PROFILE_FIELDS
    for field in text_fields:
        if field in data:
            value = data[field]
            text = (value or "").strip() or None if isinstance(value, str) or value is None else value
            if field == "ifsc" and isinstance(text, str):
                text = text.upper()
            if field == "department":
                text = normalise_department(storage, text)
            updates[field] = text

    if "joined_on" in data:
        updates["joined_on"] = _clean_date(data.get("joined_on"), "joined_on")

    if "shift_id" in data:
        sid = data["shift_id"]
        updates["shift_id"] = int(sid) if sid is not None and str(sid).strip() != "" else None

    if "manager_id" in data:
        mid = data["manager_id"]
        if mid is not None and str(mid).strip() != "":
            mid_val = int(mid)
            if mid_val == employee_id:
                raise ValidationError("An employee cannot be their own reporting manager.", field="manager_id")
            manager = get_employee(storage, mid_val)
            if manager is None:
                raise ValidationError("The selected reporting manager does not exist.", field="manager_id")
            if manager.get("status") != "active" and mid_val != employee.get("manager_id"):
                raise ValidationError(f"{manager['name']} is inactive and cannot be a reporting manager.")
            # walk up the chain: A reports to B reports to A would leave leave requests nowhere to go
            seen = {employee_id}
            cursor_id: int | None = mid_val
            while cursor_id is not None:
                if cursor_id in seen:
                    raise ValidationError(
                        f"{manager['name']} already reports (directly or indirectly) to this employee."
                    )
                seen.add(cursor_id)
                row = storage.query_one("SELECT manager_id FROM employees WHERE id = ?", (cursor_id,))
                cursor_id = int(row["manager_id"]) if row and row.get("manager_id") else None
            updates["manager_id"] = mid_val
        else:
            updates["manager_id"] = None

    for qfield in ("custom_pl_accrual", "custom_sl_quota", "custom_cl_quota"):
        if qfield in data:
            val = data[qfield]
            updates[qfield] = float(val) if val is not None and str(val).strip() != "" else None

    if "remote_work_enabled" in data:
        rwe = data["remote_work_enabled"]
        updates["remote_work_enabled"] = 1 if rwe in (1, "1", True, "true", "on") else 0

    if "custom_grace_minutes" in data:
        cgm = data["custom_grace_minutes"]
        if cgm is not None and str(cgm).strip() != "":
            try:
                cgm_val = int(cgm)
                if cgm_val < 0 or cgm_val > 720:
                    raise ValidationError("Custom grace period must be between 0 and 720 minutes.", field="custom_grace_minutes")
                updates["custom_grace_minutes"] = cgm_val
            except ValueError as exc:
                if isinstance(exc, ValidationError):
                    raise
                raise ValidationError("Custom grace minutes must be a valid number.", field="custom_grace_minutes") from exc
        else:
            updates["custom_grace_minutes"] = None

    if "custom_shift_start" in data:
        css = data["custom_shift_start"]
        updates["custom_shift_start"] = str(css).strip() if css and str(css).strip() else None

    if "custom_shift_end" in data:
        cse = data["custom_shift_end"]
        updates["custom_shift_end"] = str(cse).strip() if cse and str(cse).strip() else None

    if "retention_enabled" in data:
        re = data["retention_enabled"]
        updates["retention_enabled"] = 1 if re in (1, "1", True, "true", "on") else 0

    if "retention_percent" in data:
        rp = data["retention_percent"]
        if rp is not None and str(rp).strip() != "":
            try:
                rp_val = float(rp)
                if rp_val < 0 or rp_val > 100:
                    raise ValidationError("Retention percentage must be between 0 and 100.", field="retention_percent")
                updates["retention_percent"] = rp_val
            except ValueError as exc:
                if isinstance(exc, ValidationError):
                    raise
                raise ValidationError("Retention percentage must be a valid number.", field="retention_percent") from exc

    if "retention_months" in data:
        rm = data["retention_months"]
        if rm is not None and str(rm).strip() != "":
            try:
                rm_val = int(rm)
                if rm_val < 1 or rm_val > 60:
                    raise ValidationError("Retention months must be between 1 and 60.", field="retention_months")
                updates["retention_months"] = rm_val
            except ValueError as exc:
                if isinstance(exc, ValidationError):
                    raise
                raise ValidationError("Retention months must be an integer.", field="retention_months") from exc

    if not updates:
        return

    updates["updated_at"] = utcnow_iso()
    assignments = ", ".join(f"{key} = ?" for key in updates)
    storage.execute(
        f"UPDATE employees SET {assignments} WHERE id = ?", (*updates.values(), employee_id)
    )

    if updates.get("name") or updates.get("code"):
        storage.audit(
            actor=data.get("_actor"), action="update_employee", entity="employee", entity_id=employee_id,
            detail=f"{employee['code']} → {updates.get('code', employee['code'])}",
        )


def set_status(storage: Storage, employee_id: int, status: str, *, actor: str | None = None) -> None:
    if status not in ("active", "inactive"):
        raise ValidationError("Status must be active or inactive.")
    storage.execute(
        "UPDATE employees SET status = ?, updated_at = ? WHERE id = ?",
        (status, utcnow_iso(), employee_id),
    )
    if status == "inactive":
        # their portal login goes too, and any open session ends now (SEC-05);
        # reactivating leaves it off — HR re-enables it from the employee page
        storage.execute(
            "UPDATE users SET active = 0, session_version = session_version + 1 WHERE employee_id = ?",
            (employee_id,),
        )
    storage.audit(actor=actor, action="set_employee_status", entity="employee", entity_id=employee_id, detail=status)


def delete_employee(storage: Storage, employee_id: int, *, actor: str | None = None,
                    settings: Any = None, face_service: Any = None) -> None:
    """Delete an employee and everything attached to them — rows, files and face template.

    Refused once the person is on a finalised or paid payslip: those are statutory
    records, so mark the employee inactive instead (EMP-03).
    """
    from ..uploads import delete_file

    employee = require_employee(storage, employee_id)
    on_record = storage.query_one(
        "SELECT p.period FROM payslips p JOIN payroll_runs r ON r.id = p.run_id "
        "WHERE p.employee_id = ? AND r.status IN ('finalized','paid') LIMIT 1",
        (employee_id,),
    )
    if on_record:
        raise ValidationError(
            f"{employee['name']} is on a finalised payslip ({on_record['period']}) — those are statutory records. "
            "Mark the employee inactive instead of deleting."
        )

    files = []
    if settings is not None:
        files += [("documents", r["stored_name"]) for r in storage.query(
            "SELECT stored_name FROM documents WHERE employee_id = ?", (employee_id,))]
        files += [("receipts", r["receipt_name"]) for r in storage.query(
            "SELECT receipt_name FROM expense_claims WHERE employee_id = ? AND receipt_name IS NOT NULL", (employee_id,))]
        files += [("selfies", r["selfie_name"]) for r in storage.query(
            "SELECT selfie_name FROM field_checks WHERE employee_id = ? AND selfie_name IS NOT NULL", (employee_id,))]
        files += [("proofs", r["proof_name"]) for r in storage.query(
            "SELECT proof_name FROM tax_declarations WHERE employee_id = ? AND proof_name IS NOT NULL", (employee_id,))]
        # face photos and gate snapshots are biometric data: they go with the person
        if employee.get("photo_filename"):
            files.append(("avatars", employee["photo_filename"]))
        for r in storage.query(
            "SELECT punch_in_photo, punch_out_photo FROM attendance WHERE employee_id = ?", (employee_id,)
        ):
            files += [("punches", name) for name in (r["punch_in_photo"], r["punch_out_photo"]) if name]
        for r in storage.query(
            "SELECT attachments FROM leave_requests WHERE employee_id = ? AND attachments IS NOT NULL", (employee_id,)
        ):
            try:
                items = json.loads(r["attachments"] or "[]")
            except ValueError:
                items = []
            files += [("leave", item["stored_name"]) for item in items
                      if isinstance(item, dict) and item.get("stored_name")]

    for table in ("attendance", "leave_requests", "salary_revisions", "payslips"):
        storage.execute(f"DELETE FROM {table} WHERE employee_id = ?", (employee_id,))
    storage.execute("DELETE FROM employees WHERE id = ?", (employee_id,))  # cascades the rest

    for kind, name in files:
        delete_file(settings, kind, name)
    if face_service is not None and employee.get("face_id"):
        try:
            face_service.delete_face(employee["face_id"])
        except Exception:  # noqa: BLE001 - best effort: the row is gone either way
            logger.warning("could not delete face template %s for deleted employee %s",
                           employee["face_id"], employee_id)
    storage.audit(actor=actor, action="delete_employee", entity="employee", entity_id=employee_id,
                  detail=f"{employee['code']} {employee['name']}")


# ------------------------------------------------------------------- salary
def set_salary(
    storage: Storage,
    employee_id: int,
    *,
    monthly_gross: float,
    basic: float = 0.0,
    hra: float = 0.0,
    other_allowances: float = 0.0,
    pf: float = 0.0,
    esi: float = 0.0,
    professional_tax: float = 0.0,
    effective_from: str | None = None,
    note: str | None = None,
    actor: str | None = None,
    statutory_mode: str = "fixed",
) -> dict[str, Any]:
    require_employee(storage, employee_id)
    if monthly_gross < 0:
        raise ValidationError("Monthly salary cannot be negative.", field="monthly_gross")
    if statutory_mode not in ("fixed", "auto"):
        raise ValidationError("PF/ESI mode must be 'fixed' or 'auto'.")
    effective_from = _clean_date(effective_from, "effective_from") or orgtime.today_str(storage.settings)
    now = utcnow_iso()

    storage.execute(
        """
        INSERT INTO salary_revisions (employee_id, monthly_gross, basic, hra, other_allowances, pf, esi,
                                      professional_tax, effective_from, note, created_by, created_at,
                                      statutory_mode)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (employee_id, monthly_gross, basic, hra, other_allowances, pf, esi, professional_tax,
         effective_from, note, None, now, statutory_mode),
    )
    # Update employee's active monthly gross: only if this revision is active as of today
    today_str = orgtime.today_str(storage.settings)
    active_rev = storage.query_one(
        "SELECT monthly_gross FROM salary_revisions WHERE employee_id = ? AND effective_from <= ? "
        "ORDER BY effective_from DESC, id DESC LIMIT 1",
        (employee_id, today_str),
    )
    if active_rev is not None:
        current_gross = float(active_rev["monthly_gross"])
    else:
        existing_emp = get_employee(storage, employee_id)
        existing_gross = float((existing_emp or {}).get("monthly_gross") or 0)
        current_gross = existing_gross if existing_gross > 0 else monthly_gross
    storage.execute(
        "UPDATE employees SET monthly_gross = ?, updated_at = ? WHERE id = ?",
        (current_gross, now, employee_id),
    )
    storage.audit(
        actor=actor, action="set_salary", entity="employee", entity_id=employee_id,
        detail=f"gross={monthly_gross:.2f} from {effective_from}",
    )
    revision = storage.query_one(
        "SELECT * FROM salary_revisions WHERE employee_id = ? ORDER BY id DESC LIMIT 1", (employee_id,)
    )
    assert revision is not None
    return revision


def salary_history(storage: Storage, employee_id: int) -> list[dict[str, Any]]:
    return storage.query(
        "SELECT * FROM salary_revisions WHERE employee_id = ? ORDER BY effective_from DESC, id DESC",
        (employee_id,),
    )


# -------------------------------------------------------------- face enrolment
class DuplicateFaceError(ValidationError):
    """The photo matches a face already enrolled for another employee (one face, one account)."""

    def __init__(self, name: str, code: str):
        self.name, self.code = name, code
        super().__init__(
            f"This face is already registered to {name} ({code}). "
            "A single face cannot be registered across multiple accounts."
        )


@dataclass(slots=True)
class FaceResolution:
    """Who the kiosk may treat this scan as, using current templates only."""

    employee: dict[str, Any] | None
    similarity: float | None = None
    #: Why nobody: no_candidates, stale_only, below_threshold or ambiguous
    reason: str | None = None


def resolve_face_match(storage: Storage, result: IdentificationResult) -> FaceResolution:
    """Apply threshold + margin over each employee's **current** template.

    Old templates cannot always be deleted, and row ids can be reused, so an
    ``external_id`` alone can point at the wrong person. Only the HRMS knows which
    template is current, so the final call on identity is made here.
    """
    candidates = list(result.candidates or [])
    if not candidates and result.external_id:
        candidates = [
            {"external_id": result.external_id, "face_id": result.face_id, "similarity": result.similarity}
        ]
    if not candidates or result.threshold is None:
        return FaceResolution(employee=None, reason="no_candidates")

    best_per_employee: dict[int, tuple[dict[str, Any], float]] = {}
    for candidate in candidates:
        key, similarity = candidate.get("external_id"), candidate.get("similarity")
        if not key or similarity is None:
            continue
        owner = get_employee_by_face_key(storage, key)
        if owner is None or not owner.get("face_id") or owner["face_id"] != candidate.get("face_id"):
            continue
        if owner["id"] not in best_per_employee or float(similarity) > best_per_employee[owner["id"]][1]:
            best_per_employee[owner["id"]] = (owner, float(similarity))

    ranked = sorted(best_per_employee.values(), key=lambda item: item[1], reverse=True)
    above = max(float(c.get("similarity") or 0.0) for c in candidates) >= float(result.threshold)
    if not ranked:
        return FaceResolution(employee=None, reason="stale_only" if above else "below_threshold")
    employee, similarity = ranked[0]
    if similarity < float(result.threshold):
        return FaceResolution(employee=None, reason="stale_only" if above else "below_threshold")
    if len(ranked) > 1 and similarity - ranked[1][1] < result.margin:
        return FaceResolution(employee=None, reason="ambiguous")
    return FaceResolution(employee=employee, similarity=similarity)


def face_owner_conflict(storage: Storage, face_service: FaceService, employee_id: int,
                        image_bytes: bytes) -> dict[str, Any] | None:
    """The *other* employee this face already belongs to, if any (Feature 1).

    Every candidate the Face API scores at or above its own match threshold is
    checked — not just the best one — so a second account hiding behind the
    employee's own template is still caught. Stale templates are ignored: one whose
    key maps to no employee, or to an employee whose current template is different.
    """
    result = face_service.identify(image_bytes, timeout=15.0)
    threshold = result.threshold
    if threshold is None:  # no face in the photo, so nothing to compare
        return None
    candidates = list(result.candidates or [])
    if result.matched and result.external_id and not any(
        c.get("external_id") == result.external_id for c in candidates
    ):
        candidates.append(
            {"external_id": result.external_id, "similarity": result.similarity, "face_id": result.face_id}
        )
    for candidate in candidates:
        similarity = candidate.get("similarity")
        key = candidate.get("external_id")
        if not key or similarity is None or float(similarity) < float(threshold):
            continue
        owner = get_employee_by_face_key(storage, key)
        if owner is None:
            logger.warning("face template %s matches an enrolment photo but has no employee", key)
            continue
        if candidate.get("face_id") and candidate["face_id"] != owner.get("face_id"):
            logger.warning("stale face template for %s matches an enrolment photo; ignoring it", key)
            continue
        if owner["id"] != employee_id:
            return owner
    return None


def enrol_face(
    storage: Storage,
    face_service: FaceService,
    employee_id: int,
    image_bytes: bytes,
    *,
    actor: str | None = None,
) -> EnrolmentResult:
    """Register (or re-register) an employee's face in the Face API collection."""
    employee = require_employee(storage, employee_id)
    conflict = face_owner_conflict(storage, face_service, employee_id, image_bytes)
    if conflict:
        storage.audit(actor=actor, action="enrol_face_duplicate", entity="employee", entity_id=employee_id,
                      detail=f"matches {conflict['code']}")
        raise DuplicateFaceError(conflict["name"], conflict["code"])
    if employee.get("face_id"):
        # Re-enrolment: drop the old template first so one person cannot match twice.
        try:
            face_service.delete_face(employee["face_id"])
        except FaceServiceError:  # pragma: no cover - best effort cleanup
            pass

    # The template is keyed by the row id, not the editable employee code, so a
    # code change can never orphan it (EMP-01).
    key = face_key_for(employee_id)
    result = face_service.enrol_face(image_bytes, external_id=key)

    # Save the enrolled profile photo on disk for kiosk cards and profile display.
    photo_name = None
    try:
        from ..config import Settings
        from ..uploads import save_upload, delete_file
        app_settings = getattr(storage, "settings", None) or getattr(storage, "_settings", None) or Settings()
        stored = save_upload(app_settings, "avatars", image_bytes, original_name=f"avatar_{employee_id}.jpg")
        photo_name = stored.stored_name
        # Delete old photo file if one existed
        if employee.get("photo_filename"):
            try:
                delete_file(app_settings, "avatars", employee["photo_filename"])
            except Exception:
                pass
    except Exception as exc:
        logger.warning("could not save avatar file for employee %s: %s", employee_id, exc)

    storage.execute(
        "UPDATE employees SET face_id = ?, face_key = ?, face_enrolled_at = ?, photo_filename = COALESCE(?, photo_filename), updated_at = ? WHERE id = ?",
        (result.face_id, key, utcnow_iso(), photo_name, utcnow_iso(), employee_id),
    )
    storage.audit(actor=actor, action="enrol_face", entity="employee", entity_id=employee_id,
                  detail=f"face_id={result.face_id} score={result.det_score} photo={photo_name}")
    return result


def unenrol_face(
    storage: Storage, face_service: FaceService, employee_id: int, *, actor: str | None = None
) -> bool:
    employee = require_employee(storage, employee_id)
    removed = False
    if employee.get("face_id"):
        removed = face_service.delete_face(employee["face_id"])
    if employee.get("photo_filename"):
        try:
            from ..config import Settings
            from ..uploads import delete_file
            app_settings = getattr(storage, "settings", None) or getattr(storage, "_settings", None) or Settings()
            delete_file(app_settings, "avatars", employee["photo_filename"])
        except Exception:
            pass
    storage.execute(
        "UPDATE employees SET face_id = NULL, face_key = NULL, face_enrolled_at = NULL, photo_filename = NULL, updated_at = ? WHERE id = ?",
        (utcnow_iso(), employee_id),
    )
    storage.audit(actor=actor, action="unenrol_face", entity="employee", entity_id=employee_id)
    return removed


def employees_missing_face(storage: Storage) -> list[dict[str, Any]]:
    return storage.query(
        "SELECT id, code, name, department FROM employees "
        "WHERE status = 'active' AND (face_id IS NULL OR face_id = '') ORDER BY name COLLATE NOCASE"
    )
