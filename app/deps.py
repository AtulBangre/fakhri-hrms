"""Shared FastAPI dependencies, Jinja setup and small view helpers."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import __version__, numfmt
from .auth import SessionUser, current_user, get_session
from .config import BRAND, SETTING_OPTION_LABELS, Settings
from .db import Storage
from .face import FaceService
from .icons import icon
from .navigation import back_query, back_to, return_field, safe_return
from .services import orgtime

logger = logging.getLogger("hrms.web")

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def get_settings_dep(request: Request) -> Settings:
    return getattr(request.state, "tenant_settings", None) or request.app.state.settings


def get_client_ip(request: Request) -> str:
    """The caller's IP address, safe to use for lockouts and rate limits.

    Never read ``X-Forwarded-For`` here: its left-most entry is whatever the client
    typed, so trusting it lets anyone pick a fresh "IP" per request and walk past
    every lockout. Uvicorn runs with ``--proxy-headers --forwarded-allow-ips=<proxy>``
    (see ``docker-entrypoint.sh`` / ``deploy/hrms.service``), which already rewrites
    ``request.client.host`` to the real address *only* when the request came through
    a trusted proxy.
    """
    return request.client.host if request.client and request.client.host else "unknown"


def get_storage(request: Request) -> Storage:
    return getattr(request.state, "tenant_storage", None) or request.app.state.storage


def get_face(request: Request) -> FaceService:
    face = request.app.state.face
    col = get_face_collection(request)
    if hasattr(face, "for_collection"):
        return face.for_collection(col)
    return face


def get_face_collection(request: Request) -> str:
    tenant = getattr(request.state, "tenant", None)
    if tenant and tenant.get("face_collection"):
        return str(tenant["face_collection"])
    return get_settings_dep(request).face_collection


# ------------------------------------------------------------------- filters
def money(value: Any, symbol: str = "₹") -> str:
    """₹ amount with Indian grouping (₹1,23,456); paise shown only when present."""
    return numfmt.inr(value, symbol)


def money2(value: Any, symbol: str = "₹") -> str:
    """₹ amount that always shows paise (₹1,23,456.00), for ledgers and statements."""
    return numfmt.inr(value, symbol, paise="always")


def number(value: Any, decimals: int = 0) -> str:
    """Counts and quantities with Indian grouping; 0.5 days stays 0.5."""
    return numfmt.number(value, decimals)


def plain(value: Any) -> str:
    """A number for an ``<input>``: no thousands separators, no trailing ``.0``."""
    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return ""
    return f"{amount:.2f}".rstrip("0").rstrip(".") if amount % 1 else f"{amount:.0f}"


def nice_date(value: Any, fmt: str = "%d %b %Y") -> str:
    if not value:
        return "—"
    if isinstance(value, (date, datetime)):
        return value.strftime(fmt)
    text = str(value)
    for candidate in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[: len(candidate) + 2].strip(), candidate).strftime(fmt)
        except ValueError:
            continue
    try:
        return date.fromisoformat(text[:10]).strftime(fmt)
    except ValueError:
        return text


def initials(value: Any) -> str:
    """Two-letter monogram that tolerates a SessionUser, a row dict or a string."""
    if value is None:
        return "?"
    name = getattr(value, "display_name", None) or getattr(value, "name", None)
    if name is None and isinstance(value, dict):
        name = value.get("display_name") or value.get("name")
    if name is None:
        name = getattr(value, "username", None) or str(value)
    parts = [part for part in str(name).split() if part]
    return "".join(part[0].upper() for part in parts[:2]) or "?"


#: Attendance marks (ui-ux.md 5.2): one colour per state, always shown with its letter or label.
#: Accepts an attendance status or a monthly-register cell class (which also tells paid from unpaid leave).
_MARKS = {
    orgtime.STATUS_PRESENT: "mark-p",
    orgtime.STATUS_ABSENT: "mark-a",
    orgtime.STATUS_HALF_DAY: "mark-h",
    orgtime.STATUS_LEAVE: "mark-l",
    orgtime.STATUS_WEEK_OFF: "mark-off",
    orgtime.STATUS_HOLIDAY: "mark-off",
    "half_paid": "mark-h",
    "half_unpaid": "mark-h",
    "leave_paid": "mark-l",
    "leave_unpaid": "mark-u",
    "unpaid_leave": "mark-u",
}


def status_mark(status: str | None) -> str:
    """``present`` → ``mark-p``; pending, future and not-employed days get ``mark-none``."""
    return _MARKS.get(str(status or ""), "mark-none")


#: The letter shown inside a mark (ui-ux.md 5.2). Colour is never the only signal.
_LETTERS = {
    "mark-p": "P", "mark-a": "A", "mark-h": "H", "mark-l": "L", "mark-u": "U", "mark-off": "–",
}


def status_letter(status: str | None) -> str:
    """``present`` → ``P``; ``half_day`` → ``H``; unpaid leave → ``U``; off days → ``–``; not marked → ``·``."""
    if status in (orgtime.STATUS_NOT_EMPLOYED, "not_employed"):
        return ""
    return _LETTERS.get(status_mark(status), "·")


def status_chip(status: str | None) -> str:
    """CSS class for an attendance status chip, coloured by its mark."""
    if status in (orgtime.STATUS_PENDING, orgtime.STATUS_NOT_EMPLOYED):
        return "chip chip-ghost"
    mark = status_mark(status)
    return "chip" if mark == "mark-none" else f"chip {mark}"


#: What each leave request status means, in words people use.
LEAVE_STATUS_LABELS = {
    "pending_manager": "Awaiting manager",
    "pending": "Awaiting HR",
    "approved": "Approved",
    "rejected": "Rejected",
    "cancelled": "Cancelled",
}


def leave_status(status: str | None) -> str:
    return LEAVE_STATUS_LABELS.get(status or "", (status or "").replace("_", " ").capitalize())


#: Stored status codes keep their original spelling; people see Indian English labels.
STATUS_LABELS = {
    **LEAVE_STATUS_LABELS,
    "finalized": "Finalised",
    "finalised": "Finalised",
    "canceled": "Cancelled",
    "on_hold": "On hold",
    "half_day": "Half day",
    "week_off": "Weekly off",
    "not_employed": "Not employed",
    "declared": "Awaiting HR",
    "requested": "Requested",
    "settled": "Settled",
    "withdrawn": "Withdrawn",
    "active": "Active",
    "inactive": "Inactive",
    "closed": "Closed",
    "open": "Open",
    "draft": "Draft",
    "paid": "Paid",
    "sent": "Sent",
    "failed": "Failed",
    "queued": "Queued",
    "verified": "Verified",
    "completed": "Completed",
}


def status_label(status: str | None) -> str:
    """``finalized`` → ``Finalised``, ``on_hold`` → ``On hold`` (anything else: tidy capitalised)."""
    key = str(status or "")
    return STATUS_LABELS.get(key, key.replace("_", " ").capitalize())


#: Messages a link may ask for. Free text in the address could make the app "say" anything.
URL_NOTICES = {
    "paid": "Thank you. Your payment is received and the invoice is listed below.",
    "kiosk-only": "This login can only mark attendance.",
}


def month_name(period: str | None) -> str:
    """``2026-12`` → ``Dec 2026`` (kept on one line)."""
    try:
        return datetime.strptime(str(period or "")[:7], "%Y-%m").strftime("%b\u00a0%Y")
    except ValueError:
        return str(period or "")


def option_label(key: str, option: str) -> str:
    """Readable text for one choice of a settings list."""
    return SETTING_OPTION_LABELS.get((key, option)) or SETTING_OPTION_LABELS.get(("", option)) or \
        option.replace("_", " ").capitalize()


def setting_hint(key: str, kind: str, text: str) -> str:
    """The help text with the stored words (``lop_count_only``) replaced by what the list shows."""
    if kind.startswith("select:"):
        for option in kind[7:].split("|"):
            text = re.sub(rf"(^|· |\. ){re.escape(option)} = ", lambda m: f"{m[1]}{option_label(key, option)}: ", text)
    return text


templates.env.globals["option_label"] = option_label
templates.env.globals["setting_hint"] = setting_hint
templates.env.filters.update(
    {
        "month_name": month_name,
        "leave_status": leave_status,
        "status_label": status_label,
        "money": money,
        "money2": money2,
        "number": number,
        "plain": plain,
        "nice_date": nice_date,
        "initials": initials,
        "chip": status_chip,
        "status_mark": status_mark,
        "status_letter": status_letter,
        "clock": orgtime.format_clock,
        "duration": orgtime.format_minutes,
    }
)
def compute_asset_version(static_dir: Path | None = None) -> str:
    """Short hash of every CSS/JS asset.

    Templates link ``app.css?v=<hash>``, so changing a stylesheet changes the URL:
    caches (browser *and* service worker) can never serve a stale file, and the
    assets can be cached forever with ``immutable``.
    """
    base = Path(static_dir) if static_dir else STATIC_DIR
    digest = hashlib.sha256()
    candidates = sorted((base / "css").glob("*.css")) + sorted((base / "js").glob("*.js"))
    candidates.append(base / "sw.js")
    for path in candidates:
        if path.is_file():
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = compute_asset_version()

templates.env.filters["zip"] = lambda left, right: zip(left, right)
templates.env.filters["min"] = min
templates.env.filters["max"] = max
templates.env.globals.update(
    brand=BRAND,
    app_version=__version__,
    asset_version=ASSET_VERSION,
    STATUS_LABELS=orgtime.STATUS_LABELS,
    LEAVE_LABELS=orgtime.LEAVE_LABELS,
    icon=icon,
)


templates.env.globals["return_field"] = return_field
templates.env.globals["safe_return"] = safe_return
templates.env.globals["back_query"] = back_query
templates.env.globals["back_to"] = back_to

from .forms import form_errors as _form_errors  # noqa: E402

templates.env.globals["form_errors"] = _form_errors


def _consume_flash(request: Request, settings: Settings) -> dict[str, str]:
    """Read this request's one-time message and mark it for clearing (see app.navigation)."""
    from .navigation import FLASH_COOKIE, flash_scope, read_flash

    cookie = request.cookies.get(FLASH_COOKIE)
    if not cookie:
        return {}
    request.state.flash_consumed = True
    return read_flash(settings.secret_key, flash_scope(request), cookie)


# ------------------------------------------------------------------ paging
def paginate(total: int, page: int | None, per_page: int) -> dict[str, int]:
    """Clamp ``page`` into range and return what a list query and the pager need."""
    pages = max(1, -(-int(total) // per_page))
    page = min(max(1, int(page or 1)), pages)
    offset = (page - 1) * per_page
    return {
        "page": page, "pages": pages, "total": int(total), "per_page": per_page, "offset": offset,
        "first": offset + 1 if total else 0, "last": min(offset + per_page, int(total)),
    }


# ------------------------------------------------------------------ rendering
def flash_url(path: str, *, ok: str | None = None, err: str | None = None, **params: Any) -> str:
    """``path`` with ``params`` merged into its query. Messages are *not* put in the URL
    any more (see :mod:`app.navigation`); ``ok``/``err`` are accepted and ignored here."""
    from .navigation import with_params

    return with_params(path, **params) if params else path


def redirect(path: str, *, ok: str | None = None, err: str | None = None, undo: str | None = None,
             **params: Any) -> RedirectResponse:
    """See-other redirect that keeps ``params`` in the query and shows ``ok``/``err`` once.

    The message rides in an internal header; the request middleware turns it into a
    signed one-time cookie, so it never appears in the address bar or browser history.
    """
    from .navigation import FLASH_HEADER, encode_pending

    response = RedirectResponse(flash_url(path, **params), status_code=303)
    if ok or err:
        response.headers[FLASH_HEADER] = encode_pending(ok, err, undo if ok else None)
    return response


def return_target(return_to: str | None, default: str) -> str:
    """Where to go after an action: the form's ``return_to`` if it is a path on this site."""
    from .navigation import safe_return

    return safe_return(return_to, default)


def _pending_counts(storage: Storage, departments: list[str] | None = None) -> dict[str, int]:
    """Work waiting for HR, shown as badges in the sidebar (one query), within ``departments`` if given."""
    from .services.employees import department_clause

    dept_sql, dept_params = department_clause(departments, "department")
    mine = f" AND employee_id IN (SELECT id FROM employees WHERE {dept_sql})" if dept_sql else ""
    row = storage.query_one(
        f"""
        SELECT
          (SELECT COUNT(*) FROM leave_requests WHERE status IN ('pending', 'pending_manager'){mine}) AS leave,
          (SELECT COUNT(*) FROM attendance_regularizations WHERE status = 'pending'{mine}) AS regularizations,
          (SELECT COUNT(*) FROM profile_change_requests WHERE status = 'pending'{mine}) AS profile,
          (SELECT COUNT(*) FROM expense_claims WHERE status = 'pending'{mine}) AS expenses,
          (SELECT COUNT(*) FROM documents WHERE verified = 0{mine}) AS documents,
          (SELECT COUNT(*) FROM employee_exits WHERE status = 'requested'{mine}) AS exits,
          (SELECT COUNT(*) FROM appraisals a JOIN appraisal_cycles c ON c.id = a.cycle_id
             WHERE c.status = 'open' AND a.status = 'manager_review'{mine}) AS appraisals
        """,
        dept_params * 7,
    )
    return {key: int(value or 0) for key, value in (row or {}).items()}


def _self_punch(storage: Storage, user: SessionUser | None) -> str | None:
    """The employee's effective self-punch mode (drives the "Field attendance" menu item)."""
    if not user or not user.is_employee or not user.employee_id:
        return None
    from .services import employees as employees_service

    employee = employees_service.get_employee(storage, int(user.employee_id))
    return employees_service.self_punch_mode(storage, employee) if employee else "disabled"


def page_context(request: Request, *, active: str, user: SessionUser | None, **extra: Any) -> dict[str, Any]:
    settings = get_settings_dep(request)
    storage = get_storage(request)
    org_name = storage.get_setting("org_name", settings.org_name)
    remote_work_enabled = False
    needs_face_enrolment = False
    is_manager = False
    is_intern = False
    if user and user.is_employee and user.employee_id:
        # drives the "My Team" menu item, which must not vanish between portal pages
        is_manager = storage.query_one(
            "SELECT 1 AS ok FROM employees WHERE manager_id = ? AND status = 'active' LIMIT 1",
            (user.employee_id,),
        ) is not None
        emp = storage.query_one(
            "SELECT remote_work_enabled, face_id, employment_type FROM employees WHERE id = ?",
            (user.employee_id,),
        )
        if emp:
            if emp.get("remote_work_enabled"):
                remote_work_enabled = True
            if not emp.get("face_id"):
                needs_face_enrolment = True
            is_intern = (emp.get("employment_type") or "").strip().lower() in ("intern", "trainee")

    from .entitlements import ALL_MODULES, effective_modules
    from .rbac import get_user_rbac, holds

    tenant = getattr(request.state, "tenant", None)
    enabled_modules = (
        sorted(effective_modules(tenant))
        if getattr(settings, "saas_mode", False) and tenant is not None
        else list(ALL_MODULES)
    )
    user_rbac = get_user_rbac(storage, user.id) if user and user.is_hr else {"permissions": ["*"], "dept_scope": []}

    flash = _consume_flash(request, settings)

    tenant_expiry_banner = None
    show_billing = bool(getattr(settings, "saas_mode", False) and tenant is not None and not tenant.get("is_primary"))
    if show_billing and user and user.is_hr:
        from datetime import timezone

        from .tenant_resolver import GRACE_DAYS, effective_status, subscription_end

        status_now = effective_status(tenant)
        end = subscription_end(tenant)
        if status_now == "past_due":
            tenant_expiry_banner = (
                "Your subscription is overdue, so this workspace is read-only. Attendance is still recorded. "
                "Renew to restore full access."
            )
        elif end is not None:
            days_left = (end - datetime.now(timezone.utc)).total_seconds() / 86400.0
            what = "free trial" if tenant.get("status") == "trial" else "subscription"
            if days_left < 0:
                grace_left = max(0, int(GRACE_DAYS + days_left) + 1)
                tenant_expiry_banner = (
                    f"Your {what} has ended. The workspace becomes read-only in {grace_left} day(s) unless it is renewed."
                )
            elif days_left <= 7.0:
                d_int = max(0, int(days_left))
                when = "today" if d_int == 0 else f"in {d_int} day(s)"
                tenant_expiry_banner = f"Your {what} ends {when} ({end.date().strftime('%d %b %Y')})."

    intern_mode = (storage.get_setting("intern_payslip_mode", "off") or "off").strip().lower()
    show_my_payslips = ("payroll" in enabled_modules) and (not is_intern or intern_mode != "off")
    my_payslip_label = "Stipend" if (is_intern and intern_mode == "stipend_statement") else "Payslips"
    is_primary_tenant = (not getattr(settings, "saas_mode", False)) or (
        tenant is not None and (bool(tenant.get("is_primary")) or str(tenant.get("slug") or "") == "fakhri")
    )

    context: dict[str, Any] = {
        "request": request,
        "active": active,
        "user": user,
        "org_name": org_name,
        "settings": settings,
        "enabled_modules": enabled_modules,
        "is_primary_tenant": is_primary_tenant,
        "show_my_payslips": show_my_payslips,
        "my_payslip_label": my_payslip_label,
        "user_permissions": user_rbac["permissions"],
        "can": lambda key: holds(user_rbac["permissions"], key),
        "user_dept_scope": user_rbac["dept_scope"],
        "support_mode": bool(getattr(user, "support_mode", False)),
        "tenant_expiry_banner": tenant_expiry_banner,
        "show_billing": show_billing,
        "ok_message": flash.get("ok") or URL_NOTICES.get(request.query_params.get("notice", "")),
        "err_message": flash.get("err"),
        "undo_url": flash.get("undo") if flash.get("ok") else None,
        "today": orgtime.today(settings),
        "csrf_token": user.csrf if user else "",
        "nav_items": [],
        "nav_pending": _pending_counts(storage, user_rbac["dept_scope"]) if user and user.is_hr else {},
        "self_punch": _self_punch(storage, user),
        "remote_work_enabled": remote_work_enabled,
        "needs_face_enrolment": needs_face_enrolment,
        "is_manager": is_manager,
        "form_feedback": getattr(request.state, "form_feedback", None),
    }
    context.update(extra)
    return context


def render(
    request: Request,
    template: str,
    *,
    active: str,
    user: SessionUser | None = None,
    status_code: int = 200,
    **extra: Any,
):
    return templates.TemplateResponse(
        request,
        template,
        page_context(request, active=active, user=user, **extra),
        status_code=status_code,
    )


def html_or_json_error(request: Request, message: str, status_code: int = 400):
    """Small helper for API routes that want a consistent JSON error."""
    return JSONResponse(
        {"error": {"message": message}}, status_code=status_code
    )


__all__ = [
    "BRAND",
    "HTTPException",
    "SessionUser",
    "ASSET_VERSION",
    "STATIC_DIR",
    "current_user",
    "get_face",
    "get_session",
    "get_settings_dep",
    "get_storage",
    "page_context",
    "paginate",
    "redirect",
    "render",
    "templates",
]
