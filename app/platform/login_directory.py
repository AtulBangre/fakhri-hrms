"""Hashed sign-in directory: which organisation(s) a username, email or mobile belongs to.

The universal mobile app lets people sign in without typing a company code. Doing that
by trying the password in every tenant database was a credential-stuffing tool and
opened every database on each request. Instead, the platform keeps a keyed hash of
each known identifier and the slug(s) it belongs to, so a login only ever checks the
one or two organisations the person actually works for.

Only HMAC-SHA256 digests are stored (key derived from the platform secret), never the
identifiers themselves. Entries are added when users sign in, when tenants are
provisioned or onboarded from Excel, and by a one-time backfill at start-up.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from pathlib import Path
from typing import Any, Iterable

from ..config import Settings
from .master_db import MasterStorage

logger = logging.getLogger("hrms.platform.login_directory")


def _key(settings: Settings) -> bytes:
    from .auth import derive_key

    return derive_key(settings, "login-directory")


def normalise(identifier: str) -> str:
    value = (identifier or "").strip().lower()
    digits = "".join(ch for ch in value if ch.isdigit())
    # Indian mobile numbers are typed as 98765 43210, +91 98765-43210 or 09876543210.
    if digits and len(digits) >= 10 and all(ch.isdigit() or ch in " +-()" for ch in value):
        return digits[-10:]
    return value


def ident_hash(settings: Settings, identifier: str) -> str:
    return hmac.new(_key(settings), normalise(identifier).encode("utf-8"), hashlib.sha256).hexdigest()


def remember(master: MasterStorage | None, settings: Settings, slug: str, identifiers: Iterable[str | None]) -> None:
    """Record that ``identifiers`` sign in to ``slug`` (best effort, never raises)."""
    if master is None or not slug:
        return
    try:
        for ident in {normalise(i) for i in identifiers if i and str(i).strip()}:
            if len(ident) < 2:
                continue
            master.execute(
                "INSERT INTO login_directory (ident_hash, tenant_slug, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(ident_hash, tenant_slug) DO UPDATE SET updated_at = excluded.updated_at",
                (ident_hash(settings, ident), slug),
            )
    except Exception:  # pragma: no cover - the directory is an index, not a source of truth
        logger.exception("login directory update failed for tenant=%s", slug)


def forget_tenant(master: MasterStorage, slug: str) -> None:
    master.execute("DELETE FROM login_directory WHERE tenant_slug = ?", (slug,))
    # Reset the high-water mark too, so a restored organisation is fully re-indexed.
    master.execute("DELETE FROM platform_settings WHERE key = ?", (_hwm_key(slug),))


def candidates(master: MasterStorage, settings: Settings, identifier: str) -> list[str]:
    rows = master.query(
        "SELECT tenant_slug FROM login_directory WHERE ident_hash = ? ORDER BY updated_at DESC LIMIT 5",
        (ident_hash(settings, identifier),),
    )
    return [r["tenant_slug"] for r in rows]


def identifiers_for_user(storage: Any, user: dict[str, Any]) -> list[str]:
    values = [user.get("username"), user.get("email")]
    if user.get("employee_id"):
        emp = storage.query_one("SELECT phone, email FROM employees WHERE id = ?", (user["employee_id"],))
        if emp:
            values += [emp.get("phone"), emp.get("email")]
    return [v for v in values if v]


def _hwm_key(slug: str) -> str:
    return f"login_dir_hwm:{slug}"


def sync_tenant(master: MasterStorage, base_settings: Settings, slug: str, db_path: str | Path) -> int:
    """Index users added to one tenant since the last run. Returns identifiers written.

    Reads the tenant file over a read-only connection (no migrations, no pool churn) and
    keeps a per-tenant high-water mark of ``users.id`` in ``platform_settings``, so each
    run after the first costs one indexed ``MAX(id)`` lookup per organisation.
    """
    import sqlite3

    path = Path(db_path)
    if not path.is_file():
        return 0
    row = master.query_one("SELECT value FROM platform_settings WHERE key = ?", (_hwm_key(slug),))
    last = int(row["value"]) if row and str(row["value"]).isdigit() else 0
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:  # pragma: no cover
        return 0
    conn.row_factory = sqlite3.Row
    written = 0
    try:
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM users").fetchone()[0]
        if int(top) <= last:
            return 0
        users = conn.execute(
            "SELECT u.id, u.username, u.email, e.phone AS emp_phone, e.email AS emp_email "
            "FROM users u LEFT JOIN employees e ON e.id = u.employee_id "
            "WHERE u.id > ? AND u.active = 1 ORDER BY u.id",
            (last,),
        ).fetchall()
        for u in users:
            idents = [u["username"], u["email"], u["emp_phone"], u["emp_email"]]
            remember(master, base_settings, slug, idents)
            written += len([i for i in idents if i])
        master.execute(
            "INSERT INTO platform_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_hwm_key(slug), str(int(top))),
        )
    except sqlite3.Error:
        logger.exception("login directory sync failed for tenant=%s", slug)
    finally:
        conn.close()
    return written


def sync_all(master: MasterStorage, base_settings: Settings) -> int:
    """Bring the directory up to date for every live organisation (safe to call often)."""
    written = 0
    for tenant in master.query(
        "SELECT slug, db_path FROM tenants WHERE status IN ('active', 'trial', 'past_due') AND archived_at IS NULL"
    ):
        written += sync_tenant(master, base_settings, tenant["slug"], tenant["db_path"])
    if written:
        logger.info("login directory: indexed %d identifiers", written)
    return written


def backfill_if_empty(master: MasterStorage, base_settings: Settings) -> int:
    """Kept for callers of the old name; the sync is incremental now."""
    return sync_all(master, base_settings)
