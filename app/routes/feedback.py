"""HR & Admin anonymous feedback inbox."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_storage, redirect, render
from ..services import feedback as feedback_service

router = APIRouter(tags=["feedback"])


def _require_admin_or_hr(user: SessionUser = Depends(require_hr)) -> SessionUser:
    """Only Admin and HR (never Sub-HR/staff) can read the anonymous feedback inbox."""
    if user.role not in ("admin", "hr"):
        raise HTTPException(status_code=403, detail="Only HR and Admin can access Anonymous Feedback.")
    return user


@router.get("/feedback")
def feedback_inbox(
    request: Request,
    status: str = "",
    category: str = "",
    user: SessionUser = Depends(_require_admin_or_hr),
    storage=Depends(get_storage),
):
    clean_status = status.strip().lower()
    clean_category = category.strip().lower()
    items = feedback_service.list_feedback(
        storage,
        status=clean_status or None,
        category=clean_category or None,
    )
    return render(
        request,
        "feedback.html",
        active="feedback",
        user=user,
        items=items,
        stats=feedback_service.feedback_stats(storage),
        categories=feedback_service.CATEGORIES,
        category_labels=feedback_service.CATEGORY_LABELS,
        statuses=feedback_service.STATUSES,
        status_labels=feedback_service.STATUS_LABELS,
        status_filter=clean_status,
        category_filter=clean_category,
    )


@router.post("/feedback/{feedback_id}/update")
def update_feedback_entry(
    feedback_id: int,
    user: SessionUser = Depends(_require_admin_or_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    status: str = Form("in_review"),
    hr_notes: str = Form(""),
    status_filter: str = Form(""),
    category_filter: str = Form(""),
):
    verify_form_csrf(user, csrf)
    try:
        feedback_service.update_feedback(
            storage,
            feedback_id,
            status=status,
            hr_notes=hr_notes,
            actor=user.username,
        )
        msg = "Feedback updated."
        err = None
    except feedback_service.FeedbackError as exc:
        msg = None
        err = str(exc)

    qs = []
    if status_filter.strip():
        qs.append(f"status={status_filter.strip()}")
    if category_filter.strip():
        qs.append(f"category={category_filter.strip()}")
    dest = "/feedback" + (f"?{'&'.join(qs)}" if qs else "")
    if err:
        return redirect(dest, err=err)
    return redirect(dest, ok=msg)


@router.post("/feedback/{feedback_id}/delete")
def delete_feedback_entry(
    feedback_id: int,
    user: SessionUser = Depends(_require_admin_or_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
    status_filter: str = Form(""),
    category_filter: str = Form(""),
):
    verify_form_csrf(user, csrf)
    try:
        ref_code = feedback_service.delete_feedback(storage, feedback_id, actor=user.username)
        msg = f"Feedback {ref_code} deleted."
        err = None
    except feedback_service.FeedbackError as exc:
        msg = None
        err = str(exc)

    qs = []
    if status_filter.strip():
        qs.append(f"status={status_filter.strip()}")
    if category_filter.strip():
        qs.append(f"category={category_filter.strip()}")
    dest = "/feedback" + (f"?{'&'.join(qs)}" if qs else "")
    if err:
        return redirect(dest, err=err)
    return redirect(dest, ok=msg)
