"""Noticeboard, notification log and the outbound-message controls."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request

from ..auth import SessionUser, require_hr, verify_form_csrf
from ..deps import get_settings_dep, get_storage, redirect, render, return_target
from ..services import announcements as announcement_service
from ..services import employees as employees_service
from ..services import orgtime
from .. import notify

router = APIRouter(tags=["noticeboard"])


@router.get("/announcements")
def noticeboard(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    return render(
        request,
        "announcements.html",
        active="announcements",
        user=user,
        items=announcement_service.list_all(storage, include_inactive=True),
        stats=announcement_service.stats(storage),
        levels=announcement_service.LEVELS,
        audiences=announcement_service.AUDIENCES,
        outbox=notify.outbox_stats(storage),
        recent=notify.recent(storage, limit=8),
        email_driver="smtp" if settings.smtp_host else "console (.eml files)",
        whatsapp_provider=settings.whatsapp_provider,
        employee_count=len(employees_service.list_employees(storage, status="active", limit=1000)),
    )


@router.post("/announcements")
def create_announcement(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    title: str = Form(...),
    body: str = Form(...),
    level: str = Form("info"),
    audience: str = Form("all"),
    pinned: str = Form(""),
    expires_on: str = Form(""),
    also_email: str = Form(""),
    also_whatsapp: str = Form(""),
    send_now: str = Form(""),
):
    verify_form_csrf(user, csrf)
    try:
        announcement = announcement_service.create(
            storage,
            title=title,
            body=body,
            level=level,
            audience=audience,
            pinned=bool(pinned),
            expires_on=expires_on or None,
            actor=user.username,
        )
    except ValueError as exc:
        return redirect("/announcements", err=str(exc))

    channels = []
    if also_email:
        channels.append("email")
    if also_whatsapp:
        channels.append("whatsapp")

    # Always notify active portal users via Bell + Web/Mobile Push for live announcements.
    aud = (audience or "all").strip().lower()
    if aud == "employees":
        role_sql = "role = 'employee'"
    elif aud == "hr":
        role_sql = "role IN ('hr', 'admin', 'staff')"
    else:
        role_sql = "role IN ('employee', 'hr', 'admin', 'staff')"
    target_users = storage.query(f"SELECT id, role FROM users WHERE active = 1 AND {role_sql}")
    pushed_count = 0
    for tu in target_users:
        target_url = "/me" if tu["role"] == "employee" else "/announcements"
        if notify.push_user(storage, settings, tu["id"], title, body, target_url, category="announcement"):
            pushed_count += 1

    message = f"Announcement published (notified {pushed_count} user(s))."
    if channels:
        queued = announcement_service.broadcast(storage, settings, announcement, channels=channels)
        message += f" Queued {queued.get('email', 0)} email(s) and {queued.get('whatsapp', 0)} WhatsApp message(s)."
    if pushed_count or (channels and send_now):
        notify.wake()
    return redirect("/announcements", ok=message)


@router.post("/announcements/{announcement_id}/toggle")
def toggle_announcement(
    request: Request,
    announcement_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    row = announcement_service.toggle(storage, announcement_id, actor=user.username)
    return redirect("/announcements", ok="Shown on dashboards." if row["active"] else "Hidden from dashboards.",
                    undo=f"/announcements/{announcement_id}/toggle")


@router.post("/announcements/{announcement_id}/delete")
def delete_announcement(
    request: Request,
    announcement_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    announcement_service.delete(storage, announcement_id, actor=user.username)
    return redirect("/announcements", ok="Announcement deleted.")


# ------------------------------------------------------------------- outbox
@router.get("/notifications")
def notification_log(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    status: str = "all",
):
    return render(
        request,
        "notifications.html",
        active="announcements",
        user=user,
        rows=notify.recent(storage, limit=200, status=status),
        stats=notify.outbox_stats(storage),
        status_filter=status,
        email_driver="smtp" if settings.smtp_host else "console (.eml files)",
        whatsapp_provider=settings.whatsapp_provider,
        sms_provider=settings.sms_provider,
    )


@router.post("/notifications/dispatch")
def dispatch_now(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    waiting = notify.outbox_stats(storage)["pending"]
    if not waiting:
        return redirect("/notifications", ok="Nothing waiting in the outbox.")
    notify.wake()
    return redirect("/notifications",
                    ok=f"Sending {waiting} queued message(s) in the background — refresh in a moment to see the results.")


@router.post("/notifications/retry")
def retry_failed(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    count = notify.retry_failed(storage)
    return redirect("/notifications", ok=f"{count} failed message(s) queued for another attempt.")


@router.post("/notifications/test")
def send_test(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    channel: str = Form("email"),
    recipient: str = Form(...),
    return_to: str = Form(""),
):
    verify_form_csrf(user, csrf)
    back = return_target(return_to, "/notifications")
    body = (
        f"<p>This is a test message from {settings.org_name} HRMS, sent at "
        f"{orgtime.local_now(settings).strftime('%H:%M on %d %b %Y')}.</p>"
        f"<p>If you are reading this, the {channel} channel works.</p>"
    )
    row_id = notify.queue(
        storage, channel=channel, recipient=recipient, subject="HRMS test message",
        body=body if channel == "email" else f"{settings.org_name} HRMS test message.",
        category="test", settings=settings,
    )
    if row_id is None:
        return redirect(back, err="Enter a recipient first.")
    result = notify.dispatch_one(storage, settings, row_id)  # this message, not the oldest in the queue
    ok = bool(result.get("ok"))
    if ok:
        return redirect(back, ok=f"Test {channel} delivered to {recipient}.")
    detail = result.get("error") or "unknown error"
    return redirect(back, err=f"Test {channel} failed: {detail}")
