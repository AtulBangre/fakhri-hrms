"""Public API endpoints consumed by the independent Next.js website (``hrms.com``)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..auth import authenticate
from ..config import Settings
from ..db import Storage
from .auth import create_mobile_handoff_token
from .master_db import MasterStorage
from .provisioning import validate_slug

ALLOWED_PUBLIC_ORIGINS = frozenset(
    {
        "https://hrms.com",
        "https://www.hrms.com",
        "https://hrms.fakhriitservices.com",
        "http://localhost:3000",
        "https://localhost",
        "http://localhost",
        "capacitor://localhost",
    }
)

_LEAD_RATE_LOCK = threading.Lock()
_LEAD_RATE_HITS: dict[str, list[float]] = {}


def _cors_headers(request: Request) -> dict[str, str]:
    origin = request.headers.get("origin", "")
    if origin in ALLOWED_PUBLIC_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Vary": "Origin",
        }
    return {"Vary": "Origin"}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def _check_lead_rate_limit(ip: str, limit: int = 5, window_sec: int = 3600) -> None:
    now = time.monotonic()
    with _LEAD_RATE_LOCK:
        for k in list(_LEAD_RATE_HITS.keys()):
            valid = [t for t in _LEAD_RATE_HITS[k] if now - t < window_sec]
            if valid:
                _LEAD_RATE_HITS[k] = valid
            else:
                _LEAD_RATE_HITS.pop(k, None)
        hits = _LEAD_RATE_HITS.get(ip, [])
        if len(hits) >= limit:
            raise HTTPException(status_code=429, detail="Too many trial requests. Please try again later.")
        hits.append(now)
        _LEAD_RATE_HITS[ip] = hits


class TrialSignupPayload(BaseModel):
    company_name: str = Field(..., min_length=2, max_length=120)
    requested_slug: str = Field(..., min_length=3, max_length=32)
    contact_name: str = Field(..., min_length=2, max_length=100)
    email: str = Field(..., min_length=5, max_length=120)
    phone: str = Field(default="", max_length=30)
    employee_count_est: int = Field(default=15, ge=1, le=50000)
    plan_slug: str = Field(default="growth", max_length=32)


class MobileLoginPayload(BaseModel):
    identifier: str = Field(..., min_length=2, max_length=120)
    password: str = Field(..., min_length=1, max_length=200)
    slug: str | None = Field(default=None, max_length=32)


def build_public_router(get_master_fn: Any) -> APIRouter:
    router = APIRouter(prefix="/api/public", tags=["platform-public"])

    @router.options("/plans")
    @router.options("/signup-trial")
    @router.options("/mobile-login")
    def public_options(request: Request) -> Response:
        return Response(status_code=204, headers=_cors_headers(request))

    @router.get("/plans")
    def public_plans(request: Request) -> JSONResponse:
        master: MasterStorage = get_master_fn(request)
        rows = master.query(
            """
            SELECT slug, name, tagline, monthly_base_inr, yearly_base_inr,
                   per_employee_inr, max_employees, max_kiosks, max_storage_mb,
                   modules_json, whatsapp_tier, is_popular
            FROM plans
            WHERE is_active = 1
            ORDER BY monthly_base_inr ASC, id ASC
            """
        )
        plans = []
        for row in rows:
            plans.append(
                {
                    "plan_slug": row["slug"],
                    "name": row["name"],
                    "tagline": row["tagline"],
                    "monthly_base_inr": row["monthly_base_inr"],
                    "yearly_base_inr": row["yearly_base_inr"],
                    "per_employee_inr": row["per_employee_inr"],
                    "max_employees": row["max_employees"],
                    "max_kiosks": row["max_kiosks"],
                    "max_storage_mb": row["max_storage_mb"],
                    "modules": json.loads(row["modules_json"] or "[]"),
                    "whatsapp_tier": row["whatsapp_tier"],
                    "is_popular": bool(row["is_popular"]),
                }
            )
        min_emp_row = master.query_one("SELECT value FROM platform_settings WHERE key = 'meta_min_employees'")
        min_emp = int(min_emp_row["value"]) if min_emp_row and str(min_emp_row["value"]).isdigit() else 50
        return JSONResponse({"plans": plans, "meta_whatsapp_min_employees": min_emp}, headers=_cors_headers(request))

    @router.post("/signup-trial")
    def public_signup_trial(request: Request, payload: TrialSignupPayload) -> JSONResponse:
        _check_lead_rate_limit(_client_ip(request))
        try:
            clean_slug = validate_slug(payload.requested_slug)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        clean_email = payload.email.strip().lower()
        if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
            raise HTTPException(status_code=400, detail="Valid work email address is required.")

        master: MasterStorage = get_master_fn(request)
        plan_slug = payload.plan_slug.strip().lower()
        if master.query_one("SELECT id FROM plans WHERE slug = ? AND is_active = 1", (plan_slug,)) is None:
            raise HTTPException(status_code=400, detail="Invalid or inactive plan selected.")
        if master.get_tenant_by_slug(clean_slug) is not None:
            raise HTTPException(status_code=409, detail="Requested workspace slug is already taken.")
        if master.query_one(
            "SELECT id FROM trial_leads WHERE requested_slug = ? AND status = 'pending'",
            (clean_slug,),
        ) is not None:
            raise HTTPException(status_code=409, detail="A pending trial request already exists for this workspace slug.")

        lead_id = master.execute(
            """
            INSERT INTO trial_leads (
                company_name, requested_slug, contact_name, email,
                phone, employee_count_est, plan_slug, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                payload.company_name.strip(),
                clean_slug,
                payload.contact_name.strip(),
                clean_email,
                payload.phone.strip(),
                payload.employee_count_est,
                plan_slug,
            ),
        )
        return JSONResponse(
            {
                "ok": True,
                "lead_id": lead_id,
                "status": "pending",
                "message": "Your trial request has been submitted for approval.",
            },
            status_code=201,
            headers=_cors_headers(request),
        )

    @router.post("/mobile-login")
    def mobile_auto_login(request: Request, payload: MobileLoginPayload) -> Response:
        ip = _client_ip(request)
        _check_lead_rate_limit(f"mob:{ip}", limit=15, window_sec=600)

        master: MasterStorage = get_master_fn(request)
        base_settings: Settings = getattr(request.app.state, "settings", None) or Settings()
        ident = payload.identifier.strip()
        req_slug = (payload.slug or "").strip().lower() or None

        if req_slug:
            tenants = master.query(
                "SELECT * FROM tenants WHERE slug = ? AND status IN ('active', 'trial') AND archived_at IS NULL",
                (req_slug,),
            )
        else:
            tenants = master.query(
                "SELECT * FROM tenants WHERE status IN ('active', 'trial') AND archived_at IS NULL ORDER BY is_primary DESC, id ASC"
            )

        matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
        pool = getattr(request.app.state, "tenant_pool", None)
        for t in tenants:
            t_dict = dict(t)
            db_path = Path(t_dict["db_path"])
            if not db_path.is_file():
                continue
            if pool is not None:
                t_storage, _ = pool.get(t_dict)
                user = authenticate(t_storage, ident, payload.password)
            else:
                t_settings = replace(
                    base_settings,
                    saas_mode=True,
                    org_name=t_dict["org_name"],
                    data_dir=db_path.parent,
                    db_filename=db_path.name,
                    face_collection=t_dict["face_collection"],
                )
                t_storage = Storage(t_settings)
                try:
                    user = authenticate(t_storage, ident, payload.password)
                finally:
                    t_storage.close()
            if user is not None:
                matches.append((t_dict, dict(user)))

        if not matches:
            return JSONResponse(
                {"ok": False, "error": "Invalid username, email, mobile or password."},
                status_code=401,
                headers=_cors_headers(request),
            )

        base_dom = base_settings.base_domain or "hrms.fakhriitservices.com"
        scheme = "http" if base_dom == "localhost" else "https"
        if len(matches) > 1 and not req_slug:
            orgs = [
                {
                    "slug": t["slug"],
                    "org_name": t["org_name"],
                    "domain": t.get("custom_domain") or f"{t['slug']}.{base_dom}",
                }
                for t, _ in matches
            ]
            return JSONResponse(
                {"ok": True, "status": "multiple", "organizations": orgs},
                status_code=200,
                headers=_cors_headers(request),
            )

        t, user = matches[0]
        tok = create_mobile_handoff_token(base_settings, t["slug"], int(user["id"]))
        host = t.get("custom_domain") or f"{t['slug']}.{base_dom}"
        workspace_url = f"{scheme}://{host}"
        return JSONResponse(
            {
                "ok": True,
                "status": "authenticated",
                "slug": t["slug"],
                "org_name": t["org_name"],
                "workspace_url": workspace_url,
                "handoff_url": f"{workspace_url}/auth/handoff?token={tok}",
            },
            status_code=200,
            headers=_cors_headers(request),
        )

    return router
