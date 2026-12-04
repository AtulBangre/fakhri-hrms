"""Isolated authentication and secret encryption for the Platform Owner Portal."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, status

from ..auth import verify_password
from ..config import Settings
from .master_db import MasterStorage, _now_iso

PLATFORM_COOKIE = "hrms_platform_session"
_SESSION_DOMAIN = "platform-admin-v1"
_SUPPORT_DOMAIN = "platform-support-v1"


@dataclass(slots=True)
class PlatformAdmin:
    id: int
    email: str
    full_name: str
    csrf: str
    exp: int = 0


def _signing_key(settings: Settings) -> bytes:
    raw = (settings.secret_key or "").strip()
    if not raw:
        raw = "dev-insecure-platform-key-change-me"
    return hashlib.sha256(f"platform:{raw}".encode("utf-8")).digest()


def sign_platform_session(settings: Settings, admin: dict[str, Any], ttl_hours: int = 12) -> str:
    now = int(time.time())
    payload = {
        "dom": _SESSION_DOMAIN,
        "id": int(admin["id"]),
        "email": admin["email"],
        "name": admin["full_name"],
        "csrf": secrets.token_urlsafe(16),
        "exp": now + ttl_hours * 3600,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    sig = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def verify_platform_session(settings: Settings, token: str | None) -> PlatformAdmin | None:
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    expected = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if data.get("dom") != _SESSION_DOMAIN:
        return None
    if int(data.get("exp", 0)) < int(time.time()):
        return None
    return PlatformAdmin(
        id=int(data["id"]),
        email=str(data["email"]),
        full_name=str(data.get("name", "Platform Owner")),
        csrf=str(data["csrf"]),
        exp=int(data["exp"]),
    )


def get_platform_session(request: Request, settings: Settings) -> PlatformAdmin | None:
    return verify_platform_session(settings, request.cookies.get(PLATFORM_COOKIE))


def authenticate_platform_admin(master: MasterStorage, email: str, password: str) -> dict[str, Any] | None:
    row = master.query_one(
        "SELECT * FROM platform_admins WHERE lower(email) = lower(?) AND is_active = 1",
        (email.strip(),),
    )
    if not row:
        return None
    if not verify_password(password, row["password_hash"], row["password_salt"]):
        return None
    master.execute("UPDATE platform_admins SET last_login_at = ? WHERE id = ?", (_now_iso(), row["id"]))
    return row


def verify_platform_csrf(admin: PlatformAdmin, token: str | None) -> None:
    if not token or not hmac.compare_digest(token, admin.csrf):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid platform CSRF token.")


# ------------------------------------------------ Support Impersonation Token
def create_support_token(settings: Settings, tenant_slug: str, admin_email: str, ttl_seconds: int = 900) -> str:
    payload = {
        "dom": _SUPPORT_DOMAIN,
        "slug": tenant_slug,
        "admin": admin_email,
        "nonce": secrets.token_hex(8),
        "exp": int(time.time()) + ttl_seconds,
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    sig = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


_USED_NONCES_LOCK = threading.Lock()
_USED_SUPPORT_NONCES: dict[str, int] = {}
_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}


def is_platform_login_locked(key: str, *, limit: int = 6, window_sec: int = 600) -> bool:
    now = time.monotonic()
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(key, []) if now - t < window_sec]
        _LOGIN_FAILS[key] = hits
        return len(hits) >= limit


def record_platform_login_failure(key: str, *, window_sec: int = 600) -> None:
    now = time.monotonic()
    with _LOGIN_FAIL_LOCK:
        hits = [t for t in _LOGIN_FAILS.get(key, []) if now - t < window_sec]
        hits.append(now)
        _LOGIN_FAILS[key] = hits


def clear_platform_login_failures(key: str) -> None:
    with _LOGIN_FAIL_LOCK:
        _LOGIN_FAILS.pop(key, None)


_MOBILE_HANDOFF_DOMAIN = "fakhri-mobile-handoff-v1"


def _sign_scoped_token(settings: Settings, domain: str, claims: dict[str, Any], ttl_seconds: int) -> str:
    payload_data = {
        **claims,
        "dom": domain,
        "exp": int(time.time()) + ttl_seconds,
        "nonce": secrets.token_urlsafe(12),
    }
    payload = json.dumps(payload_data, separators=(",", ":"), sort_keys=True).encode("utf-8")
    raw = base64.urlsafe_b64encode(payload).decode("ascii")
    sig = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _verify_scoped_token(
    settings: Settings,
    token: str | None,
    domain: str,
    expected_slug: str,
    *,
    consume: bool = True,
) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    expected = hmac.new(_signing_key(settings), raw.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if data.get("dom") != domain or data.get("slug") != expected_slug:
        return None
    now = int(time.time())
    exp = int(data.get("exp", 0))
    if exp < now:
        return None
    nonce = str(data.get("nonce") or "")
    if consume and nonce:
        with _USED_NONCES_LOCK:
            for k, v in list(_USED_SUPPORT_NONCES.items()):
                if v < now:
                    _USED_SUPPORT_NONCES.pop(k, None)
            if nonce in _USED_SUPPORT_NONCES:
                return None
            _USED_SUPPORT_NONCES[nonce] = exp
    return data


def create_mobile_handoff_token(
    settings: Settings,
    tenant_slug: str,
    user_id: int,
    *,
    ttl_seconds: int = 60,
) -> str:
    """Create a short-lived, single-use signed handoff token for mobile auto-login."""
    return _sign_scoped_token(
        settings,
        _MOBILE_HANDOFF_DOMAIN,
        {"slug": tenant_slug, "uid": int(user_id)},
        ttl_seconds,
    )


def verify_mobile_handoff_token(
    settings: Settings,
    token: str | None,
    expected_slug: str,
    *,
    consume: bool = True,
) -> dict[str, Any] | None:
    return _verify_scoped_token(
        settings, token, _MOBILE_HANDOFF_DOMAIN, expected_slug, consume=consume
    )


def verify_support_token(
    settings: Settings,
    token: str | None,
    expected_slug: str,
    *,
    consume: bool = True,
) -> dict[str, Any] | None:
    return _verify_scoped_token(
        settings, token, _SUPPORT_DOMAIN, expected_slug, consume=consume
    )


# ------------------------------------------- Stdlib Authenticated Encryption
def _derive_enc_key(settings: Settings) -> bytes:
    return hashlib.sha256(b"enc:" + _signing_key(settings)).digest()


def encrypt_secret(settings: Settings, plaintext: str) -> str:
    """Encrypt a platform integration secret (e.g. Meta token) at rest in ``master.db``."""
    if not plaintext:
        return ""
    key = _derive_enc_key(settings)
    nonce = secrets.token_bytes(16)
    pt_bytes = plaintext.encode("utf-8")
    stream = bytearray()
    counter = 0
    while len(stream) < len(pt_bytes):
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        stream.extend(block)
        counter += 1
    ct = bytes(a ^ b for a, b in zip(pt_bytes, stream[: len(pt_bytes)]))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    return "enc1:" + base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")


def decrypt_secret(settings: Settings, token: str) -> str:
    if not token:
        return ""
    if not token.startswith("enc1:"):
        return token
    try:
        raw = base64.urlsafe_b64decode(token[5:].encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Malformed encrypted secret.") from exc
    if len(raw) < 32:
        raise ValueError("Corrupt encrypted secret.")
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    key = _derive_enc_key(settings)
    expected_tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Secret authentication tag mismatch.")
    stream = bytearray()
    counter = 0
    while len(stream) < len(ct):
        block = hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        stream.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(ct, stream[: len(ct)])).decode("utf-8")


# ------------------------------------------- Stdlib RFC 6238 TOTP (2FA)
def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def verify_totp_code(secret_b32: str, code: str, *, window: int = 1) -> bool:
    """Verify a 6-digit RFC 6238 TOTP code (SHA1, 30s step)."""
    if not secret_b32 or not code or not code.strip().isdigit():
        return False
    padded = secret_b32.strip().upper() + "=" * ((8 - len(secret_b32.strip()) % 8) % 8)
    try:
        key = base64.b32decode(padded)
    except Exception:
        return False
    counter = int(time.time() // 30)
    target = code.strip()
    for offset in range(-window, window + 1):
        msg = (counter + offset).to_bytes(8, "big")
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        pos = digest[-1] & 0x0F
        val = int.from_bytes(digest[pos : pos + 4], "big") & 0x7FFFFFFF
        if hmac.compare_digest(f"{val % 1000000:06d}", target):
            return True
    return False
