"""Dashboard: today at a glance for HR."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from .. import notify
from ..auth import SessionUser, require_hr
from ..deps import _pending_counts, get_face, get_settings_dep, get_storage, paginate, render
from ..forms import MonthOrNone
from ..services import alerts
from ..services import announcements as announcement_service
from ..services import attendance as attendance_service
from ..services import employees as employees_service
from ..services import leave as leave_service
from ..services import orgtime, payroll
from ..services import recognition as recognition_service

from ..entitlements import require_module
from ..rbac import in_dept_scope, require_staff_permission, user_dept_scope, user_has_permission

router = APIRouter(tags=["dashboard"])

#: "Waiting for you" on the dashboard (ui-ux.md 9.1): one inline link per kind of approval,
#: in the order HR usually clears them. (count key, singular, plural, where it opens)
WAITING = (
    ("leave", "leave request", "leave requests", "/leave?tab=pending"),
    ("regularizations", "attendance correction", "attendance corrections", "/attendance/regularizations"),
    ("expenses", "expense claim", "expense claims", "/expenses?status=pending"),
    ("profile", "profile change", "profile changes", "/profile-requests"),
    ("exits", "resignation", "resignations", "/exits"),
    ("appraisals", "appraisal to review", "appraisals to review", "/appraisals"),
    ("documents", "document to verify", "documents to verify", "/documents"),
)


def waiting_items(counts: dict) -> list[dict]:
    """``{"leave": 4}`` → ``[{"count": 4, "label": "leave requests", "href": "/leave?tab=pending"}]``."""
    items = []
    for key, one, many, href in WAITING:
        n = int(counts.get(key) or 0)
        if n:
            items.append({"key": key, "count": n, "label": one if n == 1 else many, "href": href})
    return items


#: The permission that opens each queue; without it the queue is not shown at all.
WAITING_PERMISSION = {
    "leave": "leave.manage", "regularizations": "attendance.manage", "expenses": "loans_expenses.manage",
    "profile": "employees.manage", "exits": "tax_exits.manage", "appraisals": "appraisals.manage",
    "documents": "letters_docs.manage",
}


def _visible_counts(storage, user: SessionUser) -> dict[str, int]:
    """Waiting work this login may act on, within its departments."""
    counts = _pending_counts(storage, user_dept_scope(storage, user))
    return {key: n for key, n in counts.items() if user_has_permission(storage, user, WAITING_PERMISSION[key])}


def greeting(hour: int) -> str:
    return "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")

AUDIT_SORTS = {"at": "id", "actor": "actor COLLATE NOCASE", "action": "action", "entity": "entity",
               "detail": "detail COLLATE NOCASE", "ip": "ip"}


def first_steps(storage, user: SessionUser, today) -> list[dict[str, Any]]:
    """What a new workspace still has to set up. Empty once the first payroll has run."""
    if not user_has_permission(storage, user, "settings.manage") or user_dept_scope(storage, user):
        return []
    done = storage.query_one(
        "SELECT EXISTS(SELECT 1 FROM payroll_runs) AS payroll, EXISTS(SELECT 1 FROM employees) AS people, "
        "EXISTS(SELECT 1 FROM employees WHERE face_id IS NOT NULL) AS faces, "
        "EXISTS(SELECT 1 FROM holidays WHERE day >= ?) AS holidays", (f"{today.year}-01-01",),
    )
    if done["payroll"]:
        return []
    steps = (
        ("Working hours", "/settings/attendance",
         storage.scalar("SELECT 1 FROM audit_log WHERE entity = 'settings' LIMIT 1") is not None),
        ("Holidays", "/leave?tab=holidays", done["holidays"]), ("Employees", "/employees/new", done["people"]),
        ("Faces for the gate scanner", "/employees", done["faces"]), ("First payroll", "/payroll", False),
    )
    return [{"label": label, "href": href, "done": bool(ok)} for label, href, ok in steps]


@router.get("/dashboard")
def dashboard(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
):
    scope = user_dept_scope(storage, user) or None
    board = attendance_service.dashboard(storage, settings, departments=scope)
    if not user_has_permission(storage, user, "attendance.view"):
        board["recent"] = []
    current_period = orgtime.period_of(orgtime.today(settings))
    run = payroll.get_run(storage, current_period)

    # the card shows company totals, so a login limited to some departments does not get it
    can_view_payroll = user_has_permission(storage, user, "payroll.manage") and not scope
    payroll_overview = {
        "period": current_period,
        "label": orgtime.month_label(current_period),
        "run": run if can_view_payroll else None,
        "slips": (int(storage.scalar("SELECT COUNT(*) AS n FROM payslips WHERE run_id = ?", (run["id"],))) if run else 0) if can_view_payroll else 0,
        "estimated_cost": employees_service.stats(storage)["monthly_payroll"] if can_view_payroll else 0,
    }

    now = orgtime.local_now(settings)
    return render(
        request,
        "dashboard.html",
        active="dashboard",
        user=user,
        greeting=greeting(now.hour),
        first_steps=first_steps(storage, user, now.date()),
        today_label=f"{now:%A}, {now.day} {now:%B %Y}",
        waiting=waiting_items(_visible_counts(storage, user)),
        board=board,
        payroll_overview=payroll_overview,
        pending_face=[person for person in employees_service.employees_missing_face(storage)
                      if in_dept_scope(storage, user, person["department"])][:5],
        leave_today=leave_service.list_leave(storage, period=current_period, limit=5, departments=scope),
        recent_leave=leave_service.list_leave(storage, limit=5, departments=scope),
        announcements=announcement_service.visible_for(storage, "hr"),
        company_notice_footer=storage.get_setting("company_notice_footer", ""),
        kiosks=attendance_service.kiosk_devices(storage),
        hr_email_missing=not notify.hr_emails(storage),
        celebrations=alerts.upcoming(storage, orgtime.today(settings)),
        face_ok=bool(face.health().get("ok")),
        recognition=recognition_service.get_monthly_recognition(storage, settings, period=current_period),
        last_month_winners=recognition_service.get_last_month_winners(storage, settings),
    )


@router.get("/approvals")
def approvals(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    """Every approval queue with its count: the phone's Approvals tab (ui-ux.md 9.1)."""
    counts = _visible_counts(storage, user)
    queues = [
        {"key": key, "count": int(counts.get(key) or 0), "label": many[:1].upper() + many[1:], "href": href}
        for key, _one, many, href in WAITING if key in counts
    ]
    return render(request, "approvals.html", active="approvals", user=user, queues=queues,
                  total=sum(q["count"] for q in queues))


@router.get("/api/dashboard/recognition")
def recognition_api(
    period: MonthOrNone = None,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """Return JSON metrics and top 3 performers for a selected period."""
    return recognition_service.get_monthly_recognition(storage, settings, period=period)


@router.get("/api/dashboard/live-scans")
def live_scans(
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    board = attendance_service.dashboard(storage, settings, departments=user_dept_scope(storage, user) or None)
    allowed = user_has_permission(storage, user, "attendance.view")
    recent = [dict(row) for row in board.get("recent", [])] if allowed else []
    for row in recent:
        row["status_label"] = orgtime.STATUS_LABELS.get(row.get("status") or "", row.get("status") or "")
    return {
        "recent": recent,
        "counts": board.get("counts", {}),
    }




@router.get("/audit", dependencies=[Depends(require_module("ai_cloud")), Depends(require_staff_permission("audit.view"))])
def audit_log(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    page: int = 1,
    q: str | None = None,
    sort: str = "at",
    dir: str = "desc",
):
    sort = sort if sort in AUDIT_SORTS else "at"
    direction = "asc" if dir == "asc" else "desc"
    clause, params = employees_service.search_clause(q, ("actor", "action", "entity", "detail", "ip"))
    where = f"WHERE {clause}" if clause else ""
    pager = paginate(storage.scalar(f"SELECT COUNT(*) AS n FROM audit_log {where}", params), page, 100)
    rows = storage.query(
        f"SELECT * FROM audit_log {where} ORDER BY {AUDIT_SORTS[sort]} {direction}, id DESC LIMIT ? OFFSET ?",
        (*params, pager["per_page"], pager["offset"]),
    )
    return render(request, "audit.html", active="audit", user=user, rows=rows, pager=pager, q=q or "",
                  sort=sort, dir=direction)
