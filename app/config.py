"""HRMS configuration — brand tokens, paths and environment settings.

Brand palette is taken from the Fakhri IT Services website
(https://www.fakhriitservices.com): the primary colour there is #870808, with a
warm off-white surface (#f6f4f4), near-black ink (#141414), muted grey (#737373)
and warm hairlines (#e8e5e3). Headings use Poppins, body text uses Inter — the
same two families the site loads.
"""

from __future__ import annotations

import json
import math
import re
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
# Tests set HRMS_SKIP_DOTENV so a developer's real .env (live SMTP, WhatsApp, cloud
# database) can never leak into a test run.
if os.environ.get("HRMS_SKIP_DOTENV", "").strip().lower() not in ("1", "true", "yes"):
    load_dotenv(BASE_DIR / ".env")


# --------------------------------------------------------------------- brand
BRAND = {
    "org_name": "Fakhri IT Services",
    "product_name": "Fakhri HRMS",
    "tagline": "Attendance, people and payroll — one place",
    # Core palette lifted from fakhriitservices.com
    "primary": "#870808",
    "primary_dark": "#6f0606",
    "primary_light": "#a90a0a",
    "primary_soft": "#fdf2f2",
    "primary_soft_border": "#f3d6d6",
    "ink": "#141414",
    "ink_soft": "#262626",
    "muted": "#737373",
    "surface": "#f6f4f4",
    "card": "#ffffff",
    "border": "#e8e5e3",
    "navy": "#0a192f",
    "navy_soft": "#1c3f60",
    # Functional colours (not on their site — chosen to sit beside the maroon)
    "success": "#0f7b52",
    "success_soft": "#e8f5ee",
    "warning": "#b26a00",
    "warning_soft": "#fdf3e3",
    "danger": "#c91d1d",
    "danger_soft": "#fdecec",
    "info": "#1c3f60",
    "info_soft": "#eaf0f6",
    "font_heading": "'Poppins', 'Inter', system-ui, sans-serif",
    "font_body": "'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif",
}


#: Paid leave earned per month of service when no setting is saved (one value everywhere).
DEFAULT_PL_ACCRUAL_PER_MONTH = 1.5


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name, "")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    """Runtime configuration. Every field maps to an ``HRMS_*`` env var."""

    app_name: str = "Fakhri HRMS"
    org_name: str = BRAND["org_name"]
    data_dir: Path = field(default_factory=lambda: Path(_env("HRMS_DATA_DIR", str(BASE_DIR / "data"))))
    db_filename: str = "hrms.db"
    timezone: str = field(default_factory=lambda: _env("HRMS_TZ", "Asia/Kolkata"))

    # --- face recognition service (the Face API project) ------------------
    faceapi_url: str = field(default_factory=lambda: _env("HRMS_FACEAPI_URL", "http://127.0.0.1:8000"))
    #: Key the HRMS sends to the Face API. Falls back to FACEAPI_SERVICE_KEY (the Face API's
    #: own service key) so one value in .env serves both containers.
    faceapi_key: str = field(default_factory=lambda: _env("HRMS_FACEAPI_KEY", "") or _env("FACEAPI_SERVICE_KEY", ""))
    #: Daily encrypted backup of every workspace at this UTC hour (0-23). Empty = off.
    daily_backup_hour: str = field(default_factory=lambda: _env("HRMS_DAILY_BACKUP_HOUR", ""))
    #: Second place for each backup, on another disk or machine (a mounted folder).
    backup_copy_dir: str = field(default_factory=lambda: _env("HRMS_BACKUP_COPY_DIR", ""))
    face_collection: str = field(default_factory=lambda: _env("HRMS_FACE_COLLECTION", "employees"))
    face_timeout: float = field(default_factory=lambda: float(_env("HRMS_FACE_TIMEOUT", "20")))
    #: Gate scans: a hung or overloaded Face API must never freeze the whole app.
    #: At most ``face_max_concurrent`` inference calls run at once; a scan waits up to
    #: ``face_queue_wait`` seconds for a slot, then the gate is told to scan again.
    face_max_concurrent: int = field(default_factory=lambda: int(_env("HRMS_FACE_MAX_CONCURRENT", "4")))
    face_queue_wait: float = field(default_factory=lambda: float(_env("HRMS_FACE_QUEUE_WAIT", "1.5")))
    face_scan_timeout: float = field(default_factory=lambda: float(_env("HRMS_FACE_SCAN_TIMEOUT", "20")))
    #: After this many timeouts / 5xx in a row, treat the Face API as down for a while.
    face_breaker_failures: int = field(default_factory=lambda: int(_env("HRMS_FACE_BREAKER_FAILURES", "3")))
    face_breaker_seconds: float = field(default_factory=lambda: float(_env("HRMS_FACE_BREAKER_SECONDS", "30")))
    #: Worker threads for request handlers (FastAPI's default is 40).
    threadpool_size: int = field(default_factory=lambda: int(_env("HRMS_THREADPOOL_SIZE", "100")))
    #: When true the kiosk only shows the scanner if the face service answered.
    face_required_for_kiosk: bool = field(default_factory=lambda: _env_bool("HRMS_FACE_REQUIRED", False))

    # --- sessions ---------------------------------------------------------
    secret_key: str = field(default_factory=lambda: _env("HRMS_SECRET_KEY", ""))
    session_cookie: str = "hrms_session"
    hr_session_hours: int = field(default_factory=lambda: int(_env("HRMS_SESSION_HOURS", "12")))
    employee_session_days: int = field(default_factory=lambda: int(_env("HRMS_EMPLOYEE_SESSION_DAYS", "30")))
    kiosk_session_days: int = field(default_factory=lambda: int(_env("HRMS_KIOSK_SESSION_DAYS", "7")))
    #: Cookies carry ``Secure`` (HTTPS only). On by default for SaaS deployments.
    secure_cookies: bool = field(
        default_factory=lambda: _env_bool("HRMS_SECURE_COOKIES", _env_bool("HRMS_SAAS_MODE", False))
    )

    # --- multi-tenant SaaS (disabled by default for v1 safety) ------------
    saas_mode: bool = field(default_factory=lambda: _env_bool("HRMS_SAAS_MODE", False))
    require_login_otp: bool = field(default_factory=lambda: _env_bool("HRMS_REQUIRE_LOGIN_OTP", False))
    platform_host: str = field(default_factory=lambda: _env("HRMS_PLATFORM_HOST", "platform.hrms.fakhriitservices.com"))
    base_domain: str = field(default_factory=lambda: _env("HRMS_BASE_DOMAIN", "hrms.fakhriitservices.com"))
    pool_max_dbs: int = field(default_factory=lambda: int(_env("HRMS_POOL_MAX_DBS", "32")))
    platform_admin_email: str = field(default_factory=lambda: _env("HRMS_PLATFORM_ADMIN_EMAIL", "kuldeepmaurya4296@gmail.com"))
    platform_admin_password: str = field(default_factory=lambda: _env("HRMS_PLATFORM_ADMIN_PASSWORD", ""))
    razorpay_key_id: str = field(default_factory=lambda: _env("RAZORPAY_KEY_ID", "") or _env("HRMS_RAZORPAY_KEY_ID", ""))
    razorpay_key_secret: str = field(default_factory=lambda: _env("RAZORPAY_KEY_SECRET", "") or _env("HRMS_RAZORPAY_KEY_SECRET", ""))
    razorpay_webhook_secret: str = field(default_factory=lambda: _env("RAZORPAY_WEBHOOK_SECRET", "") or _env("HRMS_RAZORPAY_WEBHOOK_SECRET", ""))
    #: Extra browser origins allowed to call /api/public (comma separated). The platform's
    #: own domains and the Capacitor app origins are always allowed.
    public_cors_origins: str = field(default_factory=lambda: _env("HRMS_PUBLIC_CORS_ORIGINS", ""))
    #: Optional Cloudflare Turnstile captcha for the public trial sign-up.
    turnstile_site_key: str = field(default_factory=lambda: _env("HRMS_TURNSTILE_SITE_KEY", ""))
    turnstile_secret: str = field(default_factory=lambda: _env("HRMS_TURNSTILE_SECRET", ""))
    #: Refuse to start a SaaS deployment whose security settings are unsafe.
    strict_production: bool = field(default_factory=lambda: _env_bool("HRMS_STRICT_PRODUCTION", False))
    #: Optional primary-tenant external score MongoDB URIs (env fallback when not overridden in DB).
    fakhri_mongodb_uri: str = field(default_factory=lambda: _env("FAKHRI_MONGODB_URI", ""))
    flexsell_mongodb_uri: str = field(default_factory=lambda: _env("FLEXSELL_MONGODB_URI", ""))

    # --- misc -------------------------------------------------------------
    public_base_url: str = field(default_factory=lambda: _env("HRMS_PUBLIC_BASE_URL", "https://hrms.fakhriitservices.com"))
    log_level: str = field(default_factory=lambda: _env("HRMS_LOG_LEVEL", "INFO"))
    #: Interactive API docs at /api/docs — off unless explicitly enabled (SEC-07).
    api_docs: bool = field(default_factory=lambda: _env_bool("HRMS_API_DOCS", False))
    default_hr_username: str = field(default_factory=lambda: _env("HRMS_DEFAULT_HR_USER", "hr"))
    default_hr_password: str = field(default_factory=lambda: _env("HRMS_DEFAULT_HR_PASSWORD", ""))
    default_kiosk_username: str = field(default_factory=lambda: _env("HRMS_DEFAULT_KIOSK_USER", "gate"))
    default_kiosk_password: str = field(default_factory=lambda: _env("HRMS_DEFAULT_KIOSK_PASSWORD", ""))
    #: Duplicate kiosk scans from the same face inside this window are ignored.
    kiosk_debounce_seconds: int = field(default_factory=lambda: int(_env("HRMS_KIOSK_DEBOUNCE", "45")))
    #: Gate scans keep working with no network, and sync when it returns.
    kiosk_offline: bool = field(default_factory=lambda: _env_bool("HRMS_KIOSK_OFFLINE", True))
    #: A saved scan older than this is refused at sync and HR is told.
    kiosk_offline_max_hours: int = field(default_factory=lambda: int(_env("HRMS_KIOSK_OFFLINE_MAX_HOURS", "72")))
    #: Gate and field scans cannot check out until this long after check-in.
    min_checkout_minutes: int = field(default_factory=lambda: int(_env("HRMS_MIN_CHECKOUT_MINUTES", "120")))

    # --- notifications ---------------------------------------------------
    #: Email transport. Leave ``smtp_host`` empty to use the console driver,
    #: which writes real .eml files into data/outbox/ (demos and tests).
    smtp_host: str = field(default_factory=lambda: _env("HRMS_SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: int(_env("HRMS_SMTP_PORT", "587")))
    smtp_user: str = field(default_factory=lambda: _env("HRMS_SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: _env("HRMS_SMTP_PASSWORD", ""))
    smtp_from: str = field(default_factory=lambda: _env("HRMS_SMTP_FROM", ""))
    #: Where staff replies go, and the HR address named in emails.
    hr_contact_email: str = field(default_factory=lambda: _env("HRMS_HR_EMAIL", "hr@fakhriitservices.com"))
    smtp_tls: str = field(
        default_factory=lambda: (
            _env("HRMS_SMTP_TLS")
            or ("ssl" if int(_env("HRMS_SMTP_PORT", "587") or "587") == 465 else "starttls")
        )
    )  # starttls|ssl|none
    smtp_timeout: float = field(default_factory=lambda: float(_env("HRMS_SMTP_TIMEOUT", "20")))

    #: WhatsApp / SMS provider: console | waha | twilio | meta
    #: Defaults to console so a server without a .env still starts; choosing "waha" requires
    #: HRMS_WAHA_API_KEY (checked in __post_init__).
    whatsapp_provider: str = field(default_factory=lambda: _env("HRMS_WHATSAPP_PROVIDER", "console"))
    waha_api_url: str = field(default_factory=lambda: _env("HRMS_WAHA_URL", "http://waha:3000"))
    waha_api_key: str = field(default_factory=lambda: _env("HRMS_WAHA_API_KEY", ""))
    waha_session: str = field(default_factory=lambda: _env("HRMS_WAHA_SESSION", "default"))
    sms_provider: str = field(default_factory=lambda: _env("HRMS_SMS_PROVIDER", "console"))
    twilio_account_sid: str = field(default_factory=lambda: _env("HRMS_TWILIO_ACCOUNT_SID", ""))
    twilio_auth_token: str = field(default_factory=lambda: _env("HRMS_TWILIO_AUTH_TOKEN", ""))
    twilio_from: str = field(default_factory=lambda: _env("HRMS_TWILIO_FROM", ""))
    meta_phone_id: str = field(default_factory=lambda: _env("HRMS_META_PHONE_ID", ""))
    meta_token: str = field(default_factory=lambda: _env("HRMS_META_TOKEN", ""))

    #: Master switch for outbound email (the queue still records messages)
    notify_email_enabled: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_EMAIL", True))
    #: The bell in the app, and web push to phones and computers.
    notify_push: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_PUSH", True))
    #: Contact the browser push services can reach the sender at.
    push_subject: str = field(default_factory=lambda: _env("HRMS_PUSH_SUBJECT", "mailto:hr@fakhriitservices.com"))
    #: Path to Firebase service account JSON for native Android/iOS FCM push.
    firebase_credentials_path: str = field(default_factory=lambda: _env("HRMS_FIREBASE_CREDENTIALS", ""))
    #: Birthday and anniversary wishes to employees, and reminders to HR.
    notify_celebrations: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_CELEBRATIONS", True))
    #: Local hour from which each day's wishes and reminders go out.
    celebration_hour: int = field(default_factory=lambda: int(_env("HRMS_CELEBRATION_HOUR", "9")))

    #: Automatic triggers
    notify_punch_in: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_PUNCH_IN", True))
    notify_punch_out: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_PUNCH_OUT", True))
    notify_late: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_LATE", True))
    notify_leave_email: bool = field(default_factory=lambda: _env_bool("HRMS_NOTIFY_LEAVE", True))
    notify_whatsapp_attendance: bool = field(
        default_factory=lambda: _env_bool("HRMS_NOTIFY_WHATSAPP_ATTENDANCE", True)
    )
    notify_whatsapp_payslip: bool = field(
        default_factory=lambda: _env_bool("HRMS_NOTIFY_WHATSAPP_PAYSLIP", True)
    )
    payroll_auto_send_whatsapp: bool = field(
        default_factory=lambda: _env_bool("HRMS_PAYROLL_AUTO_SEND_WHATSAPP", False)
    )
    payroll_auto_send_email: bool = field(
        default_factory=lambda: _env_bool("HRMS_PAYROLL_AUTO_SEND_EMAIL", False)
    )
    missing_punch_policy: str = field(
        default_factory=lambda: _env("HRMS_MISSING_PUNCH_POLICY", "absent")
    )
    notify_whatsapp_leave: bool = field(
        default_factory=lambda: _env_bool("HRMS_NOTIFY_WHATSAPP_LEAVE", True)
    )
    notify_whatsapp_reminders: bool = field(
        default_factory=lambda: _env_bool("HRMS_NOTIFY_WHATSAPP_REMINDERS", True)
    )
    notify_whatsapp_celebrations: bool = field(
        default_factory=lambda: _env_bool("HRMS_NOTIFY_WHATSAPP_CELEBRATIONS", True)
    )
    hr_whatsapp_phone: str = field(
        default_factory=lambda: _env("HRMS_HR_WHATSAPP_PHONE", "")
    )
    #: How often the background thread drains the outbox, in seconds
    notify_interval_seconds: float = field(default_factory=lambda: float(_env("HRMS_NOTIFY_INTERVAL", "20")))

    # --- self-service password reset -------------------------------------
    otp_ttl_minutes: int = field(default_factory=lambda: int(_env("HRMS_OTP_TTL_MINUTES", "10")))
    otp_max_attempts: int = field(default_factory=lambda: int(_env("HRMS_OTP_MAX_ATTEMPTS", "5")))
    #: Minimum seconds between two OTP emails for the same account
    otp_cooldown_seconds: int = field(default_factory=lambda: int(_env("HRMS_OTP_COOLDOWN", "60")))
    #: Show the employee's name on the gate screen. OFF by default: the scanner is
    #: shared, and a queue of colleagues should not see whose attendance was just
    #: marked. Turn it on only if your gate staff need it to verify a match.
    kiosk_show_name: bool = field(default_factory=lambda: _env_bool("HRMS_KIOSK_SHOW_NAME", False))

    # --- Supabase Cloud Sync ---------------------------------------------
    #: OFF by default. Syncing rewrites the Postgres mirror, truncating and deleting
    #: rows, so it only ever runs when explicitly enabled with a URL from the environment.
    supabase_url: str = field(default_factory=lambda: _env("HRMS_SUPABASE_URL", ""))
    supabase_db_url: str = field(default_factory=lambda: _env("HRMS_SUPABASE_DB_URL", ""))
    supabase_sync_enabled: bool = field(default_factory=lambda: _env_bool("HRMS_SUPABASE_SYNC_ENABLED", False))
    supabase_sync_interval: int = field(default_factory=lambda: int(_env("HRMS_SUPABASE_SYNC_INTERVAL", "60")))

    # --- Face match safety ------------------------------------------------
    #: ``log`` records what the current-template check would do; ``enforce`` applies it.
    #: Enforce only after scripts/face_gallery_report.py shows every active employee
    #: has a matching template, because a missing ``face_id`` would lock them out.
    face_template_check: str = field(default_factory=lambda: _env("HRMS_FACE_TEMPLATE_CHECK", "log").lower())
    #: Show the head-turn prompt on the kiosk. Needs FaceAPI liveness to be calibrated.
    kiosk_active_challenge: bool = field(default_factory=lambda: _env_bool("HRMS_KIOSK_ACTIVE_CHALLENGE", False))

    @property
    def db_path(self) -> Path:
        return self.data_dir / self.db_filename

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):  # pragma: no cover - bad env value
            return ZoneInfo("UTC")

    def load_or_create_secret(self) -> str:
        """Signing key for session cookies — generated once, then persisted."""
        if self.secret_key:
            return self.secret_key
        path = self.data_dir / "secret_key.txt"
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                self.secret_key = value
                return value
        value = secrets.token_urlsafe(48)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n", encoding="utf-8")
        path.chmod(0o600)
        self.secret_key = value
        return value

    def __post_init__(self) -> None:
        if self.whatsapp_provider == "waha":
            if not self.waha_api_key or self.waha_api_key == "fakhri_hrms_waha_secret":
                raise RuntimeError(
                    "HRMS_WAHA_API_KEY must be set in environment when whatsapp_provider is 'waha' and cannot use committed default 'fakhri_hrms_waha_secret'."
                )


_settings: Settings | None = None


def get_settings(refresh: bool = False) -> Settings:
    global _settings
    if _settings is None or refresh:
        _settings = Settings()
        _settings.load_or_create_secret()
    return _settings


#: Editable, admin-facing settings stored in the ``app_settings`` table.
#: (key, default value, human label, input type, help text)
#: Highest value accepted for a numeric setting. Every number must also be finite and not negative.
SETTING_MAX: dict[str, float] = {
    "late_grace_minutes": 720, "half_day_min_minutes": 1440, "standard_work_minutes": 1440,
    "pl_lop_threshold_days": 31, "payroll_finalise_from_day": 31, "pl_accrual_per_month": 31,
    "pl_annual_quota": 366, "sl_annual_quota": 366, "cl_annual_quota": 366, "leave_max_carry_forward": 366,
    "overtime_rate_multiplier": 10, "overtime_max_hours_per_day": 24, "overtime_max_hours_per_month": 744,
    "flexi_window_minutes": 720, "late_slab_1_minutes": 1440, "late_slab_2_minutes": 1440,
    "late_slab_1_penalty": 100000, "late_slab_2_penalty": 100000, "auto_half_day_late_minutes": 1440,
    "late_marks_per_half_lop": 31, "checkout_only_window_minutes": 1440, "notice_period_days": 365,
    "geofence_radius_meters": 100000, "field_max_accuracy_m": 100000, "supabase_sync_interval": 86400,
}


def setting_problem(key: str, value: str) -> str | None:
    """Why ``value`` cannot be saved for ``key`` in :data:`SETTING_DEFS` (``None`` = fine)."""
    definition = next((d for d in SETTING_DEFS if d[0] == key), None)
    if definition is None:
        return f"Unknown setting '{key}'."
    _key, _default, label, kind, _help = definition
    value = value.strip()
    if kind.startswith("select:"):
        return None if value in kind[7:].split("|") else f"{label}: choose one of the listed options."
    if kind == "time":
        return None if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) else f"{label} must be a time such as 09:30."
    if kind == "number" and value:
        try:
            number = float(value)
        except ValueError:
            return f"{label} must be a number."
        top = SETTING_MAX.get(key, 1_000_000)
        if not (math.isfinite(number) and 0 <= number <= top):
            return f"{label} must be between 0 and {top:g}."
    if key in ("employee_code_prefix", "letter_ref_prefix") and not re.fullmatch(r"[A-Za-z0-9/_-]{0,20}", value):
        return f"{label}: use up to 20 letters, numbers, / _ or -."
    if key == "department_late_overrides" and value:
        try:
            rules = json.loads(value)
        except ValueError:
            rules = None
        if not isinstance(rules, dict) or not all(isinstance(rule, dict) for rule in rules.values()):
            return f"{label} is not valid. Leave it empty if you do not need it."
    return None


#: What a settings choice is called on screen; ("", option) applies to every setting.
SETTING_OPTION_LABELS: dict[tuple[str, str], str] = {
    ("face_login", "on"): "Allowed", ("face_login", "live_only"): "Only when a live person is confirmed",
    ("", "yes"): "Yes", ("", "no"): "No", ("", "1"): "On", ("", "0"): "Off", ("", "off"): "Off",
    ("payroll_basis_days", "calendar"): "Calendar days in the month", ("payroll_basis_days", "26"): "Fixed 26 days",
    ("intern_payslip_mode", "off"): "No payslip for interns",
    ("intern_payslip_mode", "stipend_statement"): "Simple stipend statement",
    ("intern_payslip_mode", "full_payslip"): "Full payslip",
    ("pl_policy_mode", "accrual"): "Earned each month of service", ("pl_policy_mode", "fixed"): "Full quota at the start of the year",
    ("leave_carry_forward", "no"): "No, unused leave lapses", ("leave_carry_forward", "yes"): "Yes, carry unused leave forward",
    ("leave_carry_forward_cycle", "financial_year"): "Financial year (1 April to 31 March)",
    ("leave_carry_forward_cycle", "calendar_year"): "Calendar year (1 January to 31 December)",
    ("leave_carry_forward_cycle", "academic_year"): "Academic year (1 June to 31 May)",
    ("support_access", "full"): "Can sign in and make changes", ("support_access", "read_only"): "Can look, not change",
    ("support_access", "off"): "No support sign-in",
    ("late_policy_mode", "none"): "Record only", ("late_policy_mode", "lop_count_only"): "Half-day pay cut after several late marks",
    ("late_policy_mode", "tiered_fine_only"): "Fine by minutes late", ("late_policy_mode", "hybrid_both"): "Fine and pay cut",
    ("missing_punch_policy", "absent"): "Absent until HR corrects it", ("missing_punch_policy", "half_day_lop"): "Half day",
    ("missing_punch_policy", "none"): "Keep as present",
    ("on_leave_punch_policy", "auto_reverse"): "Mark present and return the leave day",
    ("on_leave_punch_policy", "block"): "Refuse the scan",
    ("allow_employee_self_punch", "disabled"): "Gate scanner only",
    ("allow_employee_self_punch", "geofence_only"): "At allowed locations", ("allow_employee_self_punch", "always_allowed"): "From anywhere",
    ("kiosk_scan_mode", "tap"): "Tap to scan", ("kiosk_scan_mode", "continuous"): "Always scanning",
    ("kiosk_confirmation", "full"): "Name, code and time", ("kiosk_confirmation", "anonymous"): "Time only",
}

SETTING_DEFS: list[tuple[str, str, str, str, str]] = [
    ("org_name", BRAND["org_name"], "Organisation name", "text", "Shown in the header and on payslips."),
    ("shift_start", "09:30", "Shift start", "time",
     "Scans after start + grace are marked LATE. Applies to the default shift. Employees assigned to another shift "
     "follow that shift. Records already saved do not change."),
    ("shift_end", "18:30", "Shift end", "time", "Used to compute expected working hours."),
    ("late_grace_minutes", "15", "Late grace (minutes)", "number", "How late someone may be before being marked late."),
    ("half_day_min_minutes", "240", "Half-day threshold (minutes)", "number",
     "Worked less than this on a full day is treated as a half day."),
    ("standard_work_minutes", "480", "Standard work day (minutes)", "number", "Displayed on the dashboard."),
    ("payroll_basis_days", "calendar", "Payroll basis", "select:calendar|26",
     "Divide monthly salary by calendar days in the month, or by a fixed 26."),
    ("statutory_deductions_enabled", "no", "Statutory Deductions (PF / ESI / Professional Tax)", "select:no|yes",
     "no = Disabled company-wide (PF, ESI, and Professional Tax will NOT be deducted from payslips) · yes = Enabled (deductions follow employee salary structure)."),
    ("intern_payslip_mode", "off", "Intern / Trainee Payslip Mode", "select:off|stipend_statement|full_payslip",
     "off = Payroll amount calculates normally, but no payslip/document is generated or shown to interns/trainees · stipend_statement = Simplified Stipend Statement · full_payslip = Standard salary slip."),
    ("recognition_show_leaderboard", "yes", "Show top-3 leaderboard to employees", "select:yes|no",
     "yes = every employee sees the names and scores of the current top 3 on their home page · no = each person sees only their own score."),
    ("field_require_selfie", "no", "Require a selfie for mobile check-in", "select:no|yes",
     "yes = field / mobile punches need a selfie that matches the employee's enrolled face."),
    ("field_max_accuracy_m", "500", "Max GPS inaccuracy for 'from anywhere' punches (m)", "number",
     "Mobile punches in 'from anywhere' mode are refused when the phone's location is less precise than this."),
    ("pl_lop_threshold_days", "15", "No PL accrual in months with this many LOP days", "number",
     "Accrual mode: a month with at least this many absent / unpaid-leave days earns no paid leave. 0 = always accrue."),
    ("payroll_finalise_from_day", "0", "Finalise payroll from day", "number",
     "Earliest day of the month a run may be finalised or paid. 0 = the last day of the month."),
    ("payroll_auto_send_whatsapp", "no", "Auto-send payslip via WhatsApp on finalisation", "select:no|yes",
     "no = Do not automatically send WhatsApp PDF payslips when payroll is finalised (HR can send manually from the payroll page) · yes = Automatically queue WhatsApp PDF payslips to employees upon finalisation."),
    ("payroll_auto_send_email", "no", "Auto-send payslip via Email on finalisation", "select:no|yes",
     "no = Do not automatically email payslips when payroll is finalised · yes = Automatically email PDF payslips to employees with an email address upon finalisation."),
    ("pl_policy_mode", "accrual", "Paid leave policy", "select:accrual|fixed",
     "accrual = earns leave monthly per month of service · fixed = full annual quota granted upfront each financial year."),
    ("pl_accrual_per_month", str(DEFAULT_PL_ACCRUAL_PER_MONTH), "Paid leave accrual / month", "number",
     "Used in accrual mode: months of service x this value."),
    ("pl_annual_quota", "6.0", "Paid leave annual quota / year", "number",
     "Used in fixed mode: annual paid leave granted each financial year."),
    ("sl_annual_quota", "6.0", "Sick leave quota / year", "number",
     "Annual sick leave quota granted to each employee."),
    ("cl_annual_quota", "6.0", "Casual leave quota / year", "number",
     "Annual casual leave quota granted to each employee."),
    ("leave_carry_forward", "no", "Carry forward leaves", "select:no|yes",
     "Whether unused leaves from previous cycle carry forward into the new cycle."),
    ("leave_carry_forward_cycle", "financial_year", "Leave carry forward cycle", "select:financial_year|calendar_year|academic_year",
     "financial_year = 1 April to 31 March · calendar_year = 1 January to 31 December · academic_year = 1 June to 31 May."),
    ("support_access", "full", "Platform support access", "select:full|read_only|off",
     "full = the vendor's support team can sign in to help (every visit is logged and emailed to admins) · "
     "read_only = support can look but not change anything · off = no support sign-in."),
    ("overtime_enabled", "no", "Automatic Overtime (OT) pay", "select:no|yes",
     "yes = Pay extra hours worked beyond shift duration (minimum shift OT threshold applies)."),
    ("overtime_rate_multiplier", "1.5", "Overtime rate multiplier", "number",
     "Hourly overtime multiplier (e.g. 1.5 for 1.5x or 2.0 for double rate)."),
    ("overtime_max_hours_per_day", "4", "Overtime cap per day (hours)", "number",
     "Most overtime paid for one day, so a forgotten check-out is not paid as overtime. 0 = no cap."),
    ("overtime_max_hours_per_month", "0", "Overtime cap per month (hours)", "number",
     "Most overtime paid in a month (the Factories Act allows about 50 hours a quarter). 0 = no cap."),
    ("flexi_window_minutes", "0", "Flexi-hours arrival window (minutes)", "number",
     "0 = strict shift start + grace · >0 = employees arriving within this many minutes of shift start are not marked late."),
    ("department_late_overrides", "{}", "Late rules for single departments", "text",
     "Only for departments that do not follow the company rule, e.g. teaching staff."),
    ("leave_max_carry_forward", "0", "Max carry forward days (0 = unlimited)", "number",
     "Maximum number of unused leave days to carry forward. 0 = carry forward all unused days."),
    ("week_off_days", "6", "Weekly off days", "weekdays",
     "Tick every day that is always off — e.g. Saturday + Sunday for a 5-day week. Changes apply to draft "
     "and future months; finalised payroll months keep their figures."),
    ("saturday_off_weeks", "", "Alternate Saturdays off", "text",
     "Only if Saturday is a working day: which Saturdays of the month are off, e.g. 2,4. Leave empty for none."),
    ("late_policy_mode", "tiered_fine_only", "Late arrival policy",
     "select:none|lop_count_only|tiered_fine_only|hybrid_both",
     "none = record only · lop_count_only = every N late marks cost half a day · tiered_fine_only = fines by "
     "slab · hybrid_both = fines and the count rule."),
    ("late_slab_1_minutes", "15", "Late slab 1 (minutes after grace)", "number",
     "First fine slab: late by up to this many minutes after the grace period."),
    ("late_slab_1_penalty", "50", "Late slab 1 fine (₹)", "number", "Fine for an arrival inside slab 1."),
    ("late_slab_2_minutes", "30", "Late slab 2 (minutes)", "number",
     "The next band of minutes; anything later but before the half-day cutoff is also charged slab 2."),
    ("late_slab_2_penalty", "100", "Late slab 2 fine (₹)", "number", "Fine for an arrival in slab 2 or later."),
    ("auto_half_day_late_minutes", "60", "Auto half day after (minutes from shift start)", "number",
     "Arriving this many minutes after shift start or later makes the day a half day (0.5 LOP, no fine). 0 = off."),
    ("late_marks_per_half_lop", "3", "Late marks per half-day LOP", "number",
     "0 disables the rule; otherwise every N late marks deduct half a day."),
    ("missing_punch_policy", "absent", "Missing punch policy (incomplete punch-in or punch-out)", "select:absent|half_day_lop|none",
     "absent = a past day with only punch-in or only punch-out is treated as Absent (1.0 LOP) until regularized by HR · half_day_lop = treated as Half Day (0.5 LOP) · none = keep marked present."),
    ("checkout_only_window_minutes", "120", "Late first scan counts as check-out (minutes before shift end)", "number",
     "A first scan this close to shift end, or after it, is recorded as check-out with no check-in, and HR adds "
     "the check-in through a correction. 0 = every first scan is a check-in."),
    ("on_leave_punch_policy", "auto_reverse", "Punch-in on approved leave day", "select:auto_reverse|block",
     "auto_reverse = mark Present and automatically return the leave day to the employee's balance · block = refuse the scan until HR cancels the leave."),
    ("face_login", "on", "Sign in with face on the login page", "select:on|live_only|off",
     "on = allowed; a login code is still asked for when codes are required · live_only = only when the face service "
     "confirms a live person, not a photo · off = password or passkey only."),
    ("employee_code_prefix", "", "Employee code prefix", "text",
     "Used for the next employee code, e.g. EMP gives EMP001. Leave empty to continue the pattern you already use."),
    ("letter_ref_prefix", "", "Letter reference prefix", "text",
     "Start of the reference number on new letters, e.g. ACME/HR. Leave empty for the default."),
    ("currency_symbol", "₹", "Currency symbol", "text", "Used on payroll screens and payslips."),
    ("annual_leave_types", "paid,sick,casual,unpaid", "Leave types", "text",
     "Comma-separated leave types offered when applying leave."),
    ("company_notice_footer", "", "Noticeboard footer", "text",
     "Optional line shown under every announcement, e.g. a helpdesk number."),
    ("notice_period_days", "30", "Notice period (days)", "number",
     "Default notice for resignations; a shorter notice is recovered in the F&F unless waived."),
    ("allow_employee_self_punch", "disabled", "Employee self-punch (mobile)", "select:disabled|geofence_only|always_allowed",
     "disabled = gate kiosk only · geofence_only = within an allowed location · always_allowed = from anywhere "
     "(location still recorded). Can be overridden per employee."),
    ("kiosk_scan_mode", "tap", "Gate scanner mode", "select:tap|continuous",
     "tap = camera off until someone taps the screen (saves the tablet's battery) · continuous = always "
     "scanning, for the morning rush."),
    ("kiosk_confirmation", "full", "Gate confirmation card", "select:full|anonymous",
     "full = name, code, designation and IN/OUT for 3.5 s · anonymous = only IN/OUT and the time."),
    ("geofence_radius_meters", "200", "GPS attendance radius (m)", "number",
     "How close a field employee must be to an allowed location to mark attendance."),
    ("hr_whatsapp_phone", "", "HR / Admin WhatsApp Number", "text",
     "Receives daily attendance summary and leave request notifications."),
    ("notify_whatsapp_attendance", "1", "WhatsApp Attendance Notifications", "select:1|0",
     "1 = Send WhatsApp messages to employees on punch-in / punch-out and daily attendance summary to HR · 0 = Disabled."),
    ("notify_whatsapp_reminders", "1", "WhatsApp Shift Reminders", "select:1|0",
     "1 = Send WhatsApp reminders to employees who have not checked in or forgot to check out · 0 = Disabled."),
    ("supabase_sync_enabled", "0", "Supabase Cloud Sync", "select:0|1",
     "Replicate local SQLite tables and rows to cloud Supabase PostgreSQL in background."),
    ("supabase_db_url", "", "Supabase PostgreSQL Database URL", "text",
     "PostgreSQL pooler connection URI (e.g. postgresql://postgres:password@db.xxx.supabase.co:5432/postgres)."),
    ("supabase_sync_interval", "60", "Supabase Sync Interval (seconds)", "number",
     "Seconds between background sync checks (minimum 15s)."),
    ("deduct_score_on_paid_leave", "no", "Deduct Attendance Reliability on approved paid leave", "select:no|yes",
     "no = Approved paid leave (PL/CL/SL) does not reduce Attendance Reliability score · yes = Count only physical presence against total working days."),
]
