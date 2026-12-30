"""Payslip templates, configurable numbering & sequence, All Payslips hub query, and verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from pathlib import Path
from typing import Any

from ..db import Storage, utcnow_iso
from . import orgtime

TEMPLATE_BOOL_FIELDS = (
    "show_logo",
    "show_org_name",
    "show_bank",
    "show_attendance",
    "show_attendance_calendar",
    "show_pf_esi_pt",
    "show_tds",
    "show_deduction_notes",
    "show_deduction_explanation",
    "show_generated_ts",
    "show_downloaded_ts",
    "show_verification_code",
)

HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
SEQ_TOKEN = re.compile(r"\{SEQ(?::(\d+))?\}")


def _clean_hex(value: str | None, fallback: str = "#991b1b") -> str:
    raw = (value or "").strip()
    return raw.lower() if HEX_COLOR.match(raw) else fallback


def list_templates(storage: Storage) -> list[dict[str, Any]]:
    return storage.query(
        "SELECT * FROM payslip_templates ORDER BY is_default DESC, id ASC"
    )


def get_template(storage: Storage, template_id: int) -> dict[str, Any] | None:
    return storage.query_one("SELECT * FROM payslip_templates WHERE id = ?", (template_id,))


def get_default_template(storage: Storage) -> dict[str, Any] | None:
    row = storage.query_one("SELECT * FROM payslip_templates WHERE is_default = 1 LIMIT 1")
    if row is None:
        row = storage.query_one("SELECT * FROM payslip_templates ORDER BY id ASC LIMIT 1")
    return row


def create_template(
    storage: Storage,
    *,
    name: str,
    subtitle: str = "Salary slip",
    brand_color: str = "#991b1b",
    footer_note: str = "",
    logo_filename: str | None = None,
    flags: dict[str, Any] | None = None,
    make_default: bool = False,
    actor: str | None = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Template name is required.")
    if storage.query_one("SELECT id FROM payslip_templates WHERE lower(name) = lower(?)", (clean_name,)):
        raise ValueError(f"A template named '{clean_name}' already exists.")

    now = utcnow_iso()
    f = flags or {}
    bool_vals = [1 if f.get(k, True) else 0 for k in TEMPLATE_BOOL_FIELDS]
    if make_default:
        storage.execute("UPDATE payslip_templates SET is_default = 0")
    cur = storage.execute(
        f"""
        INSERT INTO payslip_templates (
            name, is_default, subtitle, brand_color, footer_note, logo_filename,
            {', '.join(TEMPLATE_BOOL_FIELDS)}, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, {', '.join('?' for _ in TEMPLATE_BOOL_FIELDS)}, ?, ?)
        """,
        (
            clean_name,
            1 if make_default else 0,
            (subtitle or "Salary slip").strip()[:120],
            _clean_hex(brand_color),
            (footer_note or "").strip()[:500],
            logo_filename,
            *bool_vals,
            now,
            now,
        ),
    )
    tid = int(cur.lastrowid)
    storage.audit(actor=actor, action="payslip_template_created", entity="payslip_template", entity_id=tid,
                  detail=f"{clean_name}{' (default)' if make_default else ''}")
    return get_template(storage, tid)  # type: ignore[return-value]


def update_template(
    storage: Storage,
    template_id: int,
    *,
    name: str,
    subtitle: str = "Salary slip",
    brand_color: str = "#991b1b",
    footer_note: str = "",
    logo_filename: str | None = None,
    clear_logo: bool = False,
    flags: dict[str, Any] | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    existing = get_template(storage, template_id)
    if existing is None:
        raise ValueError("Payslip template not found.")
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Template name is required.")
    dup = storage.query_one(
        "SELECT id FROM payslip_templates WHERE lower(name) = lower(?) AND id != ?",
        (clean_name, template_id),
    )
    if dup:
        raise ValueError(f"Another template named '{clean_name}' already exists.")

    f = flags or {}
    bool_vals = [1 if f.get(k, False) else 0 for k in TEMPLATE_BOOL_FIELDS]
    new_logo = None if clear_logo else (logo_filename if logo_filename is not None else existing.get("logo_filename"))
    now = utcnow_iso()
    sets = ", ".join(f"{k} = ?" for k in TEMPLATE_BOOL_FIELDS)
    storage.execute(
        f"""
        UPDATE payslip_templates
        SET name = ?, subtitle = ?, brand_color = ?, footer_note = ?, logo_filename = ?,
            {sets}, updated_at = ?
        WHERE id = ?
        """,
        (
            clean_name,
            (subtitle or "Salary slip").strip()[:120],
            _clean_hex(brand_color),
            (footer_note or "").strip()[:500],
            new_logo,
            *bool_vals,
            now,
            template_id,
        ),
    )
    storage.audit(actor=actor, action="payslip_template_updated", entity="payslip_template", entity_id=template_id,
                  detail=clean_name)
    return get_template(storage, template_id)  # type: ignore[return-value]


def set_default_template(storage: Storage, template_id: int, *, actor: str | None = None) -> dict[str, Any]:
    tpl = get_template(storage, template_id)
    if tpl is None:
        raise ValueError("Payslip template not found.")
    storage.execute("UPDATE payslip_templates SET is_default = 0")
    storage.execute("UPDATE payslip_templates SET is_default = 1, updated_at = ? WHERE id = ?", (utcnow_iso(), template_id))
    storage.audit(actor=actor, action="payslip_template_default", entity="payslip_template", entity_id=template_id,
                  detail=f"Default template set to '{tpl['name']}'")
    return get_template(storage, template_id)  # type: ignore[return-value]


def duplicate_template(storage: Storage, template_id: int, *, actor: str | None = None) -> dict[str, Any]:
    src = get_template(storage, template_id)
    if src is None:
        raise ValueError("Payslip template not found.")
    base_name = f"{src['name']} (Copy)"
    candidate = base_name
    n = 2
    while storage.query_one("SELECT id FROM payslip_templates WHERE lower(name) = lower(?)", (candidate,)):
        candidate = f"{src['name']} (Copy {n})"
        n += 1
    flags = {k: bool(src.get(k, 1)) for k in TEMPLATE_BOOL_FIELDS}
    return create_template(
        storage,
        name=candidate,
        subtitle=src.get("subtitle") or "Salary slip",
        brand_color=src.get("brand_color") or "#991b1b",
        footer_note=src.get("footer_note") or "",
        logo_filename=src.get("logo_filename"),
        flags=flags,
        make_default=False,
        actor=actor,
    )


def delete_template(storage: Storage, template_id: int, *, actor: str | None = None) -> None:
    tpl = get_template(storage, template_id)
    if tpl is None:
        raise ValueError("Payslip template not found.")
    if tpl.get("is_default"):
        raise ValueError("Cannot delete the active default template. Set another template as default first.")
    storage.execute("UPDATE payslips SET template_id = NULL WHERE template_id = ?", (template_id,))
    storage.execute("DELETE FROM payslip_templates WHERE id = ?", (template_id,))
    storage.audit(actor=actor, action="payslip_template_deleted", entity="payslip_template", entity_id=template_id,
                  detail=tpl["name"])


def template_to_branding(tpl: dict[str, Any] | None, *, settings: Any = None) -> dict[str, Any]:
    """Convert a payslip_templates DB row into the branding dict consumed by app/pdf.py."""
    if tpl is None:
        return {
            "template_id": None,
            "template_name": "Standard Corporate",
            "subtitle": "Salary slip",
            "brand": "#991b1b",
            "footer_note": "",
            "logo_filename": None,
            "logo_path": None,
            "logo_url": None,
            "show_logo": True,
            "show_org_name": True,
            "show_bank": True,
            "show_attendance": True,
            "show_attendance_calendar": True,
            "show_pf_esi_pt": True,
            "show_tds": True,
            "show_deduction_notes": True,
            "show_deduction_explanation": True,
            "show_generated_ts": True,
            "show_downloaded_ts": True,
            "show_verification_code": True,
        }
    logo_fn = tpl.get("logo_filename")
    logo_path = None
    logo_url = None
    if logo_fn and settings is not None:
        candidate = Path(settings.data_dir) / "uploads" / "branding" / logo_fn
        if candidate.is_file():
            logo_path = str(candidate)
            logo_url = f"/payslips/logo/{logo_fn}"
    if logo_path is None:
        # Fall back to bundled app icon when show_logo is enabled and no custom logo uploaded
        static_icon = Path(__file__).resolve().parent.parent / "static" / "img" / "icon-192.png"
        if static_icon.is_file():
            logo_path = str(static_icon)
            logo_url = "/static/img/icon-192.png"

    out: dict[str, Any] = {
        "template_id": tpl.get("id"),
        "template_name": tpl.get("name") or "Standard Corporate",
        "subtitle": tpl.get("subtitle") or "Salary slip",
        "brand": _clean_hex(tpl.get("brand_color")),
        "footer_note": tpl.get("footer_note") or "",
        "logo_filename": logo_fn,
        "logo_path": logo_path,
        "logo_url": logo_url,
    }
    for k in TEMPLATE_BOOL_FIELDS:
        out[k] = bool(tpl.get(k, 1))
    return out


# ------------------------------------------------------------------ numbering
def get_numbering_settings(storage: Storage) -> dict[str, Any]:
    fmt = (storage.get_setting("payslip_number_format", "{SEQ}") or "{SEQ}").strip()
    try:
        next_seq = max(1, int(storage.get_setting("payslip_number_next_seq", "1") or "1"))
    except ValueError:
        next_seq = 1
    return {"format": fmt, "next_seq": next_seq}


def save_numbering_settings(storage: Storage, fmt: str, next_seq: int, *, actor: str | None = None) -> dict[str, Any]:
    clean_fmt = (fmt or "{SEQ}").strip()[:60]
    if "{SEQ" not in clean_fmt:
        raise ValueError("Number format must include {SEQ} (or {SEQ:4}) so every payslip gets a unique sequence.")
    if next_seq < 1:
        raise ValueError("Next sequence number must be at least 1.")
    storage.set_setting("payslip_number_format", clean_fmt)
    storage.set_setting("payslip_number_next_seq", str(int(next_seq)))
    storage.audit(actor=actor, action="payslip_numbering_updated", entity="settings",
                  detail=f"format={clean_fmt}, next_seq={next_seq}")
    return {"format": clean_fmt, "next_seq": int(next_seq)}


def format_payslip_number(pattern: str, seq: int, *, period: str, emp_code: str = "") -> str:
    year_str, month_str = (period.split("-", 1) + ["01"])[:2]
    try:
        yr = int(year_str)
        mo = int(month_str)
    except ValueError:
        yr, mo = 2026, 1
    fy_start = yr if mo >= 4 else yr - 1
    fy_str = f"{str(fy_start)[-2:]}-{str(fy_start + 1)[-2:]}"

    out = (pattern or "{SEQ}").strip()
    out = out.replace("{YYYY}", f"{yr:04d}").replace("{YY}", f"{yr % 100:02d}").replace("{MM}", f"{mo:02d}")
    out = out.replace("{FY}", fy_str).replace("{EMP}", (emp_code or "").strip().upper())

    def _repl(match: re.Match) -> str:
        width = int(match.group(1) or 0)
        return f"{seq:0{width}d}" if width > 0 else str(seq)

    out = SEQ_TOKEN.sub(_repl, out)
    return out


def allocate_payslip_number(storage: Storage, *, period: str, emp_code: str = "", in_tx: bool = False) -> str:
    """Atomically allocate the next unique payslip_number using the configured format and sequence."""
    cfg = get_numbering_settings(storage)
    fmt = cfg["format"]
    seq = cfg["next_seq"]
    exec_fn = storage.execute_tx if in_tx else storage.execute
    for _ in range(500):
        candidate = format_payslip_number(fmt, seq, period=period, emp_code=emp_code)
        clash = storage.query_one("SELECT id FROM payslips WHERE payslip_number = ?", (candidate,))
        seq += 1
        if not clash:
            exec_fn(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('payslip_number_next_seq', ?)",
                (str(seq),),
            )
            return candidate
    # Fallback guaranteed unique
    exec_fn(
        "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('payslip_number_next_seq', ?)",
        (str(seq),),
    )
    return f"{candidate}-{utcnow_iso()[-6:]}"


# ------------------------------------------------------------------ verification
def verification_code(settings: Any, slip: dict[str, Any]) -> str:
    """Code printed on the slip. Numbers run 1, 2, 3…, so a number alone must not reveal anyone."""
    from ..platform.auth import derive_key

    if not slip.get("id") or not slip.get("employee_id"):
        return ""  # template preview
    text = f"{slip['id']}|{slip['employee_id']}|{slip.get('period')}"
    digest = hmac.new(derive_key(settings, "payslip-verify"), text.encode("utf-8"), hashlib.sha256).digest()
    code = base64.b32encode(digest).decode("ascii")[:10]
    return f"{code[:5]}-{code[5:]}"


def verify_payslip_public(storage: Storage, settings: Any, number: str, code: str) -> dict[str, Any]:
    """What a visitor without payroll access may learn: details only for a released slip and its own code."""
    found = verify_payslip(storage, number)
    typed = re.sub(r"[^A-Z0-9]", "", (code or "").upper())
    if found.get("found") and found["verdict"] == "valid" and typed:
        expected = verification_code(
            settings, {"id": found["slip_id"], "employee_id": found["employee_id"], "period": found["period"]}
        ).replace("-", "")
        if expected and hmac.compare_digest(typed, expected):
            return found
    return {"found": False, "query": number}


def verify_payslip(storage: Storage, query_str: str) -> dict[str, Any]:
    raw = (query_str or "").strip()
    if not raw:
        return {"found": False, "query": ""}
    # Strip optional prefix like "Payslip no." or "#"
    cleaned = re.sub(r"^(?:payslip\s*(?:no\.?|#)?\s*|#)", "", raw, flags=re.IGNORECASE).strip()
    row = storage.query_one(
        """
        SELECT p.id, p.payslip_number, p.period, p.status AS slip_status, p.created_at, p.updated_at,
               p.finalized_at, p.template_id,
               r.status AS run_status,
               e.id AS employee_id, e.code AS emp_code, e.name AS emp_name, e.department, e.designation,
               t.name AS template_name
        FROM payslips p
        JOIN employees e ON e.id = p.employee_id
        LEFT JOIN payroll_runs r ON r.id = p.run_id
        LEFT JOIN payslip_templates t ON t.id = p.template_id
        WHERE lower(p.payslip_number) = lower(?)
        LIMIT 1
        """,
        (cleaned,),
    )
    if row is None:
        return {"found": False, "query": raw}

    effective = row["slip_status"] or row["run_status"] or "draft"
    if effective in ("finalized", "paid"):
        verdict = "valid"
        verdict_label = "Valid · authentic and finalised"
    elif effective == "on_hold":
        verdict = "on_hold"
        verdict_label = "On hold · not released"
    else:
        verdict = "draft"
        verdict_label = "Draft · not finalised"

    return {
        "found": True,
        "query": raw,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "slip_id": row["id"],
        "payslip_number": row["payslip_number"] or str(row["id"]),
        "employee_id": row["employee_id"],
        "emp_code": row["emp_code"],
        "emp_name": row["emp_name"],
        "department": row["department"] or "—",
        "designation": row["designation"] or "—",
        "period": row["period"],
        "period_label": orgtime.month_label(row["period"]),
        "generated_at": row["finalized_at"] or row["updated_at"] or row["created_at"],
        "template_name": row["template_name"] or "Standard Corporate",
    }


# ------------------------------------------------------------------ all payslips hub
def list_all_payslips(
    storage: Storage,
    *,
    q: str = "",
    period: str = "",
    department: str = "",
    status: str = "",
    template_id: int | None = None,
    sort: str = "period",
    direction: str = "desc",
    page: int = 1,
    per_page: int = 25,
) -> dict[str, Any]:
    where = ["1=1"]
    params: list[Any] = []
    if (storage.get_setting("intern_payslip_mode", "off") or "off").strip().lower() == "off":
        where.append("LOWER(COALESCE(e.employment_type, '')) NOT IN ('intern', 'trainee')")

    if q.strip():
        like = f"%{q.strip()}%"
        where.append("(e.name LIKE ? OR e.code LIKE ? OR p.payslip_number LIKE ? OR CAST(p.id AS TEXT) = ?)")
        params.extend([like, like, like, q.strip()])
    if period.strip():
        where.append("p.period = ?")
        params.append(period.strip())
    if department.strip():
        where.append("e.department = ?")
        params.append(department.strip())
    if status.strip() and status != "all":
        where.append("p.status = ?")
        params.append(status.strip())
    if template_id:
        where.append("p.template_id = ?")
        params.append(int(template_id))

    where_sql = " AND ".join(where)
    sort_map = {
        "period": "p.period",
        "employee": "e.name COLLATE NOCASE",
        "net_pay": "p.net_pay",
        "created_at": "p.updated_at",
        "status": "p.status",
        "number": "p.payslip_number",
    }
    order_col = sort_map.get(sort, "p.period")
    order_dir = "ASC" if direction.lower() == "asc" else "DESC"

    per_page = max(10, min(100, int(per_page)))
    page = max(1, int(page))

    total = int(
        storage.scalar(
            f"""
            SELECT COUNT(*)
            FROM payslips p
            JOIN employees e ON e.id = p.employee_id
            WHERE {where_sql}
            """,
            tuple(params),
        ) or 0
    )
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    offset = (page - 1) * per_page

    rows = storage.query(
        f"""
        SELECT p.*, e.code AS emp_code, e.name AS emp_name, e.department, e.designation,
               r.status AS run_status, t.name AS template_name
        FROM payslips p
        JOIN employees e ON e.id = p.employee_id
        LEFT JOIN payroll_runs r ON r.id = p.run_id
        LEFT JOIN payslip_templates t ON t.id = p.template_id
        WHERE {where_sql}
        ORDER BY {order_col} {order_dir}, p.id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, per_page, offset),
    )

    periods = [r["period"] for r in storage.query("SELECT DISTINCT period FROM payslips ORDER BY period DESC")]
    departments = [r["department"] for r in storage.query(
        "SELECT DISTINCT department FROM employees WHERE department IS NOT NULL AND department != '' ORDER BY department"
    )]

    return {
        "items": rows,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "periods": periods,
        "departments": departments,
    }
