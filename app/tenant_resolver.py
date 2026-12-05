"""Host-to-tenant resolution and subscription access checks for SaaS mode."""

from __future__ import annotations

from datetime import datetime, timezone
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


#: Full access continues this many days after a trial or subscription ends (banner shown).
GRACE_DAYS = 3
#: Then the organisation is read-only (data, payslips, exports, kiosk punches still work) for this long.
PAST_DUE_DAYS = 30

#: Paths that keep working while an organisation is past due (read-only) or expired.
_ALWAYS_OPEN_PREFIXES = (
    "/login", "/logout", "/set-password", "/forgot-password", "/reset-password", "/auth/",
    "/billing", "/static/", "/healthz", "/offline", "/sw.js", "/manifest.webmanifest",
    "/kiosk.webmanifest", "/favicon.ico", "/account/data-export",
)
#: Attendance keeps flowing while past due, so payroll for the overdue month is not lost.
_PAST_DUE_WRITE_PREFIXES = ("/api/kiosk/", "/kiosk", "/api/field/", "/me/password")


def _parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def subscription_end(tenant: dict[str, Any]) -> datetime | None:
    """When paid access (or the trial) ends; ``None`` = no end date (manually billed)."""
    sub = _parse_ts(tenant.get("sub_expires_at"))
    if sub is not None:
        return sub
    if tenant.get("status") in ("trial", "past_due"):
        return _parse_ts(tenant.get("trial_ends_at"))
    return None


def effective_status(tenant: dict[str, Any], now: datetime | None = None) -> str:
    """The status that applies right now, even before the daily billing job has run."""
    if tenant.get("is_primary"):
        return "active"
    if tenant.get("archived_at"):
        return "archived"
    status_val = str(tenant.get("status") or "").strip().lower()
    if status_val in ("active", "trial", "past_due"):
        end = subscription_end(tenant)
        if end is not None:
            days_over = ((now or datetime.now(timezone.utc)) - end).total_seconds() / 86400.0
            if days_over > GRACE_DAYS + PAST_DUE_DAYS:
                return "expired"
            if days_over > GRACE_DAYS:
                return "past_due"
            if status_val == "past_due":
                return "active"  # renewed: the daily job will catch up
    return status_val


def tenant_access(tenant: dict[str, Any]) -> tuple[str, int, str]:
    """``(level, http_status, message)`` with level ``full``, ``read_only``, ``billing_only`` or ``blocked``."""
    status_val = effective_status(tenant)
    if status_val in ("active", "trial"):
        return "full", 200, ""
    if status_val == "past_due":
        return "read_only", 402, (
            "Your subscription is overdue, so this workspace is read-only. You can still view and export "
            "your data and the attendance kiosk keeps recording. Renew from the Billing page to restore full access."
        )
    if status_val == "expired":
        return "billing_only", 402, (
            "Your subscription has expired. Sign in as the company admin and renew from the Billing page, "
            "or export your data."
        )
    if status_val == "provisioning":
        return "blocked", 503, "This workspace is being set up. Please try again in a minute."
    if status_val == "suspended":
        return "blocked", 403, "Organization account is suspended. Please contact platform support."
    if status_val == "archived":
        return "blocked", 410, "This organization has been closed. Please contact platform support."
    return "blocked", 403, "This organization is not available. Please contact platform support."


def path_allowed(level: str, method: str, path: str) -> bool:
    """Whether a request may proceed at access ``level``."""
    if level == "full":
        return True
    if level == "blocked":
        return False
    if any(path == p.rstrip("/") or path.startswith(p) for p in _ALWAYS_OPEN_PREFIXES):
        return True
    if level == "read_only":
        if method in ("GET", "HEAD", "OPTIONS"):
            return True
        return any(path.startswith(p) for p in _PAST_DUE_WRITE_PREFIXES)
    return False  # billing_only


def check_tenant_active(tenant: dict[str, Any]) -> tuple[bool, int, str]:
    """``(allowed_to_sign_in, status_code, message)`` — kept for callers that only need a yes/no."""
    level, code, msg = tenant_access(tenant)
    if level == "blocked":
        return False, code, msg
    return True, 200, msg
