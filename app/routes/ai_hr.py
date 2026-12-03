"""Ask HR: the in-app assistant for employees and HR. See ``services/assistant.py``."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import SessionUser, current_user
from ..deps import get_settings_dep, get_storage
from ..entitlements import require_module
from ..rbac import get_user_dept_scope, user_has_permission
from ..services import assistant

router = APIRouter(prefix="/api/ai-hr", tags=["ai-hr"])


class QueryRequest(BaseModel):
    query: str


def _required_permission_for_query(q: str) -> str | None:
    low = q.lower()
    if any(k in low for k in ("salary", "ctc", "payroll", "payslip", "tds", "bonus", "pay")):
        return "salary.view_edit"
    if any(k in low for k in ("attendance", "present", "absent", "late", "punch", "today")):
        return "attendance.view"
    if any(k in low for k in ("leave", "holiday", "lop", "pending", "approval")):
        return "leave.manage"
    if any(k in low for k in ("headcount", "employee", "staff", "who is")):
        return "employees.view"
    return None


@router.post("/query", dependencies=[Depends(require_module("ai_cloud"))])
def ask_hr(
    payload: QueryRequest,
    user: SessionUser | None = Depends(current_user),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    if not user:
        return {"answer": "Please log in to ask questions.", "suggestions": [], "actions": []}
    dept_scope: list[str] | None = None
    if user.is_hr and user.role == "staff":
        needed = _required_permission_for_query(payload.query)
        if needed and not user_has_permission(storage, user, needed):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Ask HR access to this topic requires '{needed}' permission.",
            )
        dept_scope = get_user_dept_scope(storage, user.id) or None
    return assistant.answer(storage, settings, user, payload.query, dept_scope=dept_scope)
