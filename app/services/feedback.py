"""Anonymous employee feedback service.

Employees submit feedback through a modal dialog; once submitted, it is never
shown back on the employee side. HR and Admin can read and manage every
submission in their inbox without any sender identity. For severe/unethical
cases, an encrypted sender token is retained strictly in the database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from ..db import Storage, utcnow_iso

DELETE_MIN_DAYS = 60

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("workplace", "Workplace & Culture"),
    ("management", "Management & Leadership"),
    ("policy_payroll", "Policy & Payroll"),
    ("ethics_safety", "Ethics, Safety & Harassment"),
    ("facilities", "Facilities & Tools"),
    ("suggestion", "Suggestion & Ideas"),
    ("other", "Other"),
)
CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)

STATUSES: tuple[tuple[str, str], ...] = (
    ("new", "New"),
    ("in_review", "In Review"),
    ("resolved", "Resolved"),
)
STATUS_LABELS: dict[str, str] = dict(STATUSES)

MAX_DAILY_SUBMISSIONS = 5
MIN_MESSAGE_LEN = 10
MAX_MESSAGE_LEN = 2000


class FeedbackError(ValueError):
    """Raised when feedback input fails validation or rate-limit checks."""


def _fernet_for_secret(secret_key: str) -> Fernet:
    """Derive a deterministic Fernet key from the application secret_key."""
    digest = hashlib.sha256(f"fakhri-anon-feedback:{secret_key}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _sender_hmac(secret_key: str, employee_id: int) -> str:
    """One-way HMAC for per-employee daily rate-limiting without exposing IDs."""
    return hmac.new(
        secret_key.encode("utf-8"),
        f"anon-fb:{employee_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def encrypt_sender_ref(secret_key: str, *, employee_id: int, user_id: int) -> str:
    """Encrypt sender IDs for DB-only storage in severe/unethical cases."""
    payload = json.dumps({"employee_id": int(employee_id), "user_id": int(user_id)}).encode("utf-8")
    return _fernet_for_secret(secret_key).encrypt(payload).decode("ascii")


def decrypt_sender_ref(secret_key: str, token: str) -> dict[str, int] | None:
    """Decrypt DB-stored sender reference (server-side compliance/CLI use only)."""
    try:
        raw = _fernet_for_secret(secret_key).decrypt(token.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return {"employee_id": int(data["employee_id"]), "user_id": int(data["user_id"])}
    except (InvalidToken, ValueError, KeyError, TypeError):
        return None


def submit_feedback(
    storage: Storage,
    *,
    employee_id: int,
    user_id: int,
    secret_key: str,
    category: str,
    message: str,
) -> str:
    """Validate, rate-limit, and store anonymous feedback. Returns reference code."""
    clean_cat = (category or "").strip().lower()
    if clean_cat not in CATEGORY_LABELS:
        raise FeedbackError("Please choose a valid feedback category.")

    clean_msg = (message or "").strip()
    if len(clean_msg) < MIN_MESSAGE_LEN:
        raise FeedbackError(f"Please write at least {MIN_MESSAGE_LEN} characters.")
    if len(clean_msg) > MAX_MESSAGE_LEN:
        raise FeedbackError(f"Feedback cannot exceed {MAX_MESSAGE_LEN} characters.")

    if not employee_id or employee_id <= 0:
        raise FeedbackError("Only linked employees can submit feedback.")

    sender_hash = _sender_hmac(secret_key, employee_id)
    now = utcnow_iso()
    today_prefix = now[:10]
    row = storage.query_one(
        "SELECT COUNT(*) AS n FROM anonymous_feedback WHERE sender_hash = ? AND created_at LIKE ?",
        (sender_hash, f"{today_prefix}%"),
    )
    if int(row["n"] if row else 0) >= MAX_DAILY_SUBMISSIONS:
        raise FeedbackError(f"Daily limit reached ({MAX_DAILY_SUBMISSIONS} submissions per day). Please try again tomorrow.")

    ref_code = f"FB-{now[:4]}-{secrets.token_hex(3).upper()}"
    sender_enc = encrypt_sender_ref(secret_key, employee_id=employee_id, user_id=user_id)

    storage.execute(
        """
        INSERT INTO anonymous_feedback (
            ref_code, category, message, status, hr_notes,
            sender_hash, sender_ref_enc, created_at, updated_at
        ) VALUES (?, ?, ?, 'new', '', ?, ?, ?, ?)
        """,
        (ref_code, clean_cat, clean_msg, sender_hash, sender_enc, now, now),
    )
    # Intentionally DO NOT write employee_id/username to audit_log to preserve anonymity.
    return ref_code


def list_feedback(
    storage: Storage,
    *,
    status: str | None = None,
    category: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List anonymous feedback for HR/Admin inbox. Never returns sender columns."""
    clauses: list[str] = []
    params: list[Any] = []
    if status and status in STATUS_LABELS:
        clauses.append("status = ?")
        params.append(status)
    if category and category in CATEGORY_LABELS:
        clauses.append("category = ?")
        params.append(category)

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    rows = storage.query(
        f"""
        SELECT id, ref_code, category, message, status, hr_notes, created_at, updated_at
        FROM anonymous_feedback
        {where}
        ORDER BY id DESC
        LIMIT ?
        """,
        tuple(params),
    )
    now_dt = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        age = _age_days(str(item.get("created_at") or ""), now_dt=now_dt)
        item["age_days"] = age
        item["can_delete"] = age >= DELETE_MIN_DAYS
        item["days_until_delete"] = max(0, DELETE_MIN_DAYS - age)
        items.append(item)
    return items


def _age_days(created_at: str, *, now_dt: datetime | None = None) -> int:
    """Return whole UTC days elapsed since ``created_at``."""
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now_dt or datetime.now(timezone.utc)
        return max(0, (ref - dt).days)
    except ValueError:
        return 0


def feedback_stats(storage: Storage) -> dict[str, int]:
    """Return counts by status so HR/Admin see unread/new vs reviewed/resolved totals."""
    rows = storage.query("SELECT status, COUNT(*) AS n FROM anonymous_feedback GROUP BY status")
    counts = {"total": 0, "new": 0, "in_review": 0, "resolved": 0}
    for r in rows:
        st = str(r["status"])
        n = int(r["n"])
        counts["total"] += n
        if st in counts:
            counts[st] = n
    return counts


def update_feedback(
    storage: Storage,
    feedback_id: int,
    *,
    status: str,
    hr_notes: str,
    actor: str,
) -> None:
    """Update status and internal HR/Admin notes; feedback always remains in inbox."""
    clean_status = (status or "").strip().lower()
    if clean_status not in STATUS_LABELS:
        raise FeedbackError("Invalid feedback status.")
    clean_notes = (hr_notes or "").strip()[:2000]

    existing = storage.query_one("SELECT id, ref_code, status FROM anonymous_feedback WHERE id = ?", (feedback_id,))
    if existing is None:
        raise FeedbackError("Feedback entry not found.")

    now = utcnow_iso()
    storage.execute(
        "UPDATE anonymous_feedback SET status = ?, hr_notes = ?, updated_at = ? WHERE id = ?",
        (clean_status, clean_notes, now, feedback_id),
    )
    storage.audit(
        actor=actor,
        action="feedback_updated",
        entity="anonymous_feedback",
        entity_id=feedback_id,
        detail=f"ref={existing['ref_code']} status={clean_status}",
    )


def delete_feedback(storage: Storage, feedback_id: int, *, actor: str) -> str:
    """Permanently delete a feedback entry only once it is at least 60 days old."""
    existing = storage.query_one(
        "SELECT id, ref_code, created_at FROM anonymous_feedback WHERE id = ?",
        (feedback_id,),
    )
    if existing is None:
        raise FeedbackError("Feedback entry not found.")
    age = _age_days(str(existing["created_at"] or ""))
    if age < DELETE_MIN_DAYS:
        remaining = DELETE_MIN_DAYS - age
        raise FeedbackError(
            f"Feedback can only be deleted after {DELETE_MIN_DAYS} days ({remaining} day(s) remaining)."
        )
    storage.execute("DELETE FROM anonymous_feedback WHERE id = ?", (feedback_id,))
    storage.audit(
        actor=actor,
        action="feedback_deleted",
        entity="anonymous_feedback",
        entity_id=feedback_id,
        detail=f"ref={existing['ref_code']} age_days={age}",
    )
    return str(existing["ref_code"])
