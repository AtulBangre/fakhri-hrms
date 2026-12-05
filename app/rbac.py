"""Level-2 Company Admin 16-Permission RBAC, Department Scoping & Login OTP Routing."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from .auth import SessionUser, current_user
from .db import Storage
from .deps import get_storage

PERMISSION_DEFS: tuple[tuple[str, str, str, str], ...] = (
    # (key, group, label, required_module)
    ("employees.view", "People & Attendance", "View Employee Directory & Profiles", "core"),
    ("employees.manage", "People & Attendance", "Add, Edit & Deactivate Employees", "core"),
    ("attendance.view", "People & Attendance", "View Attendance Register & Summaries", "attendance"),
    ("attendance.manage", "People & Attendance", "Manual Punch, Regularize & Shift Edits", "attendance"),
    ("leave.manage", "People & Attendance", "Approve / Reject Leave Requests", "attendance"),
    ("payroll.manage", "Payroll & Finance", "Run & Finalize Monthly Payroll", "payroll"),
    ("salary.view_edit", "Payroll & Finance", "View & Edit Employee Salary Structures", "payroll"),
    ("payslips.release", "Payroll & Finance", "Generate & Send Payslips", "payroll"),
    ("loans_expenses.manage", "Payroll & Finance", "Approve Loans, Advances & Expenses", "loans_expenses"),
    ("tax_exits.manage", "Payroll & Finance", "Manage TDS Declarations & F&F Exits", "payroll"),
    ("appraisals.manage", "Talent & Docs", "Manage Appraisal Cycles & Scorecards", "performance_docs"),
    ("letters_docs.manage", "Talent & Docs", "Issue HR Letters & Document Vault", "performance_docs"),
    ("assets.manage", "Talent & Docs", "Assign & Track Company Assets", "performance_docs"),
    ("announcements.manage", "Engagement & Comms", "Broadcast Noticeboard & Celebrations", "core"),
    ("audit.view", "System & Security", "View Compliance & Audit Logs", "ai_cloud"),
    ("settings.manage", "System & Security", "Company Settings, Shifts & Staff RBAC", "core"),
)

ALL_PERMISSION_KEYS = frozenset(p[0] for p in PERMISSION_DEFS)
MODULE_FOR_PERMISSION = {p[0]: p[3] for p in PERMISSION_DEFS}


def get_user_rbac(storage: Storage, user_id: int) -> dict[str, Any]:
    row = storage.query_one(
        "SELECT id, role, permissions_json, dept_scope_json, login_otp_mode, login_otp_approver_id "
        "FROM users WHERE id = ?",
        (user_id,),
    )
    if row is None:
        return {"permissions": [], "dept_scope": [], "login_otp_mode": "off", "login_otp_approver_id": None}
    return {
        "role": row["role"],
        "permissions": json.loads(row["permissions_json"] or '["*"]'),
        "dept_scope": json.loads(row["dept_scope_json"] or "[]"),
        "login_otp_mode": row["login_otp_mode"] or "off",
        "login_otp_approver_id": row["login_otp_approver_id"],
    }


def get_user_dept_scope(storage: Storage, user_id: int) -> list[str]:
    """Return the list of department names assigned to ``user_id`` (empty = all departments)."""
    return list(get_user_rbac(storage, user_id).get("dept_scope") or [])


def user_dept_scope(storage: Storage, user: SessionUser | None) -> list[str]:
    """Department scope of a ``staff`` session (empty list = no restriction or not staff)."""
    if user is None or user.role != "staff":
        return []
    return [d for d in get_user_dept_scope(storage, user.id) if d and str(d).strip()]


def user_has_permission(storage: Storage, user: SessionUser, perm_key: str) -> bool:
    if user.role == "admin":
        return True
    if not user.is_hr:
        return False
    rbac = get_user_rbac(storage, user.id)
    perms = rbac["permissions"]
    return "*" in perms or perm_key in perms


def require_permission(perm_key: str):
    """FastAPI dependency enforcing granular Company Admin staff permissions."""

    def _guard(
        user: SessionUser = Depends(current_user),
        storage: Storage = Depends(get_storage),
    ) -> SessionUser:
        if not user_has_permission(storage, user, perm_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Permission '{perm_key}' is required.",
            )
        return user

    return _guard


def require_staff_permission(perm_key: str):
    """Router-level RBAC guard: enforces ``perm_key`` on ``role='staff'`` without affecting employee/kiosk routes."""

    def _guard(
        request: Request,
        storage: Storage = Depends(get_storage),
    ) -> None:
        from .auth import get_session

        user = get_session(request)
        if user is None or user.role != "staff":
            return
        if not user_has_permission(storage, user, perm_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Staff permission '{perm_key}' is required.",
            )

    return _guard


def filter_by_dept_scope(
    rows: list[dict[str, Any]],
    dept_scope: list[str],
    dept_field: str = "department",
) -> list[dict[str, Any]]:
    """Filter rows to ``dept_scope``; empty ``dept_scope`` means all departments."""
    if not dept_scope:
        return rows
    allowed = {d.strip().lower() for d in dept_scope if d and d.strip()}
    if not allowed:
        return rows
    return [r for r in rows if str(r.get(dept_field) or "").strip().lower() in allowed]


def check_employee_dept_scope(storage: Storage, user: SessionUser | None, employee_id: int) -> None:
    """Raise 403 if ``user`` is a dept-scoped staff member accessing an employee outside their scope."""
    if user is None or user.role != "staff":
        return
    scope = get_user_dept_scope(storage, user.id)
    if not scope:
        return
    allowed = {d.strip().lower() for d in scope if d and d.strip()}
    if not allowed:
        return
    emp = storage.query_one("SELECT department FROM employees WHERE id = ?", (employee_id,))
    if emp is None:
        return
    dept = str(emp.get("department") or "").strip().lower()
    if dept not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Employee is outside your assigned department scope.",
        )


def resolve_login_otp_recipient(storage: Storage, user_row: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve who receives the staff login OTP, with active-admin fail-safe for ``approver`` mode."""
    mode = (user_row.get("login_otp_mode") or "off").strip().lower()
    if mode == "off":
        return None
    if mode == "self":
        return user_row
    if mode == "approver":
        approver_id = user_row.get("login_otp_approver_id")
        if approver_id:
            approver = storage.query_one(
                "SELECT * FROM users WHERE id = ? AND active = 1",
                (approver_id,),
            )
            if approver is not None:
                return approver
        # Fail-safe: fall back to any active admin (or legacy hr) so staff are never locked out
        fallback = storage.query_one(
            "SELECT * FROM users WHERE role IN ('admin', 'hr') AND active = 1 AND id != ? ORDER BY id ASC LIMIT 1",
            (user_row["id"],),
        )
        return fallback
    return None
