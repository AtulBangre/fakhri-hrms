"""Password reset by email OTP, and the profile/bank-details approval workflow."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse

from .. import auth
from ..auth import SessionUser, current_user, require_employee, require_hr, verify_form_csrf
from ..deps import get_client_ip, get_face, get_settings_dep, get_storage, redirect, render, return_target
from ..forms import failed, keep_form
from ..face import FaceServiceError, FaceServiceUnavailable
from ..services import account as account_service
from ..services import employees as employees_service
from ..services import records
from ..shared_state import store
from ..uploads import UploadError, human_size, path_for, read_capped

router = APIRouter(tags=["account"])

#: Password-reset requests, and separately code attempts, from one address per hour.
RESET_REQUESTS_PER_HOUR = 20
RESET_BUSY = "Too many reset attempts from this network. Try again in an hour, or ask HR for a new password."


# ------------------------------------------------------------- forgot password
@router.get("/forgot-password")
def forgot_password_page(request: Request):
    return render(request, "forgot_password.html", active="login", user=None)


@router.post("/forgot-password")
def forgot_password_submit(
    request: Request,
    username: str = Form(...),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """Always answers the same way, whether or not the account exists."""
    if not store().allow(f"forgot:{storage.db_path}:{get_client_ip(request)}", limit=RESET_REQUESTS_PER_HOUR,
                         window_seconds=3600):
        return redirect("/forgot-password", err=RESET_BUSY)
    clean_user = username.strip().lower()
    _account, message = account_service.request_reset(storage, settings, clean_user)
    return redirect("/reset-password", ok=message, u=clean_user)


@router.get("/reset-password")
def reset_password_page(request: Request, u: str | None = None):
    return render(
        request, "reset_password.html", active="login", user=None, username_value=u or ""
    )


@router.post("/reset-password")
def reset_password_submit(
    request: Request,
    username: str = Form(...),
    code: str = Form(...),
    password: str = Form(...),
    confirm: str = Form(""),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    if confirm and confirm != password:
        return render(
            request, "reset_password.html", active="login", user=None,
            username_value=username, error="Both passwords must match.",
        )
    if not store().allow(f"reset:{storage.db_path}:{get_client_ip(request)}", limit=RESET_REQUESTS_PER_HOUR,
                         window_seconds=3600):
        return render(
            request, "reset_password.html", active="login", user=None,
            username_value=username, error=RESET_BUSY, status_code=429,
        )
    ok, message = account_service.complete_reset(
        storage, settings, username=username.strip().lower(), code=code, new_password=password
    )
    if not ok:
        return render(
            request, "reset_password.html", active="login", user=None,
            username_value=username, error=message,
        )
    return redirect("/login", ok=message)


# ------------------------------------------------- set-password link (C3)
@router.get("/set-password")
def set_password_page(request: Request, token: str = "", storage=Depends(get_storage)):
    user = auth.password_link_user(storage, token)
    return render(request, "set_password.html", active="login", user=None, token=token,
                  link_user=user, error=None if user else "This link has expired or was already used. Ask HR for a new one.")


@router.post("/set-password")
def set_password_submit(
    request: Request,
    token: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
    storage=Depends(get_storage),
):
    user = auth.password_link_user(storage, token)
    if password != confirm:
        return render(request, "set_password.html", active="login", user=None, token=token,
                      link_user=user, error="Both passwords must match.")
    try:
        user = auth.use_password_link(storage, token, password)
    except ValueError as exc:
        return render(request, "set_password.html", active="login", user=None, token=token,
                      link_user=user, error=str(exc))
    return redirect("/login", ok=f"Password set — sign in as {user['username']}.")


# ------------------------------------------------- employee: change password
@router.get("/me/password")
def my_password_page(request: Request, user: SessionUser = Depends(require_employee)):
    return render(request, "me_password.html", active="me-profile", user=user)


@router.post("/me/password")
def my_password_submit(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    current: str = Form(""),
    password: str = Form(""),
    confirm: str = Form(""),
):
    verify_form_csrf(user, csrf)
    row = auth.get_user(storage, user.id)
    if row is None or not auth.verify_password(current, row["password_hash"], row["salt"]):
        return redirect("/me/password", err="Your current password is not correct.")
    if len(password) < 8:
        return redirect("/me/password", err="The new password must be at least 8 characters.")
    if password != confirm:
        return redirect("/me/password", err="Both new passwords must match.")
    if password == current:
        return redirect("/me/password", err="Choose a password different from the current one.")
    auth.change_password(storage, user.id, password, keep_passkeys=True)  # ends every other session
    storage.audit(actor=user.username, action="password_changed", entity="user", entity_id=user.id)
    # keep *this* browser signed in with a fresh cookie for the new session version
    fresh = auth.get_user(storage, user.id)
    lifetime = auth.session_lifetime_seconds(settings, fresh.get("role"))
    token, _ = auth.create_session_token(fresh, settings, lifetime_seconds=lifetime)
    note = "Password changed. Other devices have been signed out."
    if storage.get_setting(auth.passkeys_key(user.id), "[]") not in ("", "[]"):
        note += " Fingerprint sign-in still works on your saved devices; remove any you do not recognise."
    response = redirect("/me/profile", ok=note)
    auth.set_session_cookie(response, token, settings, max_age=lifetime)
    return response


# ------------------------------------------------------- employee: my profile
@router.get("/me/profile")
def my_profile(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    tab: str = "details",
):
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))
    documents = records.list_documents(storage, employee_id=employee["id"])
    return render(
        request,
        "me_profile.html",
        active="me-profile",
        user=user,
        employee=employee,
        tab="documents" if tab == "documents" else "details",
        rows=documents,
        summary=records.document_summary(storage, employee["id"]),
        doc_summary=records.document_summary(storage, employee["id"]),
        categories=records.DOC_CATEGORIES,
        sizes={row["id"]: human_size(row["size"]) for row in documents},
        required=records.REQUIRED_DOCS,
        fields=account_service.FIELD_LABELS,
        pending=account_service.pending_changes(storage, employee_id=employee["id"]),
        history=storage.query(
            "SELECT * FROM profile_change_requests WHERE employee_id = ? AND status != 'pending' "
            "ORDER BY id DESC LIMIT 10",
            (employee["id"],),
        ),
    )


def _check_profile_values(values: dict[str, str]) -> None:
    """Format checks for a self-service change (HR still approves the change itself)."""
    import re as _re

    email = (values.get("email") or "").strip()
    if email and not _re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise employees_service.ValidationError("Enter an email address like name@example.com.", field="email")
    phone = (values.get("phone") or "").strip()
    if phone and len(_re.sub(r"\D", "", phone)) < 10:
        raise employees_service.ValidationError("Enter a 10-digit mobile number.", field="phone")
    bank = {key: values[key] for key in ("ifsc", "account_number") if (values.get(key) or "").strip()}
    if bank:
        employees_service.clean_identity(bank)


@router.post("/me/profile")
def submit_profile_changes(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
    phone: str = Form(None),
    email: str = Form(None),
    address: str = Form(None),
    bank_name: str = Form(None),
    account_holder: str = Form(None),
    account_number: str = Form(None),
    ifsc: str = Form(None),
    emergency_contact: str = Form(None),
):
    verify_form_csrf(user, csrf)
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))

    # None means "the form did not include this field"; "" means "unchanged"
    values = {
        key: value
        for key, value in {
            "phone": phone, "email": email, "address": address,
            "bank_name": bank_name, "account_holder": account_holder,
            "account_number": account_number, "ifsc": ifsc,
            "emergency_contact": emergency_contact,
        }.items()
        if value is not None
    }
    # Check the format now, so a typo is fixed here rather than discovered by HR.
    try:
        _check_profile_values(values)
    except employees_service.ValidationError as exc:
        keep_form(request, "profile-change", exc, page="/me/profile")
        return failed(my_profile(request, user=user, storage=storage))
    created = account_service.submit_change_requests(
        storage, settings, employee=employee, values=values, requested_by=user.id
    )
    if not created:
        return redirect("/me/profile", ok="Nothing changed.")
    labels = ", ".join(account_service.CHANGEABLE_FIELDS.get(row["field"], row["field"]) for row in created)
    return redirect("/me/profile", ok=f"Request sent to HR for: {labels}.")


@router.post("/me/profile/request/{request_id}/cancel")
def cancel_profile_request(
    request: Request,
    request_id: int,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    csrf: str = Form("", alias="_csrf"),
):
    verify_form_csrf(user, csrf)
    row = storage.query_one("SELECT * FROM profile_change_requests WHERE id = ?", (request_id,))
    if row is None or row["employee_id"] != int(user.employee_id or 0):
        return redirect("/me/profile", err="That request was not found in your account.")
    if row["status"] != "pending":
        return redirect("/me/profile", err="That request has already been decided.")
    if row["field"] == account_service.FACE_FIELD:
        account_service.discard_face_request(storage, settings, row)
    else:
        storage.execute("DELETE FROM profile_change_requests WHERE id = ?", (request_id,))
    return redirect("/me/profile", ok="Request withdrawn.")


# ------------------------------------------- employee: ask to register a face
@router.get("/me/face")
def my_face(request: Request, user: SessionUser = Depends(require_employee), storage=Depends(get_storage)):
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))
    state = account_service.face_request(storage, employee["id"])
    return render(request, "me_face.html", active="me-face", user=user, employee=employee, **state)


@router.post("/me/face")
def submit_my_face(
    request: Request,
    user: SessionUser = Depends(require_employee),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
    csrf: str = Form("", alias="_csrf"),
    image: UploadFile = File(...),
):
    verify_form_csrf(user, csrf)
    employee = employees_service.require_employee(storage, int(user.employee_id or 0))
    try:
        photo = read_capped(image.file)
    except UploadError as exc:
        return redirect("/me/face", err=str(exc))
    if not photo:
        return redirect("/me/face", err="The camera sent an empty picture. Face a window or lamp and capture again.")
    # Say at once if the photo cannot work, rather than making HR reject it. This only
    # reads: nothing is added to the gallery. If the service is down, HR still reviews it.
    try:
        check = face.identify(photo, checks=True)
        if check.decision == "retry" or not (check.faces_in_probe or 0):
            return redirect("/me/face", err="No clear face found. Look straight at the camera, in good light.")
    except FaceServiceError:
        pass
    try:
        from ..uploads import enforce_storage_quota
        enforce_storage_quota(settings, getattr(request.state, "tenant", None), len(photo))
        account_service.submit_face_request(storage, settings, employee=employee, photo=photo, requested_by=user.id)
    except (UploadError, ValueError) as exc:
        return redirect("/me/face", err=str(exc))
    return redirect("/me/face", ok="Photo sent. HR will review it.")


from ..rbac import check_employee_dept_scope, filter_by_dept_scope, get_user_dept_scope, require_staff_permission


# --------------------------------------------------- HR: approve the requests
@router.get("/profile-requests", dependencies=[Depends(require_staff_permission("employees.manage"))])
def profile_requests(
    request: Request,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
):
    pending = account_service.pending_changes(storage)
    decided = storage.query(
        """
        SELECT r.*, e.name AS employee_name, e.code AS employee_code, e.department AS department
        FROM profile_change_requests r JOIN employees e ON e.id = r.employee_id
        WHERE r.status != 'pending' ORDER BY r.decided_at DESC, r.id DESC LIMIT 25
        """
    )
    if user.is_limited:
        scope = get_user_dept_scope(storage, user.id)
        if scope:
            pending = filter_by_dept_scope(pending, scope)
            decided = filter_by_dept_scope(decided, scope)
    return render(
        request,
        "profile_requests.html",
        active="profile-requests",
        user=user,
        pending=pending,
        decided=decided,
        fields=account_service.FIELD_LABELS,
    )


@router.get("/profile-requests/{request_id}/photo", dependencies=[Depends(require_staff_permission("employees.manage"))])
def face_request_photo(
    request_id: int,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
):
    """The submitted photo, for HR to compare with the employee. HR only."""
    row = storage.query_one(
        "SELECT employee_id, new_value FROM profile_change_requests WHERE id = ? AND field = ? AND status = 'pending'",
        (request_id, account_service.FACE_FIELD),
    )
    if row is None:
        return redirect("/profile-requests", err="That photo is no longer available.")
    check_employee_dept_scope(storage, user, int(row["employee_id"]))
    try:
        path = path_for(settings, account_service.FACE_UPLOAD_KIND, row["new_value"])
    except UploadError as exc:
        return redirect("/profile-requests", err=str(exc))
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.post("/profile-requests/{request_id}/{decision}", dependencies=[Depends(require_staff_permission("employees.manage"))])
def decide_profile_request(
    request: Request,
    request_id: int,
    decision: str,
    user: SessionUser = Depends(require_hr),
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
    csrf: str = Form("", alias="_csrf"),
    note: str = Form(""),
    return_to: str = Form(""),
):
    back = return_target(return_to, "/profile-requests")
    verify_form_csrf(user, csrf)
    if decision not in ("approve", "reject"):
        return redirect(back, err="Unknown decision.")
    req_row = storage.query_one("SELECT employee_id FROM profile_change_requests WHERE id = ?", (request_id,))
    if req_row is not None:
        check_employee_dept_scope(storage, user, int(req_row["employee_id"]))
    try:
        row = account_service.decide(
            storage, settings, request_id=request_id, approve=decision == "approve",
            decided_by=user.username, note=note or None, face=face,
        )
    except employees_service.DuplicateFaceError as exc:
        return redirect(back, err=f"Not approved: {exc}")
    except FaceServiceUnavailable as exc:
        return redirect(back, err=f"Face service offline, so nothing changed. Try again later. {exc}")
    except FaceServiceError as exc:
        return redirect(back, err=f"This photo could not be enrolled: {exc.message}")
    except ValueError as exc:
        return redirect(back, err=str(exc))
    label = account_service.FIELD_LABELS.get(row["field"], row["field"])
    return redirect(back, ok=f"{label} {row['status']}.")
