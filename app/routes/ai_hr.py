"""Ask HR: the in-app assistant for employees and HR. See ``services/assistant.py``."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from ..auth import SessionUser, current_user
from ..deps import get_settings_dep, get_storage
from ..entitlements import require_module
from ..rbac import get_user_dept_scope
from ..services import assistant

router = APIRouter(prefix="/api/ai-hr", tags=["ai-hr"])


class QueryRequest(BaseModel):
    query: str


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
    if user.is_hr and user.is_limited:
        dept_scope = get_user_dept_scope(storage, user.id) or None
    try:
        return assistant.answer(storage, settings, user, payload.query, dept_scope=dept_scope)
    except assistant.NotPermitted as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Your login cannot see this. It needs the '{exc}' permission.",
        ) from exc
