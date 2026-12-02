"""Firebase Cloud Messaging (HTTP v1) for native Android & iOS Capacitor apps.

Supports high-priority data-only messages on Android (triggering lock-screen
Text-to-Speech voice alerts even when the app is closed) and APNs sound clips
on iOS, while automatically pruning unregistered/stale device tokens.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .db import Storage, utcnow_iso

logger = logging.getLogger("hrms.fcm")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
MAX_DEVICES_PER_USER = 8

_cred_lock = threading.Lock()
_cached_creds: Any = None
_cached_project_id: str | None = None
_cached_path: str | None = None


class TokenGone(Exception):
    """The device token is no longer valid (app uninstalled or rotated)."""


def _credentials_path(settings: Settings) -> Path | None:
    raw = (getattr(settings, "firebase_credentials_path", "") or "").strip()
    if raw:
        p = Path(raw)
        if p.is_file():
            return p
    fallback = Path(settings.data_dir) / "firebase-service-account.json"
    return fallback if fallback.is_file() else None


def is_configured(settings: Settings) -> bool:
    return _credentials_path(settings) is not None


def _access_token(settings: Settings) -> tuple[str, str] | None:
    """Return (project_id, bearer_token) or None if Firebase is not configured."""
    global _cached_creds, _cached_project_id, _cached_path
    path = _credentials_path(settings)
    if path is None:
        return None
    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2 import service_account
    except ImportError:
        logger.warning("google-auth not installed; native FCM push disabled")
        return None

    with _cred_lock:
        path_str = str(path)
        if _cached_creds is None or _cached_path != path_str:
            info = json.loads(path.read_text(encoding="utf-8"))
            _cached_project_id = info.get("project_id") or ""
            _cached_creds = service_account.Credentials.from_service_account_info(info, scopes=[FCM_SCOPE])
            _cached_path = path_str
        if not _cached_project_id:
            return None
        if not _cached_creds.valid:
            _cached_creds.refresh(GoogleAuthRequest())
        return _cached_project_id, str(_cached_creds.token)


def register_device(
    storage: Storage,
    user_id: int,
    *,
    platform: str,
    token: str,
    device_name: str = "",
    voice_enabled: bool = True,
) -> None:
    plat = (platform or "").strip().lower()
    if plat not in ("android", "ios"):
        raise ValueError("platform must be 'android' or 'ios'")
    tok = (token or "").strip()
    if not tok or len(tok) > 512:
        raise ValueError("invalid device token")
    now = utcnow_iso()
    name = (device_name or "").strip()[:120]
    storage.execute(
        """
        INSERT INTO mobile_devices (user_id, platform, token, device_name, voice_enabled, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(token) DO UPDATE SET
            user_id = excluded.user_id,
            platform = excluded.platform,
            device_name = CASE WHEN excluded.device_name != '' THEN excluded.device_name ELSE mobile_devices.device_name END,
            voice_enabled = excluded.voice_enabled,
            updated_at = excluded.updated_at
        """,
        (int(user_id), plat, tok, name, 1 if voice_enabled else 0, now, now),
    )
    # Keep only the newest MAX_DEVICES_PER_USER devices for this user.
    rows = storage.query(
        "SELECT id FROM mobile_devices WHERE user_id = ? ORDER BY updated_at DESC, id DESC",
        (int(user_id),),
    )
    if len(rows) > MAX_DEVICES_PER_USER:
        stale_ids = [r["id"] for r in rows[MAX_DEVICES_PER_USER:]]
        placeholders = ",".join("?" for _ in stale_ids)
        storage.execute(f"DELETE FROM mobile_devices WHERE id IN ({placeholders})", stale_ids)


def unregister_device(storage: Storage, token: str, user_id: int | None = None) -> None:
    tok = (token or "").strip()
    if not tok:
        return
    if user_id is not None:
        storage.execute("DELETE FROM mobile_devices WHERE token = ? AND user_id = ?", (tok, int(user_id)))
    else:
        storage.execute("DELETE FROM mobile_devices WHERE token = ?", (tok,))


def set_voice_preference(storage: Storage, user_id: int, enabled: bool) -> None:
    storage.execute(
        "UPDATE mobile_devices SET voice_enabled = ?, updated_at = ? WHERE user_id = ?",
        (1 if enabled else 0, utcnow_iso(), int(user_id)),
    )


def devices_for_user(storage: Storage, user_id: int) -> list[dict[str, Any]]:
    return storage.query(
        "SELECT id, user_id, platform, token, device_name, voice_enabled FROM mobile_devices WHERE user_id = ?",
        (int(user_id),),
    )


def sound_clip_for(category: str) -> str:
    cat = (category or "").lower()
    if cat == "attendance_check_in":
        return "checkin.caf"
    if cat == "attendance_check_out":
        return "checkout.caf"
    if "leave" in cat:
        return "leave_approved.caf"
    if "payslip" in cat or "payroll" in cat:
        return "payslip_ready.caf"
    return "alert.caf"


def build_message(
    device: dict[str, Any],
    *,
    notif_id: int,
    title: str,
    body: str,
    url: str,
    category: str,
    speak_text: str | None = None,
) -> dict[str, Any]:
    voice_on = bool(device.get("voice_enabled", 1))
    spoken = (speak_text or f"{title}. {body}".strip()).strip() if voice_on else ""
    data_payload = {
        "id": str(notif_id),
        "title": title[:160],
        "body": (body or "")[:500],
        "url": url or "/",
        "category": category or "system",
        "voice_enabled": "1" if voice_on else "0",
        "speak_text": spoken[:400],
    }
    if device.get("platform") == "ios":
        sound = sound_clip_for(category) if voice_on else "default"
        return {
            "message": {
                "token": device["token"],
                "notification": {"title": title[:160], "body": (body or "")[:500]},
                "apns": {
                    "headers": {"apns-priority": "10"},
                    "payload": {"aps": {"sound": sound, "mutable-content": 1}},
                },
                "data": data_payload,
            }
        }
    # Android: data-only high-priority message so HrmsMessagingService.onMessageReceived
    # always wakes up even when the app is killed or the screen is locked.
    return {
        "message": {
            "token": device["token"],
            "android": {"priority": "HIGH"},
            "data": data_payload,
        }
    }


def send_to_device(
    settings: Settings,
    device: dict[str, Any],
    *,
    notif_id: int,
    title: str,
    body: str,
    url: str,
    category: str,
    speak_text: str | None = None,
) -> None:
    auth = _access_token(settings)
    if auth is None:
        return
    project_id, bearer = auth
    endpoint = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
    payload = build_message(
        device,
        notif_id=notif_id,
        title=title,
        body=body,
        url=url,
        category=category,
        speak_text=speak_text,
    )
    resp = httpx.post(
        endpoint,
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
        json=payload,
        timeout=12.0,
    )
    if resp.status_code in (404, 410):
        raise TokenGone(f"FCM {resp.status_code}")
    if resp.status_code == 400 and "UNREGISTERED" in resp.text:
        raise TokenGone("FCM UNREGISTERED")
    if resp.status_code >= 400:
        raise RuntimeError(f"fcm {resp.status_code}: {resp.text[:200]}")
