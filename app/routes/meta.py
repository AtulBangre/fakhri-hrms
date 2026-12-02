"""Meta endpoints: health, PWA manifests and the service worker."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from .. import __version__
from ..config import BRAND
from ..deps import STATIC_DIR, get_face, get_session, get_settings_dep, get_storage
from ..services import orgtime

router = APIRouter(tags=["meta"])


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    # async on purpose: answered on the event loop, so it still responds when every
    # worker thread is busy (Docker / systemd watch this endpoint)
    return {"status": "ok", "service": "hrms", "version": __version__}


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
def manifest(settings=Depends(get_settings_dep)) -> JSONResponse:
    return JSONResponse(
        _manifest(
            name=f"{settings.org_name} HRMS",
            short_name="HRMS",
            start_url="/dashboard",
            description="Attendance, people and payroll for Fakhri IT Services.",
        ),
        media_type="application/manifest+json",
    )


@router.get("/kiosk.webmanifest", include_in_schema=False)
def kiosk_manifest(settings=Depends(get_settings_dep)) -> JSONResponse:
    """Separate manifest so the gate phone installs straight into the scanner."""
    return JSONResponse(
        _manifest(
            name=f"{settings.org_name} Attendance Scanner",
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
            "SELECT 1 AS ok FROM attendance WHERE employee_id = ? AND work_date = ? AND check_in IS NOT NULL",
            (employee_id, orgtime.today_str(settings)),
        )
        if scanned is None:
            return Response(status_code=404)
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


@router.get("/attendance/photos/{filename}", include_in_schema=False)
def punch_photo(
    request: Request,
    filename: str,
    settings=Depends(get_settings_dep),
) -> Response:
    """A captured punch snapshot, for HR audit only."""
    from ..uploads import path_for, UploadError

    user = get_session(request)
    if user is None:
        return Response(status_code=401)
    if not user.is_hr:
        return Response(status_code=403)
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
    like = f"%{term}%"
    rows = storage.query(
        """
        SELECT id, code, name, department, designation, status
        FROM employees
        WHERE name LIKE ? OR code LIKE ? OR department LIKE ? OR designation LIKE ?
        ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END, name COLLATE NOCASE
        LIMIT 8
        """,
        (like, like, like, like),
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


@router.get("/download/android-app", include_in_schema=False)
def download_android_app(settings=Depends(get_settings_dep)) -> Response:
    """Serve the local Android APK if present, otherwise redirect to the latest public GitHub Release APK."""
    from fastapi.responses import RedirectResponse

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

