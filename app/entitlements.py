"""Level-1 SaaS Module Entitlement Engine (8 modular feature groups)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, HTTPException, Request, status

ALL_MODULES: tuple[str, ...] = (
    "core",
    "attendance",
    "biometric_kiosk",
    "payroll",
    "loans_expenses",
    "performance_docs",
    "omnichannel_apk",
    "ai_cloud",
)


def effective_modules(tenant: dict[str, Any] | None) -> set[str]:
    """Resolve ``(plan.modules | overrides.enable) - overrides.disable`` (always keeping ``core``)."""
    if tenant is None:
        return set(ALL_MODULES)
    base = set(json.loads(tenant.get("plan_modules_json") or '["core"]'))
    overrides = json.loads(tenant.get("module_overrides_json") or '{"enable":[],"disable":[]}')
    enabled = set(overrides.get("enable") or [])
    disabled = set(overrides.get("disable") or [])
    result = (base | enabled) - disabled
    result.add("core")
    return result


def has_module(request: Request, module_key: str) -> bool:
    settings = getattr(request.state, "tenant_settings", None) or getattr(request.app.state, "settings", None)
    if settings is None or not getattr(settings, "saas_mode", False):
        return True
    tenant = getattr(request.state, "tenant", None)
    if tenant is None:
        return True
    return module_key in effective_modules(tenant)


def require_module(module_key: str):
    """FastAPI dependency enforcing Level-1 SaaS module entitlements."""

    def _guard(request: Request) -> None:
        if not has_module(request, module_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Module '{module_key}' is not included in your current plan. Please upgrade.",
            )

    return _guard


def plan_usage(storage: Any, tenant: dict[str, Any] | None) -> dict[str, Any]:
    """Current usage against the plan's limits (``limit`` 0 = unlimited)."""
    def _count(sql: str) -> int:
        row = storage.query_one(sql) or {}
        return int(row.get("n") or 0)

    employees = _count("SELECT COUNT(*) AS n FROM employees WHERE status = 'active'")
    kiosk_users = _count("SELECT COUNT(*) AS n FROM users WHERE role = 'kiosk' AND active = 1")
    try:
        devices = _count("SELECT COUNT(*) AS n FROM kiosk_devices WHERE is_active = 1")
    except Exception:  # pragma: no cover - older databases
        devices = 0
    unlimited = tenant is None or bool(tenant.get("is_primary"))
    max_emp = 0 if unlimited else int(tenant.get("max_employees") or 25)
    max_kiosks = 0 if unlimited else int(tenant.get("max_kiosks") or 1)
    return {
        "employees": {"used": employees, "limit": max_emp},
        "kiosks": {"used": max(kiosk_users, devices), "limit": max_kiosks},
    }


def check_plan_limit(storage: Any, tenant: dict[str, Any] | None, resource: str, adding: int = 1) -> str | None:
    """``None`` when ``adding`` more of ``resource`` fits the plan, else a message for the user."""
    usage = plan_usage(storage, tenant)[resource]
    if usage["limit"] and usage["used"] + adding > usage["limit"]:
        noun = "employees" if resource == "employees" else "kiosk devices"
        return (f"Your plan allows {usage['limit']} active {noun} and you have {usage['used']}. "
                "Upgrade your plan from the Billing page to add more.")
    return None
