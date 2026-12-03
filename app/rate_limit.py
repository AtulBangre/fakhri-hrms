"""Per-tenant token-bucket rate limiter for heavy SaaS routes."""

from __future__ import annotations

import threading
import time
from collections import defaultdict

from fastapi import HTTPException, Request, status


class TenantRateLimiter:
    """In-memory per-tenant sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = defaultdict(list)

    def check(self, key: str, *, limit: int, window_seconds: int) -> None:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._hits[key] if now - t < window_seconds]
            if len(recent) >= limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded for this organization. Please retry shortly.",
                )
            recent.append(now)
            self._hits[key] = recent


_LIMITER = TenantRateLimiter()


def rate_limit_tenant(bucket: str, *, limit: int = 30, window_seconds: int = 60):
    """FastAPI dependency enforcing per-tenant rate limits when ``saas_mode=True``."""

    def _dep(request: Request) -> None:
        settings = getattr(request.state, "tenant_settings", None) or getattr(request.app.state, "settings", None)
        if settings is None or not getattr(settings, "saas_mode", False):
            return
        slug = getattr(request.state, "tenant_slug", None) or "default"
        _LIMITER.check(f"{slug}:{bucket}", limit=limit, window_seconds=window_seconds)

    return _dep
