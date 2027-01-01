"""FastAPI application factory for the Fakhri HRMS.

Run locally::

    ./.venv/bin/python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8100

or use the helper, which also prints the generated logins::

    ./.venv/bin/python3 cli.py serve
"""

from __future__ import annotations

import logging
import re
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
from .db import SUPPORT_ACTOR, Storage
from .deps import STATIC_DIR, get_session, templates
from .face import FaceService
from .notify import NotificationWorker
from .services.sync_supabase import SupabaseSyncWorker
from .routes import (
    account, admin, ai_hr, attendance, auth_routes, billing, dashboard, deductions, employees, external_scores, feedback, inbox, passkeys,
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
        "style-src 'self' 'unsafe-inline'; font-src 'self'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    ),
}

#: The gate kiosk is outside the redesign and still loads its own web fonts.
KIOSK_SECURITY_HEADERS = {
    **SECURITY_HEADERS,
    "Content-Security-Policy": SECURITY_HEADERS["Content-Security-Policy"].replace(
        "style-src 'self' 'unsafe-inline'; font-src 'self'; ",
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; ",
    ),
}

PLATFORM_SECURITY_HEADERS = {
    **SECURITY_HEADERS,
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://checkout.razorpay.com; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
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


#: Pages that show salary, bank, tax or billing details: never kept in the browser cache.
#: The kiosk scanner keeps its earlier policy too (its offline copy is the service worker's).
_SENSITIVE_PREFIXES = (
    "/kiosk",
    "/payroll", "/payslips", "/me/payslips", "/tax", "/me/tax", "/billing", "/me/profile",
    "/verify-payslip", "/deductions", "/loans", "/me/loans",
)
_SENSITIVE_PATTERNS = (
    re.compile(r"^/employees/\d+(/edit|/payslips.*)?/?$"),  # profile shows salary and bank details
    re.compile(r"^/exits/\d+/(settlement|fnf).*$"),
    re.compile(r"^/employees/new/?$"),
)


def _is_sensitive_page(path: str) -> bool:
    if any(path == p or path.startswith(p + "/") or path.startswith(p + "?") for p in _SENSITIVE_PREFIXES):
        return True
    return any(rx.match(path) for rx in _SENSITIVE_PATTERNS)


def _startup_security_checks(settings: Settings) -> None:
    """Warn (or, with HRMS_STRICT_PRODUCTION=1, refuse to start) on unsafe production settings."""
    problems: list[str] = []
    if settings.saas_mode:
        if not (settings.secret_key or "").strip():
            problems.append("HRMS_SECRET_KEY is not set (a generated key in data/ is used; back it up or set it).")
        if not settings.secure_cookies:
            problems.append("HRMS_SECURE_COOKIES is off: session cookies would travel over plain HTTP.")
        if settings.api_docs:
            problems.append("HRMS_API_DOCS is on: the API schema is public.")
        if not (settings.base_domain or "").strip() or settings.base_domain in ("localhost", "127.0.0.1"):
            problems.append("HRMS_BASE_DOMAIN is not a real domain.")
        import os

        if settings.razorpay_key_id and not settings.razorpay_webhook_secret:
            problems.append("RAZORPAY_WEBHOOK_SECRET is not set: webhooks would be verified with the API secret.")
        if not os.environ.get("HRMS_BACKUP_KEY"):
            logger.warning("PRODUCTION ADVICE: set HRMS_BACKUP_KEY so backups do not depend on HRMS_SECRET_KEY.")
    for msg in problems:
        logger.warning("PRODUCTION CHECK: %s", msg)
    if problems and getattr(settings, "strict_production", False):
        raise RuntimeError("Unsafe production configuration: " + " ".join(problems))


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

    from . import shared_state

    shared_state.configure(settings.data_dir / "shared_state.db")
    _startup_security_checks(settings)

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
        app.state.platform_app.state.face = app.state.face

        from .platform import login_directory

        try:  # quick after the first run: one MAX(id) per organisation
            login_directory.sync_all(master_db, settings)
        except Exception:  # pragma: no cover - an index problem must never stop the app
            logger.exception("login directory sync failed")

        import threading as _threading

        directory_stop = _threading.Event()
        app.state.directory_stop = directory_stop

        def _directory_loop() -> None:
            # New employees can use the mobile app without a company code within minutes.
            while not directory_stop.wait(60):
                try:
                    from datetime import datetime, timezone

                    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    master_db.execute("DELETE FROM platform_live_otps WHERE expires_at <= ?", (now_iso,))
                except Exception:  # pragma: no cover
                    logger.exception("platform OTP purge failed")
                try:
                    login_directory.sync_all(master_db, settings)
                except Exception:  # pragma: no cover
                    logger.exception("login directory sync failed")

        _threading.Thread(target=_directory_loop, name="login-directory-sync", daemon=True).start()

        def _backup_loop() -> None:
            from datetime import datetime, timezone

            from .platform.backup_offsite import run_daily_backup
            from .platform.public_api import send_platform_email
            from .shared_state import store

            while not directory_stop.wait(300):
                try:
                    now = datetime.now(timezone.utc)
                    # one run per day, also while two copies of the app overlap during a deploy
                    if now.hour != int(settings.daily_backup_hour) or not store().consume_once(
                        f"daily-backup:{now:%Y-%m-%d}", time.time() + 86400
                    ):
                        continue
                    outcome = run_daily_backup(master_db, settings)
                    if not outcome["ok"]:
                        for row in master_db.query("SELECT email FROM platform_admins WHERE is_active = 1"):
                            send_platform_email(settings, row["email"], "Fakhri HRMS: the daily backup failed",
                                                "<p>Today's backup did not finish. The reason is in the platform audit log.</p>")
                except Exception:  # pragma: no cover
                    logger.exception("daily backup loop failed")

        if settings.daily_backup_hour.isdigit() and int(settings.daily_backup_hour) < 24:
            _threading.Thread(target=_backup_loop, name="daily-backup", daemon=True).start()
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
        app.state.supabase_sync = SupabaseSyncWorker(None, settings, master_db=master_db)
        app.state.supabase_sync.start()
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
        if getattr(app.state, "directory_stop", None) is not None:
            app.state.directory_stop.set()
        if hasattr(app.state, "tenant_pool"):
            app.state.tenant_pool.close_all()
        if hasattr(app.state, "master_db"):
            app.state.master_db.close()
        app.state.storage.close()
        shared_state.store().close()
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
        import html as _html

        import anyio.to_thread
        from starlette.responses import HTMLResponse, JSONResponse as _JSONResponse, PlainTextResponse
        from .tenant_resolver import normalize_host, path_allowed, resolve_host_target, tenant_access

        def _blocked_response(path: str, code: int, msg: str, level: str):
            if path.startswith("/api/"):
                return _JSONResponse({"error": msg, "access": level}, status_code=code)
            link = '<p><a href="/billing">Open Billing</a> &middot; <a href="/logout">Sign out</a></p>' if level != "blocked" else ""
            body = (
                "<!doctype html><html lang=\"en-IN\"><head><meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Workspace unavailable</title>"
                "<style>body{font-family:system-ui,sans-serif;max-width:34rem;margin:12vh auto;padding:0 1.2rem;color:#1f2937}"
                "a{color:#2563eb}</style></head><body><h1>Workspace unavailable</h1>"
                f"<p>{_html.escape(msg)}</p>{link}</body></html>"
            )
            return HTMLResponse(body, status_code=code)

        def _support_admin(scope, entry) -> str | None:
            """Email of the support person behind this request, or ``None`` for the customer's own logins."""
            from starlette.requests import Request as _Req

            from .auth import read_session_token

            session = read_session_token(_Req(scope).cookies.get(entry.settings.session_cookie), entry.settings)
            return (session.support_admin or "support") if session is not None and session.support_mode else None

        #: What would let platform support back in after the 15-minute session ends, whatever the tenant allows.
        SUPPORT_NEVER = re.compile(
            r"^/(settings/users(/|$)|account/passkeys|api/passkey/|employees/\d+/portal(/|$)|api/kiosk/devices|"
            r"api/push/|mobile/register-device|me/password)")

        def _support_read_only_refusal(scope, entry):
            """Support sessions cannot change anything when the tenant chose read-only support."""
            from starlette.requests import Request as _Req

            from .auth import read_session_token

            session = read_session_token(_Req(scope).cookies.get(entry.settings.session_cookie), entry.settings)
            if session is None or not session.support_mode:
                return None
            if SUPPORT_NEVER.match(scope.get("path", "")):
                return _blocked_response(scope.get("path", ""), 403,
                                         "Support sessions cannot change logins, passwords or devices. "
                                         "The company's own admin has to do this.", "blocked")
            if entry.storage.get_setting("support_access", "full") == "full":
                return None
            return _blocked_response(scope.get("path", ""), 403,
                                     "This organisation allows read-only support access. Changes are not permitted.",
                                     "blocked")

        class SaaSRoutingMiddleware:
            """Host -> tenant routing, lifecycle enforcement and safe use of pooled databases.

            Blocking work (``master.db`` lookups, opening a tenant database) runs in the thread
            pool so one cold tenant never stalls the event loop for everybody else.
            """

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
                pool = getattr(app.state, "tenant_pool", None)
                if master is None or pool is None:
                    await self.inner_app(scope, receive, send)
                    return

                host_key = normalize_host(raw_host)
                cached = pool.cached_host(host_key)
                if cached is None:
                    target_kind, tenant = await anyio.to_thread.run_sync(resolve_host_target, master, raw_host, settings)
                    # Never cache a miss: a workspace created a moment ago must be reachable at once.
                    if target_kind == "platform" or (target_kind == "tenant" and tenant is not None):
                        pool.remember_host(host_key, target_kind, tenant)
                else:
                    target_kind, tenant = cached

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

                level, code, msg = tenant_access(tenant)
                if not path_allowed(level, scope.get("method", "GET"), path):
                    await _blocked_response(path, code, msg, level)(scope, receive, send)
                    return

                entry = await anyio.to_thread.run_sync(pool.acquire, tenant)
                try:
                    if scope.get("method", "GET") not in ("GET", "HEAD", "OPTIONS") and path != "/logout":
                        refused = await anyio.to_thread.run_sync(_support_read_only_refusal, scope, entry)
                        if refused is not None:
                            await refused(scope, receive, send)
                            return
                    # Requests run in their own context, so this never reaches another request.
                    SUPPORT_ACTOR.set(_support_admin(scope, entry))
                    state = scope.setdefault("state", {})
                    state["tenant"] = tenant
                    state["tenant_slug"] = tenant["slug"]
                    state["tenant_storage"] = entry.storage
                    state["tenant_settings"] = entry.settings
                    state["tenant_access"] = level
                    state["tenant_access_message"] = msg
                    await self.inner_app(scope, receive, send)
                finally:
                    pool.release(entry)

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
        if (settings.saas_mode and getattr(request.state, "tenant_slug", None) is None) or request.url.path.startswith("/billing"):
            hdrs = PLATFORM_SECURITY_HEADERS
        elif request.url.path == "/kiosk":
            hdrs = KIOSK_SECURITY_HEADERS
        else:
            hdrs = SECURITY_HEADERS
        for name, value in hdrs.items():
            response.headers.setdefault(name, value)
        if getattr(request.state, "tenant_slug", None) is not None or request.url.path in ("/login", "/verify-payslip"):
            response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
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
            # Ordinary pages may be kept by this browser only, so Back restores them as
            # they were left (scroll, open tab, filters). Pay, tax, bank and billing
            # pages are never stored. Logout clears the browser cache (Clear-Site-Data).
            # A page rendered in answer to a form (a new password shown once) is never stored either.
            keep_out = (
                request.method != "GET"
                or "no-store" in response.headers.get("cache-control", "")
                or _is_sensitive_page(path)
            )
            response.headers["Cache-Control"] = "no-store" if keep_out else "private, no-cache"
        reply = _inplace_reply(request, response)
        if reply is not None:
            return reply
        _apply_flash(request, response)
        return response

    def _inplace_reply(request: Request, response):
        """An approval sent by inplace.js gets ``{ok, message, location}`` instead of a redirect.

        Routes stay unchanged: whatever they redirect to (with its one-time message) is
        reported here, and the page updates the row from ``location`` itself. Without
        JavaScript the same form posts normally and gets the redirect.
        """
        from fastapi.responses import JSONResponse

        from .navigation import FLASH_HEADER, decode_pending

        if request.method != "POST" or request.headers.get("x-hrms-inplace") != "1":
            return None
        if response.status_code not in (301, 302, 303, 307, 308):
            return None
        pending = response.headers.get(FLASH_HEADER)
        data = decode_pending(pending) if pending else {}
        reply = JSONResponse(
            {"ok": not data.get("err"), "message": data.get("err") or data.get("ok") or "",
             "location": response.headers.get("location", "")},
            headers={"Cache-Control": "no-store"},
        )
        skip = {b"location", b"content-length", b"content-type", b"cache-control", FLASH_HEADER.encode()}
        reply.raw_headers.extend((k, v) for k, v in response.raw_headers if k.lower() not in skip)
        return reply

    def _apply_flash(request: Request, response) -> None:
        """Turn a redirect's message into a signed one-time cookie, or clear one just shown."""
        from .navigation import FLASH_COOKIE, FLASH_HEADER, decode_pending, flash_scope, sign_flash

        eff = getattr(request.state, "tenant_settings", None) or settings
        pending = response.headers.get(FLASH_HEADER)
        if pending is not None:
            del response.headers[FLASH_HEADER]
            data = decode_pending(pending)
            if data:
                response.set_cookie(
                    FLASH_COOKIE, sign_flash(eff.secret_key, flash_scope(request), data),
                    max_age=120, httponly=True, samesite="lax", secure=eff.secure_cookies, path="/",
                )
                return
        if getattr(request.state, "flash_consumed", False) and \
                response.headers.get("content-type", "").startswith("text/html"):
            response.delete_cookie(FLASH_COOKIE, path="/", httponly=True, samesite="lax", secure=eff.secure_cookies)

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
        wrong: list[str] = []
        for error in errors:
            loc = error.get("loc") or ()
            field = str(loc[-1]) if loc else ""
            if error.get("type") == "value_error":  # filled in, but wrong: say what is wrong
                said = str((error.get("ctx") or {}).get("error") or "")
                if said and said not in wrong:
                    wrong.append(said)
                continue
            text = friendly.get(field) or (f"fill in {field.replace('_', ' ')}" if field else "")
            if text and text not in parts:
                parts.append(text)
        message = " ".join(wrong + (["Please " + "; ".join(parts) + "."] if parts else [])) if wrong or parts else \
            "Some details were missing or not valid. Please check the form and try again."
        if request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"detail": jsonable_encoder(errors), "error": {"message": message}},
                                status_code=422)
        referer = request.headers.get("referer", "")
        parsed = urlsplit(referer)
        if referer and parsed.netloc == request.url.netloc and request.method != "GET":
            from .deps import redirect as _redirect

            query = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("ok", "err")]
            target = (parsed.path or "/") + (("?" + urlencode(query)) if query else "")
            return _redirect(target, err=message)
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
    if settings.saas_mode:
        app.include_router(billing.router)
    app.include_router(
        engagement.router,
        dependencies=[Depends(require_staff_permission("announcements.manage"))],
    )
    app.include_router(feedback.router)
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
        external_scores.router,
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
