"""Meta endpoints: health, PWA manifests and the service worker."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .. import __version__
from ..config import BRAND
from ..deps import STATIC_DIR, get_face, get_session, get_settings_dep, get_storage
from ..entitlements import require_module
from ..services import orgtime

router = APIRouter(tags=["meta"])


@router.get("/healthz", include_in_schema=False)
async def healthz(request: Request, deep: int = 0):
    # async on purpose: answered on the event loop, so it still responds when every
    # worker thread is busy (Docker / systemd watch this endpoint)
    body: dict = {"status": "ok", "service": "hrms", "version": __version__}
    if not deep:
        return body
    # ?deep=1 for uptime monitors: master database, shared store and pool, all cheap.
    from fastapi.responses import JSONResponse

    checks: dict = {}
    master = getattr(request.app.state, "master_db", None)
    try:
        if master is not None:
            master.query_one("SELECT 1 AS ok")
            checks["master_db"] = "ok"
        from ..shared_state import store

        store().count("healthz", 1)
        checks["shared_state"] = "ok"
        pool = getattr(request.app.state, "tenant_pool", None)
        if pool is not None:
            checks["open_tenant_dbs"] = pool.open_count
    except Exception as exc:  # pragma: no cover
        checks["error"] = type(exc).__name__
        return JSONResponse({**body, "status": "degraded", "checks": checks}, status_code=503)
    return {**body, "checks": checks}


#: These photos are personal, so a shared browser or proxy must not keep them.
PRIVATE_IMAGE = {"Cache-Control": "private, no-store"}


@router.get("/api/health")
def api_health(
    request: Request,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
    face=Depends(get_face),
):
    """Used by the UI banner and the service worker to detect a degraded state."""
    db_ok = True
    try:
        storage.scalar("SELECT COUNT(*) AS n FROM employees")
    except Exception:  # pragma: no cover - defensive
        db_ok = False

    session = get_session(request)
    health = face.health()
    # B14: Anonymous callers receive basic status without internal URLs, queue or backpressure details
    if not session:
        return JSONResponse(
            {
                "status": "ok" if db_ok else "degraded",
                "version": __version__,
                "database": "ok" if db_ok else "error",
                "org": storage.get_setting("org_name", settings.org_name),
                "face_service": {"ok": bool(health.get("ok"))} if isinstance(health, dict) else {"ok": False},
            }
        )
    return JSONResponse(
        {
            "status": "ok" if db_ok else "degraded",
            "version": __version__,
            "time": orgtime.local_now(settings).isoformat(timespec="seconds"),
            "database": "ok" if db_ok else "error",
            "face_service": health,
            "face_backpressure": face.status() if hasattr(face, "status") else None,
            "outbox_pending": int(storage.scalar(
                "SELECT COUNT(*) AS n FROM notifications WHERE status IN ('pending','sending')") or 0),
            "face_required": settings.face_required_for_kiosk,
            "org": storage.get_setting("org_name", settings.org_name),
        }
    )


def _manifest(*, name: str, short_name: str, start_url: str, description: str, scope: str = "/") -> dict:
    return {
        "name": name,
        "short_name": short_name,
        "description": description,
        "start_url": start_url,
        "scope": scope,
        "display": "standalone",
        "orientation": "any",
        "background_color": BRAND["surface"],
        "theme_color": BRAND["primary"],
        "categories": ["business", "productivity"],
        "icons": [
            {"src": "/static/img/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/img/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/img/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "Mark attendance", "url": "/kiosk"},
            {"name": "Today's board", "url": "/attendance"},
        ],
    }


@router.get("/manifest.webmanifest", include_in_schema=False)
def manifest(settings=Depends(get_settings_dep), storage=Depends(get_storage)) -> JSONResponse:
    org_name = storage.get_setting("org_name", settings.org_name)
    return JSONResponse(
        _manifest(
            name=f"{org_name} HRMS",
            short_name="HRMS",
            start_url="/dashboard",
            description=f"Attendance, people and payroll for {org_name}.",
        ),
        media_type="application/manifest+json",
    )


@router.get("/kiosk.webmanifest", include_in_schema=False)
def kiosk_manifest(settings=Depends(get_settings_dep), storage=Depends(get_storage)) -> JSONResponse:
    """Separate manifest so the gate phone installs straight into the scanner."""
    org_name = storage.get_setting("org_name", settings.org_name)
    return JSONResponse(
        _manifest(
            name=f"{org_name} Attendance Scanner",
            short_name="Scanner",
            start_url="/kiosk",
            description="Face attendance scanner for the gate.",
        ),
        media_type="application/manifest+json",
    )


@router.get("/sw.js", include_in_schema=False)
def service_worker() -> Response:
    """Served from the root so its scope covers the whole app."""
    return FileResponse(
        Path(STATIC_DIR) / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@router.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    icon = Path(STATIC_DIR) / "img" / "icon-192.png"
    if icon.exists():
        return FileResponse(icon, media_type="image/png")
    return Response(status_code=204)


@router.get("/employees/{employee_id}/avatar", include_in_schema=False)
def employee_avatar(
    request: Request,
    employee_id: int,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
) -> Response:
    """A face photo: for HR, the gate's confirmation card, and the person themselves."""
    from ..uploads import path_for, UploadError

    user = get_session(request)
    if user is None:
        return Response(status_code=401)
    if user.is_employee and int(user.employee_id or 0) != employee_id:
        return Response(status_code=404)  # someone else's photo looks like no photo
    if user.is_kiosk:
        # the gate only shows the face of someone who just scanned — a stolen gate
        # phone must not be able to download everyone's photo
        scanned = storage.query_one(
            "SELECT 1 AS ok FROM attendance WHERE employee_id = ? AND work_date = ? "
            "AND (check_in IS NOT NULL OR check_out IS NOT NULL)",
            (employee_id, orgtime.today_str(settings)),
        )
        if scanned is None:
            return Response(status_code=404)
    elif user.is_limited:
        from ..rbac import check_employee_dept_scope
        check_employee_dept_scope(storage, user, employee_id)
    row = storage.query_one("SELECT photo_filename FROM employees WHERE id = ?", (employee_id,))
    if not row or not row.get("photo_filename"):
        return Response(status_code=404)
    try:
        path = path_for(settings, "avatars", row["photo_filename"])
        if not path.exists():
            return Response(status_code=404)
        media = {".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
        return FileResponse(path, media_type=media, headers=PRIVATE_IMAGE)
    except (UploadError, ValueError):
        return Response(status_code=404)


@router.get("/attendance/photos/{filename}", include_in_schema=False, dependencies=[Depends(require_module("attendance"))])
def punch_photo(
    request: Request,
    filename: str,
    storage=Depends(get_storage),
    settings=Depends(get_settings_dep),
) -> Response:
    """A captured punch snapshot, for HR audit only."""
    from ..uploads import path_for, UploadError

    user = get_session(request)
    if user is None:
        return Response(status_code=401)
    if not user.is_hr:
        return Response(status_code=403)
    if user.is_limited:
        from ..rbac import check_employee_dept_scope, user_has_permission
        if not user_has_permission(storage, user, "attendance.view"):
            return Response(status_code=403)
        att_row = storage.query_one(
            "SELECT employee_id FROM attendance WHERE punch_in_photo = ? OR punch_out_photo = ? LIMIT 1",
            (filename, filename),
        )
        if att_row:
            check_employee_dept_scope(storage, user, int(att_row["employee_id"]))
    try:
        path = path_for(settings, "punches", filename)
        if not path.exists():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/jpeg", headers=PRIVATE_IMAGE)
    except (UploadError, ValueError):
        return Response(status_code=404)


@router.get("/api/quick-search", include_in_schema=False)
def quick_search(
    request: Request,
    q: str = "",
    storage=Depends(get_storage),
) -> JSONResponse:
    """Lightweight search endpoint for the Cmd+K command palette."""
    user = get_session(request)
    if user is None:
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    if not user.is_hr:
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    term = (q or "").strip()
    if len(term) < 1:
        return JSONResponse({"employees": []})
    from ..rbac import user_dept_scope, user_has_permission

    if not user_has_permission(storage, user, "employees.view"):
        return JSONResponse({"employees": []})
    like = f"%{term}%"
    scope = [d.strip().lower() for d in user_dept_scope(storage, user)]
    in_scope = f"AND LOWER(TRIM(department)) IN ({','.join('?' * len(scope))})" if scope else ""
    rows = storage.query(
        f"""
        SELECT id, code, name, department, designation, status
        FROM employees
        WHERE (name LIKE ? OR code LIKE ? OR department LIKE ? OR designation LIKE ?) {in_scope}
        ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, name COLLATE NOCASE
        LIMIT 8
        """,
        (like, like, like, like, *scope),
    )
    employees = [
        {
            "id": r["id"],
            "code": r["code"],
            "name": r["name"],
            "department": r["department"] or "",
            "designation": r["designation"] or "",
            "status": r["status"],
            "url": f"/employees/{r['id']}",
        }
        for r in rows
    ]
    return JSONResponse({"employees": employees})


@router.get("/download/android-app", include_in_schema=False, dependencies=[Depends(require_module("omnichannel_apk"))])
def download_android_app(request: Request, settings=Depends(get_settings_dep)) -> Response:
    """Serve the local Android APK if present, otherwise redirect to the latest public GitHub Release APK."""
    from fastapi.responses import RedirectResponse

    base_settings = getattr(request.app.state, "settings", settings)
    local_apk = Path(base_settings.data_dir) / "fakhri-hrms.apk"
    if not local_apk.is_file():
        local_apk = Path(settings.data_dir) / "fakhri-hrms.apk"
    if local_apk.is_file():
        return FileResponse(
            local_apk,
            media_type="application/vnd.android.package-archive",
            filename="fakhri-hrms.apk",
        )
    return RedirectResponse(
        "https://github.com/AtulBangre/fakhri-hrms/releases/download/android-latest/app-debug.apk",
        status_code=302,
    )

