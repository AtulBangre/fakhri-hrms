"""Host-to-tenant resolution and subscription access checks for SaaS mode."""

from __future__ import annotations

from typing import Any

from .config import Settings
from .platform.master_db import MasterStorage


def normalize_host(raw_host: str | None) -> str:
    if not raw_host:
        return ""
    return raw_host.split(":", 1)[0].strip().lower()


def resolve_host_target(
    master: MasterStorage,
    raw_host: str | None,
    settings: Settings,
) -> tuple[str, dict[str, Any] | None]:
    """Return ``('platform', None)``, ``('tenant', tenant_row)``, or ``('unknown', None)``."""
    host = normalize_host(raw_host)
    if host and host == normalize_host(settings.platform_host):
        return "platform", None

    # Local testserver / localhost / root domain -> primary tenant ('fakhri')
    base = normalize_host(settings.base_domain)
    if not host or host in ("localhost", "127.0.0.1", "testserver", base):
        return "tenant", master.get_primary_tenant()

    # Custom domain match
    by_domain = master.get_tenant_by_domain(host)
    if by_domain is not None:
        return "tenant", by_domain

    # Subdomain <slug>.<base_domain>
    suffix = f".{base}"
    if base and host.endswith(suffix):
        slug = host[: -len(suffix)]
        if slug and "." not in slug:
            return "tenant", master.get_tenant_by_slug(slug)

    return "unknown", None


def check_tenant_active(tenant: dict[str, Any]) -> tuple[bool, int, str]:
    """Return ``(allowed, status_code, message)``."""
    if tenant.get("is_primary"):
        return True, 200, ""
    status_val = tenant.get("status", "active")
    if status_val == "suspended":
        return False, 403, "Organization account is suspended. Please contact platform support."
    if status_val == "expired":
        return False, 402, "Organization subscription has expired. Please renew to continue."
    return True, 200, ""
