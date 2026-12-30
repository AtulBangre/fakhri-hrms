"""SQLite storage: schema, connection handling and small query helpers.

One file (``data/hrms.db``) holds everything — users, employees, attendance,
leave, salary history, payroll runs and payslips — which keeps deployment
portable: copy one file and the whole HR system moved.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .config import SETTING_DEFS, Settings

#: Email of the platform support person acting in the current request, if any (set per request in main.py).
SUPPORT_ACTOR: ContextVar[str | None] = ContextVar("support_actor", default=None)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=10000;
PRAGMA cache_size=-128000;
PRAGMA mmap_size=268435456;
PRAGMA temp_store=MEMORY;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    salt          TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('hr', 'admin', 'staff', 'kiosk', 'employee')),
    display_name  TEXT,
    device_label  TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT,
    employee_id   INTEGER REFERENCES employees(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS employees (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    name             TEXT NOT NULL,
    email            TEXT,
    phone            TEXT,
    department       TEXT,
    designation      TEXT,
    joined_on        TEXT,
    date_of_birth    TEXT,
    anniversary      TEXT,
    employment_type  TEXT NOT NULL DEFAULT 'full_time',
    status           TEXT NOT NULL DEFAULT 'active',
    monthly_gross    REAL NOT NULL DEFAULT 0,
    retention_enabled INTEGER NOT NULL DEFAULT 0,
    retention_percent REAL NOT NULL DEFAULT 20.0,
    retention_months INTEGER NOT NULL DEFAULT 3,
    face_id          TEXT,
    face_enrolled_at TEXT,
    notes            TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_employees_status ON employees(status);

CREATE TABLE IF NOT EXISTS attendance (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id    INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date      TEXT NOT NULL,
    status         TEXT NOT NULL,
    check_in       TEXT,
    check_out      TEXT,
    late_minutes   INTEGER NOT NULL DEFAULT 0,
    worked_minutes INTEGER,
    leave_type     TEXT,
    source         TEXT NOT NULL DEFAULT 'face',
    device_label   TEXT,
    note           TEXT,
    early_leave_approved INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE(employee_id, work_date)
);
CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance(work_date);
CREATE INDEX IF NOT EXISTS idx_attendance_emp  ON attendance(employee_id, work_date);

CREATE TABLE IF NOT EXISTS leave_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    leave_type  TEXT NOT NULL,
    from_date   TEXT NOT NULL,
    to_date     TEXT NOT NULL,
    days        REAL NOT NULL,
    reason      TEXT,
    status      TEXT NOT NULL DEFAULT 'approved',
    applied_by  INTEGER REFERENCES users(id),
    created_at  TEXT NOT NULL,
    decided_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_leave_employee ON leave_requests(employee_id, from_date);

CREATE TABLE IF NOT EXISTS leave_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    leave_id    INTEGER NOT NULL REFERENCES leave_requests(id) ON DELETE CASCADE,
    event_type  TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    actor_name  TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leave_events_leave ON leave_events(leave_id, id);

CREATE TABLE IF NOT EXISTS salary_revisions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id       INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    monthly_gross     REAL NOT NULL,
    basic             REAL NOT NULL DEFAULT 0,
    hra               REAL NOT NULL DEFAULT 0,
    other_allowances  REAL NOT NULL DEFAULT 0,
    pf                REAL NOT NULL DEFAULT 0,
    esi               REAL NOT NULL DEFAULT 0,
    professional_tax  REAL NOT NULL DEFAULT 0,
    effective_from    TEXT NOT NULL,
    note              TEXT,
    created_by        INTEGER,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_salary_employee ON salary_revisions(employee_id, effective_from);

CREATE TABLE IF NOT EXISTS payroll_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    period           TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'draft',
    basis_days       INTEGER NOT NULL,
    total_gross      REAL NOT NULL DEFAULT 0,
    total_deductions REAL NOT NULL DEFAULT 0,
    total_net        REAL NOT NULL DEFAULT 0,
    generated_at     TEXT NOT NULL,
    finalized_at     TEXT,
    paid_at          TEXT,
    note             TEXT
);

CREATE TABLE IF NOT EXISTS payslips (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER NOT NULL REFERENCES payroll_runs(id) ON DELETE CASCADE,
    employee_id      INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    period           TEXT NOT NULL,
    basis_days       INTEGER NOT NULL,
    present_days     REAL NOT NULL DEFAULT 0,
    paid_leave_days  REAL NOT NULL DEFAULT 0,
    lop_days         REAL NOT NULL DEFAULT 0,
    monthly_gross    REAL NOT NULL DEFAULT 0,
    per_day_rate     REAL NOT NULL DEFAULT 0,
    earned_gross     REAL NOT NULL DEFAULT 0,
    bonus            REAL NOT NULL DEFAULT 0,
    advance          REAL NOT NULL DEFAULT 0,
    other_deduction  REAL NOT NULL DEFAULT 0,
    pf               REAL NOT NULL DEFAULT 0,
    esi              REAL NOT NULL DEFAULT 0,
    professional_tax REAL NOT NULL DEFAULT 0,
    retention_amount REAL NOT NULL DEFAULT 0,
    retention_month_num INTEGER NOT NULL DEFAULT 0,
    total_deductions REAL NOT NULL DEFAULT 0,
    net_pay          REAL NOT NULL DEFAULT 0,
    status           TEXT NOT NULL DEFAULT 'draft',
    note             TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE(run_id, employee_id)
);

CREATE TABLE IF NOT EXISTS payslip_templates (
    id                         INTEGER PRIMARY KEY AUTOINCREMENT,
    name                       TEXT NOT NULL UNIQUE,
    is_default                 INTEGER NOT NULL DEFAULT 0,
    subtitle                   TEXT NOT NULL DEFAULT 'Salary slip',
    brand_color                TEXT NOT NULL DEFAULT '#991b1b',
    footer_note                TEXT NOT NULL DEFAULT '',
    logo_filename              TEXT,
    show_logo                  INTEGER NOT NULL DEFAULT 1,
    show_org_name              INTEGER NOT NULL DEFAULT 1,
    show_bank                  INTEGER NOT NULL DEFAULT 1,
    show_attendance            INTEGER NOT NULL DEFAULT 1,
    show_attendance_calendar   INTEGER NOT NULL DEFAULT 1,
    show_pf_esi_pt             INTEGER NOT NULL DEFAULT 1,
    show_tds                   INTEGER NOT NULL DEFAULT 1,
    show_deduction_notes       INTEGER NOT NULL DEFAULT 1,
    show_deduction_explanation INTEGER NOT NULL DEFAULT 1,
    show_generated_ts          INTEGER NOT NULL DEFAULT 1,
    show_downloaded_ts         INTEGER NOT NULL DEFAULT 1,
    show_verification_code     INTEGER NOT NULL DEFAULT 1,
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holidays (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,
    actor     TEXT,
    action    TEXT NOT NULL,
    entity    TEXT,
    entity_id TEXT,
    detail    TEXT,
    ip        TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    channel    TEXT NOT NULL,              -- email | whatsapp | sms
    recipient  TEXT NOT NULL,              -- address / number
    subject    TEXT,
    body       TEXT NOT NULL,
    category   TEXT NOT NULL DEFAULT 'system',
    status     TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed | skipped
    attempts   INTEGER NOT NULL DEFAULT 0,
    sent_at    TEXT,
    error      TEXT,
    meta       TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status, id);
CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(created_at);

CREATE TABLE IF NOT EXISTS announcements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    level      TEXT NOT NULL DEFAULT 'info',      -- info | success | warning | urgent
    audience   TEXT NOT NULL DEFAULT 'all',       -- all | employees | hr
    pinned     INTEGER NOT NULL DEFAULT 0,
    active     INTEGER NOT NULL DEFAULT 1,
    expires_on TEXT
);
CREATE INDEX IF NOT EXISTS idx_announcements_active ON announcements(active, pinned);

CREATE TABLE IF NOT EXISTS otp_codes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash      TEXT NOT NULL,
    code_encrypted TEXT NOT NULL DEFAULT '',
    target_email   TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    attempts       INTEGER NOT NULL DEFAULT 0,
    used_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_otp_user ON otp_codes(user_id, created_at);

CREATE TABLE IF NOT EXISTS external_score_links (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id    INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    source         TEXT NOT NULL,          -- 'fakhri_kpi' | 'flexsell'
    external_id    TEXT NOT NULL DEFAULT '',
    external_email TEXT NOT NULL DEFAULT '',
    external_name  TEXT NOT NULL DEFAULT '',
    match_method   TEXT NOT NULL DEFAULT 'email', -- 'email' | 'phone' | 'name' | 'manual'
    verified_at    TEXT NOT NULL,
    UNIQUE(employee_id, source)
);

CREATE TABLE IF NOT EXISTS external_scores (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id  INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    period       TEXT NOT NULL,            -- 'YYYY-MM'
    source       TEXT NOT NULL,            -- 'fakhri_kpi' | 'flexsell'
    score        REAL NOT NULL,            -- normalized 0..100
    metrics_json TEXT NOT NULL DEFAULT '{}',
    synced_at    TEXT NOT NULL,
    UNIQUE(employee_id, period, source)
);
CREATE INDEX IF NOT EXISTS idx_ext_scores_period ON external_scores(period, source);

CREATE TABLE IF NOT EXISTS profile_change_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
    requested_at TEXT NOT NULL,
    requested_by INTEGER REFERENCES users(id),
    decided_at  TEXT,
    decided_by  TEXT,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_profile_req_status ON profile_change_requests(status, id);

CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    category    TEXT NOT NULL DEFAULT 'other',   -- aadhaar | pan | offer_letter | contract | resume | other
    title       TEXT NOT NULL,
    filename    TEXT NOT NULL,                   -- original name, shown to the user
    stored_name TEXT NOT NULL,                   -- name on disk (random)
    mime        TEXT NOT NULL,
    size        INTEGER NOT NULL,
    sha256      TEXT NOT NULL,
    external_url TEXT,
    notes       TEXT,
    uploaded_by TEXT,
    uploaded_at TEXT NOT NULL,
    verified    INTEGER NOT NULL DEFAULT 0,
    verified_by TEXT,
    verified_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_documents_employee ON documents(employee_id, category);

CREATE TABLE IF NOT EXISTS assets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tag           TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    category      TEXT NOT NULL DEFAULT 'laptop', -- laptop | sim | id_card | phone | peripheral | other
    serial        TEXT,
    purchase_date TEXT,
    cost          REAL NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'in_stock', -- in_stock | assigned | repair | retired
    notes         TEXT,
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status);

CREATE TABLE IF NOT EXISTS asset_assignments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id    INTEGER NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    assigned_on TEXT NOT NULL,
    returned_on TEXT,
    condition_note TEXT,
    assigned_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_asset_assign_active ON asset_assignments(asset_id, returned_on);

CREATE TABLE IF NOT EXISTS expense_claims (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id   INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    category      TEXT NOT NULL DEFAULT 'travel',  -- travel | food | accommodation | internet | other
    amount        REAL NOT NULL,
    expense_date  TEXT NOT NULL,
    description   TEXT,
    receipt_name  TEXT,
    receipt_mime  TEXT,
    receipt_size  INTEGER,
    status        TEXT NOT NULL DEFAULT 'pending', -- pending | approved | rejected | paid
    submitted_at  TEXT NOT NULL,
    decided_at    TEXT,
    decided_by    TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_expenses_status ON expense_claims(status, id);
CREATE INDEX IF NOT EXISTS idx_expenses_employee ON expense_claims(employee_id, expense_date);

CREATE TABLE IF NOT EXISTS work_locations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    address    TEXT,
    lat        REAL NOT NULL,
    lng        REAL NOT NULL,
    radius_m   INTEGER NOT NULL DEFAULT 200,
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS field_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date   TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'check_in',   -- check_in | check_out
    lat         REAL NOT NULL,
    lng         REAL NOT NULL,
    accuracy_m  REAL,
    distance_m  REAL,
    location_id INTEGER REFERENCES work_locations(id),
    location_name TEXT,
    inside      INTEGER NOT NULL DEFAULT 0,
    selfie_name TEXT,
    note        TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_field_checks ON field_checks(employee_id, work_date);

CREATE TABLE IF NOT EXISTS tax_profiles (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id      INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    fiscal_year      TEXT NOT NULL,             -- '2025-26'
    regime           TEXT NOT NULL DEFAULT 'new',  -- new | old
    metro            INTEGER NOT NULL DEFAULT 0,
    annual_rent      REAL NOT NULL DEFAULT 0,
    basic_annual     REAL NOT NULL DEFAULT 0,
    hra_annual       REAL NOT NULL DEFAULT 0,
    -- confirmed by HR / the CA; Form 16 reports these, not our projection
    confirmed_tds    REAL,
    confirmed_taxable REAL,
    monthly_tds      REAL NOT NULL DEFAULT 0,
    note             TEXT,
    confirmed_by     TEXT,
    confirmed_at     TEXT,
    updated_at       TEXT NOT NULL,
    UNIQUE (employee_id, fiscal_year)
);

CREATE TABLE IF NOT EXISTS tax_declarations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    fiscal_year TEXT NOT NULL,
    section     TEXT NOT NULL,                  -- 80C | 80CCD1B | 80D | 80TTA | 80E | 24B
    description TEXT,
    amount      REAL NOT NULL DEFAULT 0,
    declared_by TEXT,
    declared_at TEXT NOT NULL,
    proof_name  TEXT,
    proof_mime  TEXT,
    proof_size  INTEGER,
    status      TEXT NOT NULL DEFAULT 'declared',  -- declared | verified | rejected
    verified_by TEXT,
    verified_at TEXT,
    note        TEXT
);
CREATE INDEX IF NOT EXISTS idx_tax_decl ON tax_declarations(employee_id, fiscal_year);

CREATE TABLE IF NOT EXISTS attendance_regularizations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id      INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    work_date        TEXT NOT NULL,
    requested_status TEXT NOT NULL DEFAULT 'present',   -- present | half_day
    check_in         TEXT,
    check_out        TEXT,
    reason           TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected | withdrawn
    previous_status  TEXT,
    requested_by     TEXT,
    requested_at     TEXT NOT NULL,
    decided_by       TEXT,
    decided_at       TEXT,
    decision_note    TEXT
);
CREATE INDEX IF NOT EXISTS idx_regularization_status ON attendance_regularizations(status, id);
CREATE INDEX IF NOT EXISTS idx_regularization_emp ON attendance_regularizations(employee_id, work_date);

CREATE TABLE IF NOT EXISTS employee_exits (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id        INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    exit_type          TEXT NOT NULL DEFAULT 'resignation', -- resignation | termination | retirement | absconding | other
    initiated_by       TEXT NOT NULL DEFAULT 'employee',    -- employee | hr
    reason             TEXT,
    resignation_date   TEXT NOT NULL,
    notice_days        INTEGER NOT NULL DEFAULT 30,
    notice_waived      INTEGER NOT NULL DEFAULT 0,
    last_working_day   TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'requested',   -- requested | approved | settled | withdrawn | rejected
    extra_earnings     REAL NOT NULL DEFAULT 0,
    extra_deductions   REAL NOT NULL DEFAULT 0,
    recover_assets     INTEGER NOT NULL DEFAULT 1,
    fnf_note           TEXT,
    fnf_snapshot       TEXT,
    fnf_net            REAL,
    decided_by         TEXT,
    decided_at         TEXT,
    settled_by         TEXT,
    settled_at         TEXT,
    created_by         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exits_status ON employee_exits(status, id);
CREATE INDEX IF NOT EXISTS idx_exits_employee ON employee_exits(employee_id);

CREATE TABLE IF NOT EXISTS exit_checklist (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id   INTEGER NOT NULL REFERENCES employee_exits(id) ON DELETE CASCADE,
    item      TEXT NOT NULL,
    done      INTEGER NOT NULL DEFAULT 0,
    done_by   TEXT,
    done_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_exit_checklist ON exit_checklist(exit_id);

CREATE TABLE IF NOT EXISTS appraisal_cycles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end   TEXT NOT NULL,
    self_due     TEXT,
    status       TEXT NOT NULL DEFAULT 'draft',   -- draft | open | closed
    goals_template TEXT,
    created_by   TEXT,
    created_at   TEXT NOT NULL,
    launched_at  TEXT,
    closed_at    TEXT
);

CREATE TABLE IF NOT EXISTS appraisals (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id          INTEGER NOT NULL REFERENCES appraisal_cycles(id) ON DELETE CASCADE,
    employee_id       INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    status            TEXT NOT NULL DEFAULT 'self_review',  -- self_review | manager_review | completed
    self_comment      TEXT,
    self_submitted_at TEXT,
    self_score        REAL,
    manager_score     REAL,
    manager_comment   TEXT,
    final_rating      REAL,
    increment_pct     REAL,
    reviewed_by       TEXT,
    reviewed_at       TEXT,
    created_at        TEXT NOT NULL,
    UNIQUE (cycle_id, employee_id)
);
CREATE INDEX IF NOT EXISTS idx_appraisals_employee ON appraisals(employee_id);

CREATE TABLE IF NOT EXISTS appraisal_goals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    appraisal_id  INTEGER NOT NULL REFERENCES appraisals(id) ON DELETE CASCADE,
    title         TEXT NOT NULL,
    weight        REAL NOT NULL DEFAULT 1,
    target        TEXT,
    self_score    REAL,
    self_note     TEXT,
    manager_score REAL,
    manager_note  TEXT,
    position      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_appraisal_goals ON appraisal_goals(appraisal_id);

CREATE TABLE IF NOT EXISTS password_tokens (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_password_tokens_user ON password_tokens(user_id);

CREATE TABLE IF NOT EXISTS login_attempts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    ip       TEXT,
    at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_user ON login_attempts(username, at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip, at);

CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shifts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    name                 TEXT NOT NULL UNIQUE,
    start_time           TEXT NOT NULL,
    end_time             TEXT NOT NULL,
    grace_minutes        INTEGER NOT NULL DEFAULT 15,
    half_day_minutes     INTEGER NOT NULL DEFAULT 240,
    overtime_min_minutes INTEGER NOT NULL DEFAULT 60,
    is_default           INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shifts_default ON shifts(is_default);

CREATE TABLE IF NOT EXISTS letter_templates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL,
    subject     TEXT,
    body_text   TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generated_letters (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id   INTEGER REFERENCES employees(id),
    candidate_name TEXT,
    candidate_email TEXT,
    candidate_phone TEXT,
    candidate_data_json TEXT,
    template_slug TEXT NOT NULL,
    title         TEXT NOT NULL,
    subject       TEXT,
    body_text     TEXT,
    pdf_filename  TEXT NOT NULL,
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    ref_no        TEXT,
    letter_date   TEXT
);
CREATE INDEX IF NOT EXISTS idx_gen_letters_emp ON generated_letters(employee_id);

CREATE TABLE IF NOT EXISTS employee_loans (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id       INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    loan_type         TEXT NOT NULL DEFAULT 'salary_advance',
    principal_amount  REAL NOT NULL,
    monthly_emi       REAL NOT NULL,
    total_repaid      REAL NOT NULL DEFAULT 0,
    remaining_balance REAL NOT NULL,
    status            TEXT NOT NULL DEFAULT 'active',
    disbursed_on      TEXT NOT NULL,
    reason            TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loan_emp ON employee_loans(employee_id, status);

CREATE TABLE IF NOT EXISTS salary_arrears_paid (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id    INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    for_period     TEXT NOT NULL,
    amount         REAL NOT NULL,
    paid_run_id    INTEGER NOT NULL,
    paid_slip_id   INTEGER NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_arrears_paid ON salary_arrears_paid(employee_id, for_period);

CREATE TABLE IF NOT EXISTS loan_repayments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id        INTEGER NOT NULL REFERENCES employee_loans(id) ON DELETE CASCADE,
    payroll_run_id INTEGER REFERENCES payroll_runs(id),
    payslip_id     INTEGER REFERENCES payslips(id),
    amount         REAL NOT NULL,
    period         TEXT NOT NULL,
    repaid_at      TEXT NOT NULL,
    note           TEXT
);
CREATE INDEX IF NOT EXISTS idx_loan_repayments ON loan_repayments(loan_id);

CREATE TABLE IF NOT EXISTS monthly_deductions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
    period      TEXT NOT NULL,
    work_date   TEXT,
    category    TEXT NOT NULL DEFAULT 'other',
    amount      REAL NOT NULL DEFAULT 0,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active',
    created_by  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deductions_period ON monthly_deductions(period, status);
CREATE INDEX IF NOT EXISTS idx_deductions_emp ON monthly_deductions(employee_id, period);

CREATE TABLE IF NOT EXISTS mobile_devices (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform      TEXT NOT NULL CHECK (platform IN ('android', 'ios')),
    token         TEXT NOT NULL UNIQUE,
    device_name   TEXT,
    voice_enabled INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mobile_devices_user ON mobile_devices(user_id);

CREATE TABLE IF NOT EXISTS kiosk_devices (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    device_name       TEXT NOT NULL,
    location          TEXT NOT NULL DEFAULT '',
    device_token_hash TEXT NOT NULL UNIQUE,
    is_active         INTEGER NOT NULL DEFAULT 1,
    last_seen_at      TEXT,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS anonymous_feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_code        TEXT NOT NULL UNIQUE,
    category        TEXT NOT NULL,
    message         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'new'
                        CHECK (status IN ('new', 'in_review', 'resolved')),
    hr_notes        TEXT NOT NULL DEFAULT '',
    sender_hash     TEXT NOT NULL,
    sender_ref_enc  TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_anon_feedback_status_created ON anonymous_feedback(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_anon_feedback_sender_created ON anonymous_feedback(sender_hash, created_at DESC);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_FINGERPRINT: int | None = None


def _schema_fingerprint() -> int:
    """A number that changes whenever the schema, migrations or default settings change.

    Stored in ``PRAGMA user_version`` after a successful migration; a database that
    already carries it is known to be current.
    """
    global _FINGERPRINT
    if _FINGERPRINT is None:
        import hashlib

        h = hashlib.sha256(Path(__file__).read_bytes())
        h.update(repr([(d[0], d[1]) for d in SETTING_DEFS]).encode("utf-8"))
        _FINGERPRINT = int(h.hexdigest()[:7], 16) or 1
    return _FINGERPRINT


class Storage:
    """Thread-safe SQLite wrapper (FastAPI runs sync routes in a thread pool)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._settings = settings
        self.db_path = Path(settings.db_path)
        self._is_memory = str(settings.db_path) == ":memory:"
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_local = threading.local()
        self._read_local = threading.local()
        self._read_conns: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]] = []
        #: Read-mostly lookups that calendar code hits once per *day*. Cleared by
        #: any write that touches the table (see ``_invalidate``).
        self._settings_cache: dict[str, str] | None = None
        self._holidays_cache: dict[str, str] | None = None
        self._data_version: int | None = None
        self._conn = sqlite3.connect(str(settings.db_path) if self._is_memory else str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._mmap_size = 33554432 if getattr(settings, "saas_mode", False) else 268435456
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=10000;")
            self._conn.execute("PRAGMA cache_size=-128000;")
            self._conn.execute(f"PRAGMA mmap_size={self._mmap_size};")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            fingerprint = _schema_fingerprint()
            current = int(self._conn.execute("PRAGMA user_version").fetchone()[0] or 0)
            up_to_date = False
            if not self._is_memory and current == fingerprint:
                # Also require that nobody changed the schema since (restored file, manual edit).
                cookie = int(self._conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
                try:
                    row = self._conn.execute(
                        "SELECT value FROM app_settings WHERE key = '_schema_cookie'"
                    ).fetchone()
                except sqlite3.Error:
                    row = None
                up_to_date = row is not None and str(row[0]) == str(cookie)
            if not up_to_date:
                self._conn.executescript(SCHEMA)
                self._conn.commit()
        if up_to_date:
            # Opened by this exact code before: schema checks, migrations and seeding are
            # skipped, so opening a large tenant database takes milliseconds (S12).
            return
        self._migrate()
        self._seed_settings()
        if not self._is_memory:
            with self._lock:
                self._conn.execute(f"PRAGMA user_version = {fingerprint}")
                cookie = int(self._conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
                self._conn.execute(
                    "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('_schema_cookie', ?)", (str(cookie),)
                )
                self._conn.commit()

    def _migrate(self) -> None:
        """Bring an older database up to date, in place.

        The ``users`` table was first created with
        ``CHECK (role IN ('hr','kiosk'))``, and SQLite cannot alter a CHECK
        constraint — so adding the ``employee`` role needs a table rebuild. Every
        existing row is copied across; the whole method is idempotent.
        """
        with self._lock:
            self._repair_dangling_user_refs()
            self._rebuild_users_if_needed()
            self._add_missing_columns()
            self._backfill_leave_ids()
            self._sync_payslip_statuses()
            self._merge_department_variants()
            # Must exist on both paths (fresh database and migrated one).
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_employee ON users(employee_id)"
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_payslips_number ON payslips(payslip_number) WHERE payslip_number IS NOT NULL"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_payslips_emp_period ON payslips(employee_id, period)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_leave_status_from ON leave_requests(status, from_date)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status, created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_payslips_run_status ON payslips(run_id, status)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_leave_emp_status_from ON leave_requests(employee_id, status, from_date)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_loan_repayments_loan ON loan_repayments(loan_id, repaid_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_expenses_status ON expense_claims(status, id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_employees_status_name ON employees(status, name)"
            )
            self._ensure_payslip_templates_and_numbers()
            self._sync_default_shift_with_settings()
            self._make_generated_letters_nullable()
            self._conn.commit()

    def _make_generated_letters_nullable(self) -> None:
        """Allow generated_letters to store letters for prospective candidates without an employee_id."""
        try:
            cols = self._conn.execute("PRAGMA table_info(generated_letters)").fetchall()
            if not cols:
                return
            col_names = {c["name"] for c in cols}
            emp_col = next((c for c in cols if c["name"] == "employee_id"), None)
            needs_rebuild = emp_col and emp_col["notnull"] == 1
            if needs_rebuild:
                self._conn.execute("PRAGMA legacy_alter_table = ON")
                self._conn.execute("PRAGMA foreign_keys = OFF")
                self._conn.execute("""
                    CREATE TABLE generated_letters__new (
                        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                        employee_id         INTEGER REFERENCES employees(id),
                        candidate_name      TEXT,
                        candidate_email     TEXT,
                        candidate_phone     TEXT,
                        candidate_data_json TEXT,
                        template_slug       TEXT NOT NULL,
                        title               TEXT NOT NULL,
                        pdf_filename        TEXT NOT NULL,
                        created_by          TEXT NOT NULL,
                        created_at          TEXT NOT NULL
                    )
                """)
                self._conn.execute("""
                    INSERT INTO generated_letters__new (id, employee_id, template_slug, title, pdf_filename, created_by, created_at)
                    SELECT id, employee_id, template_slug, title, pdf_filename, created_by, created_at FROM generated_letters
                """)
                self._conn.execute("DROP TABLE generated_letters")
                self._conn.execute("ALTER TABLE generated_letters__new RENAME TO generated_letters")
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_gen_letters_emp ON generated_letters(employee_id)")
                self._conn.execute("PRAGMA foreign_keys = ON")
                self._conn.execute("PRAGMA legacy_alter_table = OFF")
                self._conn.commit()
                col_names = {c["name"] for c in self._conn.execute("PRAGMA table_info(generated_letters)").fetchall()}
            # Always (also right after the rebuild above, which only keeps the legacy columns).
            for name, decl in [
                ("candidate_name", "TEXT"),
                ("candidate_email", "TEXT"),
                ("candidate_phone", "TEXT"),
                ("candidate_data_json", "TEXT"),
                ("subject", "TEXT"),
                ("body_text", "TEXT"),
                ("ref_no", "TEXT"),
                ("letter_date", "TEXT"),
            ]:
                if name not in col_names:
                    self._conn.execute(f"ALTER TABLE generated_letters ADD COLUMN {name} {decl}")
            self._conn.commit()
        except Exception:
            pass

    def _sync_default_shift_with_settings(self) -> None:
        """Keep the default shift timings in sync with organisation shift settings."""
        try:
            row = self._conn.execute("SELECT id, start_time, end_time FROM shifts WHERE is_default = 1").fetchone()
            if row:
                s_start = self.get_setting("shift_start", "")
                s_end = self.get_setting("shift_end", "")
                s_grace = self.get_int("late_grace_minutes", 15)
                s_half = self.get_int("half_day_min_minutes", 240)
                if s_start and s_end and (row["start_time"] != s_start or row["end_time"] != s_end):
                    self._conn.execute(
                        "UPDATE shifts SET start_time = ?, end_time = ?, grace_minutes = ?, half_day_minutes = ? WHERE id = ?",
                        (s_start, s_end, s_grace, s_half, row["id"]),
                    )
        except Exception:
            pass

    def _rebuild_users_if_needed(self) -> None:
        """Recreate ``users`` with the ``employee`` role, without breaking FKs.

        Two details matter here and both bit once already:

        * ``ALTER TABLE users RENAME TO users_old`` rewrites the foreign keys of
          *other* tables (``leave_requests.applied_by``) to point at ``users_old``,
          which then dangles as soon as the old table is dropped. So we build a new
          table, copy into it, drop the old one and rename the new one into place —
          and we keep ``legacy_alter_table`` on so the final rename does not touch
          anything else.
        * ``CREATE INDEX ... ON users(employee_id)`` cannot live in the base schema:
          on an un-migrated database that column does not exist yet.
        """
        row = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if row is None:
            return

        create_sql = (row["sql"] or "").replace('"', "'")
        columns = {c["name"] for c in self._conn.execute("PRAGMA table_info(users)").fetchall()}
        if "'admin'" in create_sql and "'employee'" in create_sql and "employee_id" in columns:
            return  # nothing to do

        self._conn.execute("PRAGMA foreign_keys=OFF")
        self._conn.execute("PRAGMA legacy_alter_table=ON")
        self._conn.executescript(
            """
            CREATE TABLE users__new (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                salt          TEXT NOT NULL,
                role          TEXT NOT NULL CHECK (role IN ('hr', 'admin', 'staff', 'kiosk', 'employee')),
                display_name  TEXT,
                device_label  TEXT,
                active        INTEGER NOT NULL DEFAULT 1,
                created_at    TEXT NOT NULL,
                last_login_at TEXT,
                employee_id   INTEGER REFERENCES employees(id) ON DELETE CASCADE
            );
            """
        )
        employee_expr = "employee_id" if "employee_id" in columns else "NULL"
        self._conn.execute(
            f"""
            INSERT INTO users__new (id, username, password_hash, salt, role, display_name,
                                    device_label, active, created_at, last_login_at, employee_id)
            SELECT id, username, password_hash, salt, role, display_name,
                   device_label, active, created_at, last_login_at, {employee_expr}
            FROM users
            """
        )
        self._conn.execute("DROP TABLE users")
        self._conn.execute("ALTER TABLE users__new RENAME TO users")
        self._conn.execute("PRAGMA legacy_alter_table=OFF")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.commit()

    def _repair_dangling_user_refs(self) -> None:
        """Undo damage from the first (buggy) migration.

        Databases migrated by the initial version of this code have other tables
        pointing at a ``users_old`` table that no longer exists, which makes every
        insert into them fail with ``no such table: main.users_old``. Rebuild each
        affected table in the safe order. Idempotent: a healthy database has no
        table whose definition mentions ``users_old``.
        """
        broken = self._conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND sql LIKE '%users_old%'"
        ).fetchall()
        if not broken:
            return

        self._conn.execute("PRAGMA foreign_keys=OFF")
        self._conn.execute("PRAGMA legacy_alter_table=ON")
        for row in broken:
            name, sql = row["name"], row["sql"]
            fixed_sql = re.sub(
                rf'CREATE\s+TABLE\s+"?{re.escape(name)}"?',
                f'CREATE TABLE "{name}__new"',
                sql.replace("users_old", "users"),
                count=1,
                flags=re.IGNORECASE,
            )
            index_sql = [
                r["sql"]
                for r in self._conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (name,),
                ).fetchall()
            ]
            columns = [c["name"] for c in self._conn.execute(f'PRAGMA table_info("{name}")').fetchall()]
            column_list = ", ".join(f'"{c}"' for c in columns)

            self._conn.execute(fixed_sql)
            self._conn.execute(
                f'INSERT INTO "{name}__new" ({column_list}) SELECT {column_list} FROM "{name}"'
            )
            self._conn.execute(f'DROP TABLE "{name}"')
            self._conn.execute(f'ALTER TABLE "{name}__new" RENAME TO "{name}"')
            for statement in index_sql:
                self._conn.execute(statement)

        self._conn.execute("PRAGMA legacy_alter_table=OFF")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.commit()

    #: Columns added after the first release: table -> [(column, declaration)]
    ADDITIVE_COLUMNS = {
        "users": [
            ("email", "TEXT"),
            ("phone", "TEXT"),
            ("session_version", "INTEGER NOT NULL DEFAULT 0"),
            ("permissions_json", "TEXT NOT NULL DEFAULT '[\"*\"]'"),
            ("dept_scope_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("login_otp_mode", "TEXT NOT NULL DEFAULT 'off'"),
            ("login_otp_approver_id", "INTEGER"),
            ("must_change_password", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "otp_codes": [
            ("code_encrypted", "TEXT NOT NULL DEFAULT ''"),
            ("target_email", "TEXT NOT NULL DEFAULT ''"),
        ],
        "documents": [
            ("external_url", "TEXT"),
        ],
        "payslips": [
            ("tds", "REAL NOT NULL DEFAULT 0"),
            ("overtime_pay", "REAL NOT NULL DEFAULT 0"),
            ("tds_override", "REAL"),
            ("reimbursement", "REAL NOT NULL DEFAULT 0"),
            ("late_fine", "REAL NOT NULL DEFAULT 0"),
            ("rounding", "REAL NOT NULL DEFAULT 0"),
            ("bonus_note", "TEXT"),
            ("advance_note", "TEXT"),
            ("other_deduction_note", "TEXT"),
            ("tds_note", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'draft'"),
            ("finalized_at", "TEXT"),
            ("finalized_by", "TEXT"),
            ("hold_reason", "TEXT"),
            ("loan_id", "INTEGER"),
            ("loan_emi", "REAL NOT NULL DEFAULT 0"),
            ("retention_amount", "REAL NOT NULL DEFAULT 0"),
            ("retention_month_num", "INTEGER NOT NULL DEFAULT 0"),
            # HR's own figure for these lines; NULL means "follow the ledger / loan EMI"
            ("other_override", "REAL"),
            ("advance_override", "REAL"),
            # back-dated raise differences paid on this slip (never mixed into bonus)
            ("arrears", "REAL NOT NULL DEFAULT 0"),
            ("arrears_note", "TEXT"),
            ("arrears_detail", "TEXT"),
            # days in the month the person was employed (ESIC "days for which wages were paid")
            ("employed_days", "INTEGER"),
            # payslip template & configurable unique verification number
            ("template_id", "INTEGER"),
            ("payslip_number", "TEXT"),
        ],
        "leave_requests": [
            ("manager_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("manager_action_at", "TEXT"),
            ("manager_action_by", "INTEGER"),
            ("manager_note", "TEXT"),
            ("attachments", "TEXT"),
            ("decision_note", "TEXT"),
        ],
        "attendance_regularizations": [
            ("manager_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("manager_action_at", "TEXT"),
            ("manager_action_by", "INTEGER"),
            ("manager_note", "TEXT"),
        ],
        "notifications": [
            ("next_attempt_at", "TEXT"),
            ("claimed_at", "TEXT"),
        ],
        "salary_revisions": [
            ("statutory_mode", "TEXT NOT NULL DEFAULT 'fixed'"),
        ],
        "expense_claims": [
            ("payroll_run_id", "INTEGER"),
            ("manager_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("manager_action_at", "TEXT"),
            ("manager_action_by", "INTEGER"),
            ("manager_note", "TEXT"),
        ],
        "attendance": [
            ("leave_id", "INTEGER"),
            ("late_fine", "REAL NOT NULL DEFAULT 0"),
            ("punch_in_photo", "TEXT"),
            ("punch_out_photo", "TEXT"),
            ("early_leave_approved", "INTEGER NOT NULL DEFAULT 0"),
        ],
        "monthly_deductions": [
            ("work_date", "TEXT"),
        ],
        "employees": [
            ("address", "TEXT"),
            ("bank_name", "TEXT"),
            ("account_number", "TEXT"),
            ("ifsc", "TEXT"),
            ("account_holder", "TEXT"),
            ("pan", "TEXT"),
            ("aadhaar_last4", "TEXT"),
            ("emergency_contact", "TEXT"),
            ("face_key", "TEXT"),
            ("self_punch_mode", "TEXT NOT NULL DEFAULT 'inherit'"),
            ("photo_filename", "TEXT"),
            ("shift_id", "INTEGER REFERENCES shifts(id)"),
            ("wage_type", "TEXT NOT NULL DEFAULT 'monthly'"),
            ("comp_off_balance", "REAL NOT NULL DEFAULT 0"),
            ("manager_id", "INTEGER REFERENCES employees(id)"),
            ("custom_pl_accrual", "REAL"),
            ("custom_sl_quota", "REAL"),
            ("custom_cl_quota", "REAL"),
            ("date_of_birth", "TEXT"),
            ("anniversary", "TEXT"),
            ("remote_work_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("custom_grace_minutes", "INTEGER"),
            ("custom_shift_start", "TEXT"),
            ("custom_shift_end", "TEXT"),
            ("uan", "TEXT"),
            ("esic_ip", "TEXT"),
            ("retention_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("retention_percent", "REAL NOT NULL DEFAULT 20.0"),
            ("retention_months", "INTEGER NOT NULL DEFAULT 3"),
        ],
    }

    def _merge_department_variants(self) -> None:
        """'Sales', 'sales ' and 'SALES' are one department: keep the most used spelling."""
        rows = self._conn.execute(
            "SELECT department, COUNT(*) AS n FROM employees WHERE department IS NOT NULL GROUP BY department"
        ).fetchall()
        groups: dict[str, list[tuple[str, int]]] = {}
        for row in rows:
            key = " ".join((row["department"] or "").split()).lower()
            groups.setdefault(key, []).append((row["department"], row["n"]))
        changed = False
        for key, spellings in groups.items():
            if not key:
                continue
            best = " ".join(max(spellings, key=lambda item: item[1])[0].split())
            for spelling, _n in spellings:
                if spelling != best:
                    self._conn.execute("UPDATE employees SET department = ? WHERE department = ?", (best, spelling))
                    changed = True
        if changed:
            self._conn.commit()

    def _backfill_leave_ids(self) -> None:
        """Link old leave-stamped attendance rows to their leave (they only had a note)."""
        rows = self._conn.execute(
            "SELECT id, note FROM attendance WHERE source = 'leave' AND leave_id IS NULL AND note LIKE 'leave #%'"
        ).fetchall()
        for row in rows:
            match = re.match(r"leave #(\d+)\b", row["note"] or "")
            if match:
                self._conn.execute("UPDATE attendance SET leave_id = ? WHERE id = ?", (int(match.group(1)), row["id"]))
        if rows:
            self._conn.commit()

    def _sync_payslip_statuses(self) -> None:
        """Ensure older finalized or paid runs have their payslips reflect the parent run status."""
        try:
            self._conn.execute(
                "UPDATE payslips SET status = (SELECT r.status FROM payroll_runs r WHERE r.id = payslips.run_id) "
                "WHERE status = 'draft' AND run_id IN (SELECT id FROM payroll_runs WHERE status IN ('finalized', 'paid'))"
            )
            self._conn.commit()
        except sqlite3.OperationalError:
            pass

    def _ensure_payslip_templates_and_numbers(self) -> None:
        """Seed the default payslip template from legacy settings and backfill payslip_number."""
        now = utcnow_iso()
        try:
            cnt = self._conn.execute("SELECT COUNT(*) FROM payslip_templates").fetchone()[0]
            if cnt == 0:
                def _gs(key: str, default: str) -> str:
                    r = self._conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
                    return str(r["value"]) if r and r["value"] is not None else default

                subtitle = _gs("payslip_subtitle", "") or "Salary slip"
                brand = _gs("payslip_brand_color", "") or "#991b1b"
                footer = _gs("payslip_footer_note", "")
                show_bank = 0 if _gs("payslip_show_bank", "1") == "0" else 1
                show_att = 0 if _gs("payslip_show_attendance", "1") == "0" else 1
                self._conn.execute(
                    """
                    INSERT INTO payslip_templates (
                        name, is_default, subtitle, brand_color, footer_note,
                        show_logo, show_org_name, show_bank, show_attendance, show_attendance_calendar,
                        show_pf_esi_pt, show_tds, show_deduction_notes, show_deduction_explanation,
                        show_generated_ts, show_downloaded_ts, show_verification_code, created_at, updated_at
                    ) VALUES (?, 1, ?, ?, ?, 1, 1, ?, ?, 1, 1, 1, 1, 1, 1, 1, 1, ?, ?)
                    """,
                    ("Standard Corporate", subtitle, brand, footer, show_bank, show_att, now, now),
                )
            # Backfill payslip_number on existing payslips (keep ID string so existing numbers stay valid)
            missing = self._conn.execute("SELECT id FROM payslips WHERE payslip_number IS NULL").fetchall()
            for row in missing:
                self._conn.execute(
                    "UPDATE payslips SET payslip_number = ? WHERE id = ?",
                    (str(row["id"]), row["id"]),
                )
            # Seed next sequence counter if missing
            seq_row = self._conn.execute("SELECT value FROM app_settings WHERE key = 'payslip_number_next_seq'").fetchone()
            if seq_row is None:
                max_id = self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM payslips").fetchone()[0]
                self._conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('payslip_number_next_seq', ?)",
                    (str(int(max_id) + 1),),
                )
            fmt_row = self._conn.execute("SELECT value FROM app_settings WHERE key = 'payslip_number_format'").fetchone()
            if fmt_row is None:
                self._conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES ('payslip_number_format', ?)",
                    ("{SEQ}",),
                )
            self._conn.commit()
        except sqlite3.OperationalError:
            pass

    def _add_missing_columns(self) -> None:
        """``ALTER TABLE ... ADD COLUMN`` for anything added since the table was made.

        Adding a column is safe and cheap in SQLite; it never rewrites FKs, so this
        is the right tool for purely additive changes (bank details, user email).
        """
        for table, columns in self.ADDITIVE_COLUMNS.items():
            existing = {c["name"] for c in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not existing:
                continue
            for name, declaration in columns:
                if name not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            self._conn.commit()

    # ------------------------------------------------------------- plumbing
    def _get_read_conn(self) -> sqlite3.Connection:
        conn = getattr(self._read_local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA cache_size=-32000;")
            conn.execute(f"PRAGMA mmap_size={self._mmap_size};")
            conn.execute("PRAGMA temp_store=MEMORY;")
            self._read_local.conn = conn
            cur_ref = weakref.ref(threading.current_thread())
            with self._lock:
                # Reap read connections from worker threads that have exited (e.g. AnyIO idle threads)
                alive: list[tuple[weakref.ref[threading.Thread], sqlite3.Connection]] = []
                for ref, old_conn in self._read_conns:
                    if ref() is None:
                        try:
                            old_conn.close()
                        except Exception:
                            pass
                    else:
                        alive.append((ref, old_conn))
                alive.append((cur_ref, conn))
                self._read_conns = alive
        return conn

    def close(self) -> None:
        with self._lock:
            for _ref, conn in self._read_conns:
                try:
                    conn.close()
                except Exception:
                    pass
            self._read_conns.clear()
            self._conn.close()

    @contextmanager
    def transaction(self):
        """Context manager for atomic multi-statement transactions.

        Usage:
            with storage.transaction():
                storage.execute_tx("...")
        """
        with self._lock:
            depth = getattr(self._tx_local, "depth", 0)
            self._tx_local.depth = depth + 1
            try:
                yield self
                if depth == 0:
                    self._conn.commit()
            except Exception:
                if depth == 0:
                    self._conn.rollback()
                raise
            finally:
                self._tx_local.depth = depth

    def _invalidate(self, sql: str) -> None:
        lowered = sql.lower()
        if "app_settings" in lowered:
            self._settings_cache = None
        if "holidays" in lowered:
            self._holidays_cache = None

    def execute_tx(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        """Execute a statement without committing (used within a transaction block)."""
        with self._lock:
            self._invalidate(sql)
            return self._conn.execute(sql, tuple(params))

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            self._invalidate(sql)
            cursor = self._conn.execute(sql, tuple(params))
            # Inside ``with storage.transaction():`` the block commits (or rolls back) as one unit.
            if getattr(self._tx_local, "depth", 0) == 0:
                self._conn.commit()
            return cursor

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> None:
        with self._lock:
            self._invalidate(sql)
            self._conn.executemany(sql, rows)
            if getattr(self._tx_local, "depth", 0) == 0:
                self._conn.commit()

    def _drop_stale_caches(self) -> None:
        """Another process (the CLI, a second worker) may have written the file."""
        version = self._conn.execute("PRAGMA data_version").fetchone()[0]
        if version != self._data_version:
            self._data_version = version
            self._settings_cache = None
            self._holidays_cache = None

    def holidays(self) -> dict[str, str]:
        """``{'2026-01-26': 'Republic Day', ...}`` — cached until a holiday changes."""
        with self._lock:
            self._drop_stale_caches()
            if self._holidays_cache is None:
                self._holidays_cache = {
                    row["day"]: row["name"] for row in self._conn.execute("SELECT day, name FROM holidays")
                }
            return self._holidays_cache

    @staticmethod
    def _is_read_only_sql(sql: str) -> bool:
        stripped = sql.lstrip()
        first = stripped.split(None, 1)[0].upper() if stripped else ""
        if first in ("SELECT", "PRAGMA", "EXPLAIN"):
            return True
        if first == "WITH":
            upper = stripped.upper()
            return not any(kw in upper for kw in ("INSERT", "UPDATE", "DELETE", "REPLACE"))
        return False

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        is_ro = self._is_read_only_sql(sql)
        if self._is_memory or getattr(self._tx_local, "depth", 0) > 0 or not is_ro:
            with self._lock:
                if not is_ro:
                    self._invalidate(sql)
                rows = [dict(row) for row in self._conn.execute(sql, tuple(params)).fetchall()]
                if not is_ro and getattr(self._tx_local, "depth", 0) == 0:
                    self._conn.commit()
                return rows
        conn = self._get_read_conn()
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params: Iterable[Any] = (), default: Any = 0) -> Any:
        row = self.query_one(sql, params)
        if not row:
            return default
        value = next(iter(row.values()))
        return default if value is None else value

    # ------------------------------------------------------- app settings
    def _seed_settings(self) -> None:
        with self._lock:
            for key, default, *_ in SETTING_DEFS:
                self._conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)", (key, default)
                )
            shift_count = self._conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
            if shift_count == 0:
                s_start = self.get_setting("shift_start", "09:30")
                s_end = self.get_setting("shift_end", "18:30")
                s_grace = self.get_int("late_grace_minutes", 15)
                s_half = self.get_int("half_day_min_minutes", 240)
                self._conn.execute(
                    "INSERT INTO shifts (name, start_time, end_time, grace_minutes, half_day_minutes, overtime_min_minutes, is_default, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("General Shift", s_start, s_end, s_grace, s_half, 60, 1, utcnow_iso()),
                )
            self._seed_letter_templates()
            self._conn.commit()

    def _seed_letter_templates(self) -> None:
        count = self._conn.execute("SELECT COUNT(*) FROM letter_templates").fetchone()[0]
        if count > 0:
            self._indian_english_letter_templates()
            return
        now = utcnow_iso()
        templates = [
            (
                "offer",
                "Offer of Employment",
                "Offer of Employment - {{designation}}",
                "Dear {{employee_name}},\n\n"
                "We are pleased to offer you the position of {{designation}} at {{company_name}}. We were thoroughly impressed by your credentials and enthusiasm during the interview process.\n\n"
                "The key terms of your offer are summarised below:\n"
                "- Designation: {{designation}}\n"
                "- Department: {{department}}\n"
                "- Proposed Date of Joining: {{joined_on}}\n"
                "- Offered Monthly Gross Salary: ₹{{monthly_gross}} (Annual CTC: ₹{{annual_ctc}})\n"
                "- Work Location: Head Office / Authorised Company Location\n\n"
                "You will be on probation for a period of {{probation_months}} months from your date of joining. Upon successful completion of your probation, your employment will be confirmed in writing.\n\n"
                "Please sign and return the duplicate copy of this letter within 3 days as acceptance of this offer. We look forward to welcoming you to the {{company_name}} family!\n\n"
                "Sincerely,\nFor {{company_name}}\n\nAuthorised Signatory\nHR Department",
                now,
            ),
            (
                "appointment",
                "Letter of Appointment",
                "Letter of Appointment - {{employee_code}}",
                "Dear {{employee_name}},\n\n"
                "With reference to your application and subsequent discussions, we are pleased to appoint you as {{designation}} at {{company_name}}, effective from {{joined_on}}.\n\n"
                "Terms & Conditions of Employment:\n"
                "1. Employee Identification: Your official Employee Code is {{employee_code}}.\n"
                "2. Remuneration: You will receive a monthly gross salary of ₹{{monthly_gross}} (Annual CTC: ₹{{annual_ctc}}), subject to statutory and tax deductions as per applicable laws.\n"
                "3. Probation: You shall serve an initial probation period of {{probation_months}} months. During probation, either party may terminate employment with 15 days written notice.\n"
                "4. Working Hours & Attendance: You will adhere to the official shift timings and mark attendance daily through company attendance systems.\n"
                "5. Notice Period: Following confirmation, a notice period of {{notice_period}} days or salary in lieu thereof will be required for resignation.\n"
                "6. Confidentiality: You will safeguard all confidential information, client records, and intellectual property of {{company_name}}.\n\n"
                "We congratulate you on your appointment and wish you a rewarding career with us.\n\n"
                "Sincerely,\nFor {{company_name}}\n\nAuthorised Signatory\nHR Department",
                now,
            ),
            (
                "increment",
                "Salary Increment & Appraisal Letter",
                "Annual Compensation Revision - {{employee_name}}",
                "Dear {{employee_name}} ({{employee_code}}),\n\n"
                "In recognition of your performance, dedication, and valuable contributions to {{company_name}}, the management is pleased to revise your compensation package effective from {{effective_date}}.\n\n"
                "Revised Compensation Details:\n"
                "- Designation: {{designation}}\n"
                "- Department: {{department}}\n"
                "- Revised Monthly Gross Salary: ₹{{monthly_gross}}\n"
                "- Revised Annual CTC: ₹{{annual_ctc}}\n\n"
                "All other terms and conditions of your employment contract remain unchanged. We appreciate your consistent hard work and look forward to your continued leadership and excellence in achieving organisational goals.\n\n"
                "Congratulations and best wishes!\n\n"
                "Sincerely,\nFor {{company_name}}\n\nAuthorised Signatory\nHR Department",
                now,
            ),
            (
                "relieving",
                "Relieving & Experience Certificate",
                "Relieving Letter & Certificate of Experience - {{employee_code}}",
                "TO WHOMSOEVER IT MAY CONCERN\n\n"
                "This is to certify that {{employee_name}} (Employee Code: {{employee_code}}) was employed with {{company_name}} from {{joined_on}} to {{relieving_date}}.\n\n"
                "At the time of leaving the organisation, {{employee_name}} held the position of {{designation}} in the {{department}} Department.\n\n"
                "During their tenure with us, {{employee_name}} was found to be hardworking, sincere, and diligent. All company assets and clearances have been completed, and their Full & Final settlement has been processed. They have been relieved of their duties with effect from the close of business hours on {{relieving_date}}.\n\n"
                "We thank them for their services and wish them all the best in their future endeavors.\n\n"
                "Sincerely,\nFor {{company_name}}\n\nAuthorised Signatory\nHR Department",
                now,
            ),
        ]
        self._conn.executemany(
            "INSERT INTO letter_templates (slug, title, subject, body_text, updated_at) VALUES (?, ?, ?, ?, ?)",
            templates,
        )


    #: Spelling-only fixes applied to saved letter templates (Indian English, ₹ symbol).
    LETTER_SPELLINGS = (("summarized", "summarised"), ("Authorized", "Authorised"),
                        ("authorized", "authorised"), ("organizational", "organisational"),
                        ("Organization", "Organisation"), ("organization", "organisation"),
                        ("Rs {{", "₹{{"))

    def _indian_english_letter_templates(self) -> None:
        rows = self._conn.execute("SELECT slug, subject, body_text FROM letter_templates").fetchall()
        changed = False
        for row in rows:
            subject, body = row["subject"] or "", row["body_text"] or ""
            new_subject, new_body = subject, body
            for old, new in self.LETTER_SPELLINGS:
                new_subject, new_body = new_subject.replace(old, new), new_body.replace(old, new)
            if (new_subject, new_body) != (subject, body):
                self._conn.execute("UPDATE letter_templates SET subject = ?, body_text = ? WHERE slug = ?",
                                   (new_subject, new_body, row["slug"]))
                changed = True
        if changed and getattr(self._tx_local, "depth", 0) == 0:
            self._conn.commit()

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            self._drop_stale_caches()
            if self._settings_cache is None:
                self._settings_cache = {
                    row["key"]: row["value"] for row in self._conn.execute("SELECT key, value FROM app_settings")
                }
            cached = self._settings_cache.get(key)
        if cached is not None:
            return cached
        for def_key, def_value, *_ in SETTING_DEFS:
            if def_key == key:
                return def_value
        return default

    def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(float(self.get_setting(key, str(default))))
        except (TypeError, ValueError):
            return default

    def get_float(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self.get_setting(key, str(default)))
        except (TypeError, ValueError):
            return default

    def all_settings(self) -> dict[str, str]:
        self.get_setting("org_name")  # warm the cache
        with self._lock:
            return dict(self._settings_cache or {})

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    # ------------------------------------------------------------- audit
    def audit(self, *, actor: str | None, action: str, entity: str | None = None,
              entity_id: Any = None, detail: str | None = None, ip: str | None = None) -> None:
        support = SUPPORT_ACTOR.get()
        if support and not (actor or "").startswith("platform:"):
            # A support visit uses a customer login; the log must name the person who acted.
            actor = f"platform:{support} (as {actor or 'unknown'})"
        self.execute(
            "INSERT INTO audit_log (at, actor, action, entity, entity_id, detail, ip) VALUES (?,?,?,?,?,?,?)",
            (utcnow_iso(), actor, action, entity, None if entity_id is None else str(entity_id), detail, ip),
        )
