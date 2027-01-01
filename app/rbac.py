"""Level-2 Company Admin permission RBAC, Department Scoping & Login OTP Routing."""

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
    ("employees.sensitive", "People & Attendance", "View & Export PAN, Aadhaar and Bank Details", "core"),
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
#: Holding any of these also grants the key: whoever edits bank details or salaries can see them.
IMPLIED_BY = {"employees.sensitive": ("employees.manage", "salary.view_edit")}
MODULE_FOR_PERMISSION = {p[0]: p[3] for p in PERMISSION_DEFS}


def get_user_rbac(storage: Storage, user_id: int) -> dict[str, Any]:
    row = storage.query_one(
        "SELECT id, role, permissions_json, dept_scope_json, login_otp_mode, login_otp_approver_id "
        "FROM users WHERE id = ?",
        (user_id,),
    )
    if row is None:
        return {"permissions": [], "dept_scope": [], "login_otp_mode": "off", "login_otp_approver_id": None}
    permissions = json.loads(row["permissions_json"] or '["*"]')
    dept_scope = json.loads(row["dept_scope_json"] or "[]")
    if row["role"] == "admin":
        permissions, dept_scope = ["*"], []
    elif row["role"] == "hr" and not permissions:
        # HR logins created by onboarding were stored with an empty list, meaning "not limited".
        permissions = ["*"]
    return {
        "role": row["role"],
        "permissions": permissions,
        "dept_scope": dept_scope,
        "login_otp_mode": row["login_otp_mode"] or "off",
        "login_otp_approver_id": row["login_otp_approver_id"],
    }


def get_user_dept_scope(storage: Storage, user_id: int) -> list[str]:
    """Return the list of department names assigned to ``user_id`` (empty = all departments)."""
    return list(get_user_rbac(storage, user_id).get("dept_scope") or [])


def user_dept_scope(storage: Storage, user: SessionUser | None) -> list[str]:
    """Department scope of an HR or staff session (empty list = no restriction)."""
    if user is None or not user.is_limited:
        return []
    return [d for d in get_user_dept_scope(storage, user.id) if d and str(d).strip()]


def holds(permissions, perm_key: str) -> bool:
    """Whether a permission list covers ``perm_key``, directly or by implication."""
    if perm_key not in ALL_PERMISSION_KEYS:
        raise ValueError(f"Unknown permission '{perm_key}'.")
    return "*" in permissions or perm_key in permissions or any(
        key in permissions for key in IMPLIED_BY.get(perm_key, ()))


def user_has_permission(storage: Storage, user: SessionUser, perm_key: str) -> bool:
    if user.role == "admin":
        return True
    if not user.is_hr:
        return False
    return holds(get_user_rbac(storage, user.id)["permissions"], perm_key)


def has_full_access(storage: Storage, user: SessionUser | None) -> bool:
    """An admin, or an HR login with every permission and every department (never platform support).

    Needed for what hands over the whole database at once: the full export and the cloud mirror.
    """
    if user is None or user.support_mode:
        return False
    if user.role == "admin":
        return True
    if user.role != "hr":
        return False
    rbac = get_user_rbac(storage, user.id)
    return "*" in rbac["permissions"] and not any(str(d).strip() for d in rbac["dept_scope"])


def require_full_access(
    user: SessionUser = Depends(current_user),
    storage: Storage = Depends(get_storage),
) -> SessionUser:
    if not has_full_access(storage, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a company admin, or an HR login with full access, can do this.",
        )
    return user


def why_cannot_manage_login(storage: Storage, actor: SessionUser, target_id: int) -> str | None:
    """Why ``actor`` may not reset, change, sign out or delete this login (``None`` = allowed).

    Taking over a login gives you everything it can do, so nobody may manage a login that
    can do more than they can.
    """
    if actor.role == "admin":
        return None
    target = storage.query_one("SELECT id, role, employee_id FROM users WHERE id = ?", (target_id,))
    if target is None or target["id"] == actor.id:
        return None
    if target["role"] == "admin":
        return "Only an admin can manage an admin login."
    if target["role"] == "hr" and actor.role == "staff":
        return "Staff users cannot manage an HR login."
    mine = get_user_rbac(storage, actor.id)
    if target["role"] in ("hr", "staff"):
        theirs = get_user_rbac(storage, target_id)
        beyond = [p for p in theirs["permissions"] if p != "*" and not holds(mine["permissions"], p)]
        if beyond or ("*" in theirs["permissions"] and "*" not in mine["permissions"]):
            return "This login has more access than yours, so only an admin can manage it."
        if mine["dept_scope"]:
            allowed = {d.strip().lower() for d in mine["dept_scope"]}
            scope = {d.strip().lower() for d in theirs["dept_scope"]}
            if not scope or not scope <= allowed:
                return "This login covers departments outside yours, so only an admin can manage it."
    elif target["employee_id"]:
        check_employee_dept_scope(storage, actor, int(target["employee_id"]))
    return None


def require_manageable_login(storage: Storage, actor: SessionUser, target_id: int) -> None:
    reason = why_cannot_manage_login(storage, actor, target_id)
    if reason:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)


def require_permission(perm_key: str):
    """FastAPI dependency enforcing granular Company Admin staff permissions."""
    if perm_key not in ALL_PERMISSION_KEYS:
        raise ValueError(f"Unknown permission '{perm_key}'.")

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
    """Router-level RBAC guard: enforces ``perm_key`` on HR and staff logins without affecting employee/kiosk routes."""
    if perm_key not in ALL_PERMISSION_KEYS:
        raise ValueError(f"Unknown permission '{perm_key}'.")

    def _guard(
        request: Request,
        storage: Storage = Depends(get_storage),
    ) -> None:
        from .auth import get_session

        user = get_session(request)
        if user is None or not user.is_limited:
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
    """Raise 403 if ``user`` is limited to departments that do not include this employee."""
    if user is None or not user.is_limited:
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


def scope_departments(storage: Storage, user: SessionUser | None, department: str | None = None):
    """The department filter for a list query: what was asked, narrowed to the user's scope.

    Returns ``department`` unchanged for an unlimited user, otherwise a list of departments
    (one that matches nothing when they ask for a department outside their scope).
    """
    scope = user_dept_scope(storage, user)
    if not scope:
        return department
    if department:
        allowed = {d.strip().lower() for d in scope}
        return [department] if department.strip().lower() in allowed else ["__no_department_in_scope__"]
    return scope


def in_dept_scope(storage: Storage, user: SessionUser | None, department: str | None) -> bool:
    scope = user_dept_scope(storage, user)
    return not scope or str(department or "").strip().lower() in {d.strip().lower() for d in scope}


def deny_if_dept_scoped(storage: Storage, user: SessionUser | None, what: str = "This action") -> None:
    """Refuse a company-wide action to a login that is limited to some departments."""
    if user_dept_scope(storage, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{what} covers the whole company, but your login is limited to some departments.",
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
