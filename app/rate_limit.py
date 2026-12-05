"""Per-tenant rate limiter for heavy SaaS routes (payroll runs, bulk exports).

Counts are kept in the shared store (:mod:`app.shared_state`), so the limit is the same
with one worker or many. Only state-changing requests are counted: opening and
browsing payroll pages never trips the limit.
"""

from __future__ import annotations

from fastapi import HTTPException, Request, status

_COUNTED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class TenantRateLimiter:
    """Sliding-window limiter backed by the shared store."""

    def check(self, key: str, *, limit: int, window_seconds: int) -> None:
        from .shared_state import store

        if not store().allow(f"tenant_rl:{key}", limit=limit, window_seconds=window_seconds):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests for this organisation. Please wait a minute and try again.",
            )


_LIMITER = TenantRateLimiter()


def rate_limit_tenant(bucket: str, *, limit: int = 30, window_seconds: int = 60):
    """FastAPI dependency enforcing per-tenant rate limits when ``saas_mode=True``."""

    def _dep(request: Request) -> None:
        settings = getattr(request.state, "tenant_settings", None) or getattr(request.app.state, "settings", None)
        if settings is None or not getattr(settings, "saas_mode", False):
            return
        if request.method not in _COUNTED_METHODS:
            return
        slug = getattr(request.state, "tenant_slug", None) or "default"
        _LIMITER.check(f"{slug}:{bucket}", limit=limit, window_seconds=window_seconds)

    return _dep
