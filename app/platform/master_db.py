"""Central SaaS metadata database (``master.db``) for Platform Owner operations."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MASTER_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS platform_admins (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    full_name     TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1,
    totp_secret   TEXT,
    last_login_at TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS plans (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    slug             TEXT NOT NULL UNIQUE,
    name             TEXT NOT NULL,
    tagline          TEXT NOT NULL DEFAULT '',
    monthly_base_inr REAL NOT NULL DEFAULT 0,
    yearly_base_inr  REAL NOT NULL DEFAULT 0,
    per_employee_inr REAL NOT NULL DEFAULT 0,
    max_employees    INTEGER NOT NULL DEFAULT 25,
    max_kiosks       INTEGER NOT NULL DEFAULT 1,
    max_storage_mb   INTEGER NOT NULL DEFAULT 512,
    modules_json     TEXT NOT NULL DEFAULT '["core","attendance"]',
    whatsapp_tier    TEXT NOT NULL DEFAULT 'none',
    is_popular       INTEGER NOT NULL DEFAULT 0,
    is_active        INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tenants (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    slug                   TEXT NOT NULL UNIQUE,
    org_name               TEXT NOT NULL,
    custom_domain          TEXT UNIQUE,
    status                 TEXT NOT NULL DEFAULT 'active',
    is_primary             INTEGER NOT NULL DEFAULT 0,
    plan_id                INTEGER NOT NULL REFERENCES plans(id),
    db_path                TEXT NOT NULL,
    uploads_dir            TEXT NOT NULL,
    face_collection        TEXT NOT NULL,
    module_overrides_json  TEXT NOT NULL DEFAULT '{"enable":[],"disable":[]}',
    whatsapp_mode          TEXT NOT NULL DEFAULT 'inherit',
    whatsapp_meta_unlocked INTEGER NOT NULL DEFAULT 0,
    trial_ends_at          TEXT,
    archived_at            TEXT,
    created_at             TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tenant_subscriptions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id          INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    plan_id            INTEGER NOT NULL REFERENCES plans(id),
    invoice_number     TEXT NOT NULL UNIQUE,
    gateway_payment_id TEXT UNIQUE,
    billing_cycle      TEXT NOT NULL DEFAULT 'monthly',
    amount_paid_inr    REAL NOT NULL DEFAULT 0,
    payment_method     TEXT NOT NULL DEFAULT 'manual',
    starts_at          TEXT NOT NULL,
    expires_at         TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'paid',
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS platform_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS platform_audit_log (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_email        TEXT NOT NULL,
    action             TEXT NOT NULL,
    target_tenant_slug TEXT,
    details_json       TEXT NOT NULL DEFAULT '{}',
    ip_address         TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trial_leads (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    company_name       TEXT NOT NULL,
    requested_slug     TEXT NOT NULL,
    contact_name       TEXT NOT NULL,
    email              TEXT NOT NULL,
    phone              TEXT NOT NULL DEFAULT '',
    employee_count_est INTEGER NOT NULL DEFAULT 10,
    plan_slug          TEXT NOT NULL DEFAULT 'growth',
    status             TEXT NOT NULL DEFAULT 'pending',
    reviewed_by        TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Hashed sign-in identifiers -> organisations, so the mobile app can find a user's
-- workspace without testing a password against every tenant.
CREATE TABLE IF NOT EXISTS login_directory (
    ident_hash  TEXT NOT NULL,
    tenant_slug TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (ident_hash, tenant_slug)
);

-- Every Razorpay order the platform creates; verify and webhook trust only this row.
CREATE TABLE IF NOT EXISTS razorpay_orders (
    order_id      TEXT PRIMARY KEY,
    tenant_id     INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    plan_id       INTEGER NOT NULL REFERENCES plans(id),
    billing_cycle TEXT NOT NULL DEFAULT 'monthly',
    amount_paise  INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'created',
    payment_id    TEXT,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    paid_at       TEXT
);

-- Gap-free invoice series per Indian financial year (FHR/2026-27/0001).
CREATE TABLE IF NOT EXISTS invoice_counters (
    fy       TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL DEFAULT 0
);

-- Public demo requests from the marketing website.
CREATE TABLE IF NOT EXISTS demo_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    company        TEXT NOT NULL,
    email          TEXT NOT NULL,
    phone          TEXT NOT NULL DEFAULT '',
    staff_count    INTEGER NOT NULL DEFAULT 10,
    preferred_time TEXT NOT NULL DEFAULT 'morning',
    source_json    TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'pending',
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Active login OTPs mirrored across tenants for the Platform Super-Admin OTPs view.
-- Encrypted at rest; expired/used rows are deleted automatically.
CREATE TABLE IF NOT EXISTS platform_live_otps (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_slug    TEXT NOT NULL,
    org_name       TEXT NOT NULL DEFAULT '',
    user_id        INTEGER NOT NULL,
    username       TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'employee',
    target_email   TEXT NOT NULL DEFAULT '',
    code_encrypted TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_platform_live_otps_exp ON platform_live_otps(expires_at);
CREATE INDEX IF NOT EXISTS idx_platform_live_otps_tenant ON platform_live_otps(tenant_slug, user_id);
"""

#: Columns added after the first release (``ALTER TABLE`` is idempotent via a check).
MASTER_COLUMN_MIGRATIONS: dict[str, list[tuple[str, str]]] = {
    "tenants": [
        ("gstin", "TEXT NOT NULL DEFAULT ''"),
        ("billing_legal_name", "TEXT NOT NULL DEFAULT ''"),
        ("billing_address", "TEXT NOT NULL DEFAULT ''"),
        ("billing_state_code", "TEXT NOT NULL DEFAULT ''"),
        ("billing_email", "TEXT NOT NULL DEFAULT ''"),
        ("deletion_requested_at", "TEXT"),
        ("deletion_requested_by", "TEXT"),
    ],
    "trial_leads": [
        ("verify_token_hash", "TEXT"),
        ("verified_at", "TEXT"),
        ("tenant_slug", "TEXT"),
        ("industry_preset", "TEXT NOT NULL DEFAULT 'services'"),
    ],
    "tenant_subscriptions": [
        ("taxable_amount_inr", "REAL NOT NULL DEFAULT 0"),
        ("cgst_inr", "REAL NOT NULL DEFAULT 0"),
        ("sgst_inr", "REAL NOT NULL DEFAULT 0"),
        ("igst_inr", "REAL NOT NULL DEFAULT 0"),
        ("place_of_supply", "TEXT NOT NULL DEFAULT ''"),
        ("customer_gstin", "TEXT NOT NULL DEFAULT ''"),
        ("razorpay_order_id", "TEXT"),
    ],
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MasterStorage:
    """Thread-safe SQLite wrapper for SaaS control-plane metadata."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._is_memory = str(db_path) == ":memory:"
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(db_path) if self._is_memory else str(self.db_path),
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=10000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(MASTER_SCHEMA)
            self._migrate_columns()
            self._conn.commit()

    def _migrate_columns(self) -> None:
        for table, columns in MASTER_COLUMN_MIGRATIONS.items():
            existing = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, ddl in columns:
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            if not getattr(self, "_tx_depth", 0):
                self._conn.commit()
            return cur.lastrowid or 0

    @contextmanager
    def transaction(self):
        """All-or-nothing block; holds the lock so other threads wait rather than interleave."""
        with self._lock:
            depth = getattr(self, "_tx_depth", 0)
            if depth == 0:
                self._conn.commit()
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = depth + 1
            try:
                yield self
            except BaseException:
                self._tx_depth = depth
                if depth == 0:
                    self._conn.rollback()
                raise
            else:
                self._tx_depth = depth
                if depth == 0:
                    self._conn.commit()

    def get_tenant_by_slug(self, slug: str) -> dict[str, Any] | None:
        return self.query_one(
            """
            SELECT t.*, p.slug AS plan_slug, p.name AS plan_name,
                   p.modules_json AS plan_modules_json,
                   p.max_employees, p.max_kiosks, p.max_storage_mb, p.whatsapp_tier,
                   (SELECT MAX(s.expires_at) FROM tenant_subscriptions s
                     WHERE s.tenant_id = t.id AND s.status = 'paid') AS sub_expires_at
            FROM tenants t
            JOIN plans p ON p.id = t.plan_id
            WHERE t.slug = ?
            """,
            (slug,),
        )

    def get_primary_tenant(self) -> dict[str, Any] | None:
        return self.query_one(
            """
            SELECT t.*, p.slug AS plan_slug, p.name AS plan_name,
                   p.modules_json AS plan_modules_json,
                   p.max_employees, p.max_kiosks, p.max_storage_mb, p.whatsapp_tier,
                   (SELECT MAX(s.expires_at) FROM tenant_subscriptions s
                     WHERE s.tenant_id = t.id AND s.status = 'paid') AS sub_expires_at
            FROM tenants t
            JOIN plans p ON p.id = t.plan_id
            WHERE t.is_primary = 1
            LIMIT 1
            """
        )

    def get_tenant_by_domain(self, host: str) -> dict[str, Any] | None:
        return self.query_one(
            """
            SELECT t.*, p.slug AS plan_slug, p.name AS plan_name,
                   p.modules_json AS plan_modules_json,
                   p.max_employees, p.max_kiosks, p.max_storage_mb, p.whatsapp_tier,
                   (SELECT MAX(s.expires_at) FROM tenant_subscriptions s
                     WHERE s.tenant_id = t.id AND s.status = 'paid') AS sub_expires_at
            FROM tenants t
            JOIN plans p ON p.id = t.plan_id
            WHERE lower(t.custom_domain) = lower(?)
            """,
            (host,),
        )

    def list_active_tenants(self) -> list[dict[str, Any]]:
        """Organisations whose outbox is still served.

        Past-due (read-only) and expired workspaces are included: their kiosk punches,
        password resets and renewal emails must still go out.
        """
        return self.query(
            """
            SELECT t.*, p.slug AS plan_slug, p.whatsapp_tier
            FROM tenants t
            JOIN plans p ON p.id = t.plan_id
            WHERE t.status IN ('active', 'trial', 'past_due', 'expired') AND t.archived_at IS NULL
            ORDER BY t.is_primary DESC, t.id ASC
            """
        )

    def log_audit(
        self,
        admin_email: str,
        action: str,
        target_tenant_slug: str | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
    ) -> int:
        return self.execute(
            """
            INSERT INTO platform_audit_log
                (admin_email, action, target_tenant_slug, details_json, ip_address, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                admin_email,
                action,
                target_tenant_slug,
                json.dumps(details or {}),
                ip_address,
                _now_iso(),
            ),
        )
