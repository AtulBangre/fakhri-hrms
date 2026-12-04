"""FastAPI application factory for the Fakhri HRMS.

Run locally::

    ./.venv/bin/python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8100

or use the helper, which also prints the generated logins::

    ./.venv/bin/python3 cli.py serve
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import ensure_default_users
from .config import BRAND, Settings, get_settings
from .db import Storage
from .deps import STATIC_DIR, get_session, templates
from .face import FaceService
from .notify import NotificationWorker
from .services.sync_supabase import SupabaseSyncWorker
from .routes import (
    account, admin, ai_hr, attendance, auth_routes, dashboard, deductions, employees, inbox, passkeys,
    appraisals, celebrations, engagement, exits, field, kiosk, leave, letters, loans, me, meta, payroll, payslips, records, regularizations, tax,
)

logger = logging.getLogger("hrms")

#: Inline handlers (print, auto-submit) need 'unsafe-inline' for scripts; framing,
#: plugins and third-party connections are shut off entirely.
SECURITY_HEADERS = {
    "X-Frame-Options": "SAMEORIGIN",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(self), microphone=(), geolocation=(self)",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    ),
}

PLATFORM_SECURITY_HEADERS = {
    **SECURITY_HEADERS,
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://checkout.razorpay.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: blob: https://*.razorpay.com; "
        "frame-src 'self' https://api.razorpay.com https://checkout.razorpay.com; "
        "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com; "
        "object-src 'none'; base-uri 'self'; form-action 'self' https: http:; frame-ancestors 'self'"
    ),
}


def _configure_logging(settings: Settings) -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = app.state.settings
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    # Sync handlers run on this pool. The default (40) let a burst of gate scans waiting
    # on the Face API starve every other page; with face calls capped separately, a
    # larger pool keeps pages and health checks answering.
    try:
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = max(40, int(settings.threadpool_size))
    except Exception:  # pragma: no cover - never block startup over tuning
        logger.warning("could not resize the request thread pool")

    app.state.storage = Storage(settings)
    app.state.face = FaceService(settings)
    master_db = None
    tenant_pool = None
    if settings.saas_mode:
        from .platform.master_db import MasterStorage
        from .platform.routes import create_platform_app
        from .tenant_pool import TenantStoragePool

        master_db = MasterStorage(settings.data_dir / "master.db")
        tenant_pool = TenantStoragePool(settings, max_open_dbs=settings.pool_max_dbs)
        app.state.master_db = master_db
        app.state.tenant_pool = tenant_pool
        app.state.platform_app = create_platform_app(settings, master_db)
        app.state.platform_app.state.tenant_pool = tenant_pool
    app.state.notifier = NotificationWorker(
        app.state.storage,
        settings,
        master_db=master_db,
        tenant_pool=tenant_pool,
    )
    app.state.notifier.start()
    if not settings.saas_mode:
        app.state.supabase_sync = SupabaseSyncWorker(app.state.storage, settings)
        app.state.supabase_sync.start()
        created = ensure_default_users(app.state.storage, settings)
        try:  # one-time clean-up of arrears written by the previous release (idempotent)
            from .services import payroll as payroll_service

            repaired = payroll_service.repair_legacy_arrears(app.state.storage)
            if repaired["drafts"] or repaired["booked"]:
                logger.warning("Repaired legacy arrears: %s", repaired)
        except Exception:  # pragma: no cover - a repair problem must never stop the app
            logger.exception("legacy arrears repair failed; continuing")
    else:
        app.state.supabase_sync = None
        created = []
    health = app.state.face.health()

    logger.info("=" * 70)
    logger.info("%s v%s starting", settings.app_name, __version__)
    logger.info("database      : %s", settings.db_path)
    logger.info("timezone      : %s", settings.timezone)
    logger.info("face service  : %s (%s)", settings.faceapi_url, "connected" if health.get("ok") else health.get("detail"))
    logger.info("face collection: %s", settings.face_collection)
    if created:
        logger.info("-" * 70)
        logger.info("FIRST RUN — logins created (also saved to data/%s):", "initial_credentials.txt")
        for role, username, password in created:
            logger.info("  %-6s %-12s %s", role, username, password)
        logger.info("-" * 70)
    logger.info("HR console    : %s/dashboard", settings.public_base_url.rstrip("/"))
    logger.info("Gate kiosk    : %s/kiosk", settings.public_base_url.rstrip("/"))
    logger.info("=" * 70)

    if not health.get("ok"):
        logger.warning(
            "Face service not reachable — attendance can still be marked manually by HR, "
            "but the kiosk scanner will report itself offline."
        )

    try:
        yield
    finally:
        if hasattr(app.state.face, "close"):
            app.state.face.close()
        if getattr(app.state, "supabase_sync", None) is not None:
            app.state.supabase_sync.stop()
        app.state.notifier.stop()
        if hasattr(app.state, "tenant_pool"):
            app.state.tenant_pool.close_all()
        if hasattr(app.state, "master_db"):
            app.state.master_db.close()
        app.state.storage.close()
        logger.info("HRMS stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    _configure_logging(settings)

    app = FastAPI(
        title=f"{settings.org_name} HRMS",
        version=__version__,
        description=(
            "Attendance (face recognition), employees, leave and payroll.\n\n"
            "Two roles: **hr** (everything) and **kiosk** (attendance marking only)."
        ),
        docs_url="/api/docs" if settings.api_docs else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.api_docs else None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.add_middleware(GZipMiddleware, minimum_size=1000)

    if settings.saas_mode:
        from starlette.responses import PlainTextResponse
        from .tenant_resolver import check_tenant_active, normalize_host, resolve_host_target

        class SaaSRoutingMiddleware:
            def __init__(self, inner_app):
                self.inner_app = inner_app

            async def __call__(self, scope, receive, send):
                if scope["type"] != "http":
                    await self.inner_app(scope, receive, send)
                    return

                headers = dict(scope.get("headers") or [])
                raw_host = headers.get(b"host", b"").decode("latin-1")
                path = scope.get("path", "")

                master = getattr(app.state, "master_db", None)
                if master is None:
                    await self.inner_app(scope, receive, send)
                    return

                target_kind, tenant = resolve_host_target(master, raw_host, settings)
                if target_kind == "platform":
                    await app.state.platform_app(scope, receive, send)
                    return

                if path in ("/healthz", "/internal/caddy-allow-domain") or path.startswith("/static/"):
                    await self.inner_app(scope, receive, send)
                    return

                if target_kind == "unknown" or tenant is None:
                    resp = PlainTextResponse("Organization not found.", status_code=404)
                    await resp(scope, receive, send)
                    return

                allowed, code, msg = check_tenant_active(tenant)
                if not allowed:
                    resp = PlainTextResponse(msg, status_code=code)
                    await resp(scope, receive, send)
                    return

                t_storage, t_settings = app.state.tenant_pool.get(tenant)
                state = scope.setdefault("state", {})
                state["tenant"] = tenant
                state["tenant_slug"] = tenant["slug"]
                state["tenant_storage"] = t_storage
                state["tenant_settings"] = t_settings
                await self.inner_app(scope, receive, send)

        app.add_middleware(SaaSRoutingMiddleware)

        @app.get("/internal/caddy-allow-domain", include_in_schema=False)
        def caddy_allow_domain(domain: str = ""):
            clean = normalize_host(domain)
            base = normalize_host(settings.base_domain)
            if clean == normalize_host(settings.platform_host) or clean == base:
                return PlainTextResponse("ok", status_code=200)
            master = getattr(app.state, "master_db", None)
            if master is None:
                return PlainTextResponse("Platform not ready", status_code=503)
            if base and clean.endswith(f".{base}"):
                slug = clean[: -(len(base) + 1)]
                if slug and "." not in slug and master.get_tenant_by_slug(slug) is not None:
                    return PlainTextResponse("ok", status_code=200)
                return PlainTextResponse("Tenant not registered", status_code=404)
            if master.get_tenant_by_domain(clean) is not None:
                return PlainTextResponse("ok", status_code=200)
            return PlainTextResponse("Domain not registered", status_code=404)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        # Same policy the Caddy proxy sets, so a deployment without it is covered too (SEC-07).
        hdrs = PLATFORM_SECURITY_HEADERS if (settings.saas_mode and getattr(request.state, "tenant_slug", None) is None) else SECURITY_HEADERS
        for name, value in hdrs.items():
            response.headers.setdefault(name, value)
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers["X-Processing-Time-Ms"] = f"{elapsed_ms:.1f}"
        if settings.saas_mode:
            import json as _json

            logger.info(
                _json.dumps(
                    {
                        "request_id": request.state.request_id,
                        "tenant_slug": getattr(request.state, "tenant_slug", None) or "platform",
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "duration_ms": round(elapsed_ms, 1),
                    }
                )
            )
        if elapsed_ms > 2000:  # find what makes the app feel stuck
            logger.warning("slow request %.0f ms %s %s -> %s", elapsed_ms, request.method,
                           request.url.path, response.status_code)

        # Cache policy. Assets are linked with ?v=<content hash>, so an unchanged
        # URL really is immutable and a changed file gets a new URL — that is what
        # stops phones from running week-old CSS.
        path = request.url.path
        if path.startswith("/static/"):
            if "v" in request.query_params:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        elif path in ("/sw.js", "/manifest.webmanifest", "/kiosk.webmanifest"):
            response.headers["Cache-Control"] = "no-cache"
        elif response.headers.get("content-type", "").startswith("text/html"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, exc: RequestValidationError):
        """A form submitted with something missing goes back to its page with a plain message.

        API callers (and anything asking for JSON) still get the usual 422 JSON body.
        """
        errors = exc.errors()
        friendly = {
            "employee_ids": "select at least one employee",
            "slip_ids": "select at least one payslip",
            "file": "choose a file to upload",
            "files": "choose a file to upload",
            "_csrf": "reload the page and try again",
        }
        parts: list[str] = []
        for error in errors:
            loc = error.get("loc") or ()
            field = str(loc[-1]) if loc else ""
            text = friendly.get(field) or (f"fill in {field.replace('_', ' ')}" if field else "")
            if text and text not in parts:
                parts.append(text)
        message = ("Please " + "; ".join(parts) + ".") if parts else \
            "Some details were missing or not valid. Please check the form and try again."
        if request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"detail": jsonable_encoder(errors), "error": {"message": message}},
                                status_code=422)
        referer = request.headers.get("referer", "")
        parsed = urlsplit(referer)
        if referer and parsed.netloc == request.url.netloc and request.method != "GET":
            query = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("ok", "err")]
            query.append(("err", message))
            target = (parsed.path or "/") + "?" + urlencode(query)
            return RedirectResponse(target, status_code=303)
        session = get_session(request)
        eff_settings = getattr(request.state, "tenant_settings", None) or settings
        return templates.TemplateResponse(
            request, "error.html",
            {"request": request, "active": "", "user": session, "org_name": eff_settings.org_name, "brand": BRAND,
             "code": 400, "title": "Something is missing", "detail": message, "ok_message": None,
             "err_message": None, "csrf_token": session.csrf if session else "", "today": None,
             "settings": eff_settings},
            status_code=400,
        )

    @app.exception_handler(403)
    async def forbidden(request: Request, exc):  # noqa: ANN001
        detail = getattr(exc, "detail", None) or "You do not have access to this page."
        if request.url.path.startswith(("/api/", "/static/")) or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"error": {"message": detail}, "detail": detail}, status_code=403)
        session = get_session(request)
        eff_settings = getattr(request.state, "tenant_settings", None) or settings
        return templates.TemplateResponse(
            request, "error.html",
            {"request": request, "active": "", "user": session, "org_name": eff_settings.org_name, "brand": BRAND,
             "code": 403, "title": "Not allowed", "detail": detail, "ok_message": None, "err_message": None,
             "csrf_token": session.csrf if session else "", "today": None, "settings": eff_settings},
            status_code=403,
        )

    @app.exception_handler(404)
    async def not_found(request: Request, exc):  # noqa: ANN001
        if request.url.path.startswith(("/api/", "/static/")):
            return JSONResponse({"error": {"message": "Not found"}}, status_code=404)
        session = get_session(request)
        eff_settings = getattr(request.state, "tenant_settings", None) or settings
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "active": "",
                "user": session,
                "org_name": eff_settings.org_name,
                "brand": BRAND,
                "code": 404,
                "title": "Page not found",
                "detail": "That page does not exist. Check the address or head back to the dashboard.",
                "ok_message": None,
                "err_message": None,
                "csrf_token": session.csrf if session else "",
                "today": None,
                "settings": eff_settings,
            },
            status_code=404,
        )

    from .services import employees as employees_service

    @app.exception_handler(employees_service.ValidationError)
    async def employee_validation_error(request: Request, exc: employees_service.ValidationError):
        detail = str(exc) or "Requested employee record is unavailable."
        if request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"error": {"message": detail}, "detail": detail}, status_code=400)
        session = get_session(request)
        eff_settings = getattr(request.state, "tenant_settings", None) or settings
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "request": request,
                "active": "",
                "user": session,
                "org_name": eff_settings.org_name,
                "brand": BRAND,
                "code": 400,
                "title": "Record unavailable",
                "detail": detail,
                "ok_message": None,
                "err_message": None,
                "csrf_token": session.csrf if session else "",
                "today": None,
                "settings": eff_settings,
            },
            status_code=400,
        )

    from fastapi import Depends
    from .entitlements import require_module
    from .rate_limit import rate_limit_tenant
    from .rbac import require_staff_permission

    app.include_router(auth_routes.router)
    app.include_router(meta.router)
    app.include_router(dashboard.router)
    app.include_router(
        employees.router,
        dependencies=[Depends(require_staff_permission("employees.view"))],
    )
    app.include_router(
        regularizations.router,
        dependencies=[Depends(require_module("attendance")), Depends(require_staff_permission("attendance.manage"))],
    )
    app.include_router(
        attendance.router,
        dependencies=[Depends(require_module("attendance")), Depends(require_staff_permission("attendance.view"))],
    )
    app.include_router(
        leave.router,
        dependencies=[Depends(require_module("attendance")), Depends(require_staff_permission("leave.manage"))],
    )
    app.include_router(
        payroll.router,
        dependencies=[
            Depends(require_module("payroll")),
            Depends(require_staff_permission("payroll.manage")),
            Depends(rate_limit_tenant("payroll", limit=25, window_seconds=60)),
        ],
    )
    app.include_router(payslips.router)
    app.include_router(
        deductions.router,
        dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("payroll.manage"))],
    )
    app.include_router(me.router)
    app.include_router(account.router)
    app.include_router(
        engagement.router,
        dependencies=[Depends(require_staff_permission("announcements.manage"))],
    )
    app.include_router(records.router)
    app.include_router(
        tax.router,
        dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("tax_exits.manage"))],
    )
    app.include_router(
        exits.router,
        dependencies=[Depends(require_module("payroll")), Depends(require_staff_permission("tax_exits.manage"))],
    )
    app.include_router(
        appraisals.router,
        dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("appraisals.manage"))],
    )
    app.include_router(
        celebrations.router,
        dependencies=[Depends(require_staff_permission("announcements.manage"))],
    )
    app.include_router(
        field.router,
        dependencies=[Depends(require_module("biometric_kiosk"))],
    )
    app.include_router(
        admin.router,
        dependencies=[Depends(require_staff_permission("settings.manage"))],
    )
    app.include_router(
        kiosk.router,
        dependencies=[Depends(require_module("biometric_kiosk"))],
    )
    app.include_router(
        ai_hr.router,
        dependencies=[Depends(rate_limit_tenant("ai_hr", limit=40, window_seconds=60))],
    )
    app.include_router(inbox.router)
    app.include_router(
        letters.router,
        dependencies=[Depends(require_module("performance_docs")), Depends(require_staff_permission("letters_docs.manage"))],
    )
    app.include_router(
        loans.router,
        dependencies=[Depends(require_module("loans_expenses")), Depends(require_staff_permission("loans_expenses.manage"))],
    )
    app.include_router(passkeys.router)

    return app


app = create_app()
