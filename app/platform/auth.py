"""Isolated authentication and secret encryption for the Platform Owner Portal."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, status

from ..auth import is_token_revoked, verify_password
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
    password_stamp: str = ""


def _root_secret(settings: Settings) -> bytes:
    raw = (settings.secret_key or "").strip()
    if not raw:
        raw = settings.load_or_create_secret()
    return raw.encode("utf-8")


def derive_key(settings: Settings, purpose: str) -> bytes:
    """A separate 256-bit key per purpose (HMAC-based key derivation from the root secret).

    Leaking or misusing one derived key (say, a login-directory digest) reveals nothing
    about the keys that sign platform sessions or encrypt stored secrets.
    """
    return hmac.new(_root_secret(settings), f"fakhri-hrms/v2/{purpose}".encode("utf-8"), hashlib.sha256).digest()


def _signing_key(settings: Settings) -> bytes:
    return derive_key(settings, "platform-tokens")


def _password_stamp(settings: Settings, password_hash: str) -> str:
    """Changes with the password, so a password change ends every other session."""
    return hmac.new(_signing_key(settings), f"pv:{password_hash}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def sign_platform_session(settings: Settings, admin: dict[str, Any], ttl_hours: int = 12) -> str:
    now = int(time.time())
    payload = {
        "dom": _SESSION_DOMAIN,
        "id": int(admin["id"]),
        "email": admin["email"],
        "name": admin["full_name"],
        "csrf": secrets.token_urlsafe(16),
        "pv": _password_stamp(settings, admin["password_hash"]),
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
        password_stamp=str(data.get("pv") or ""),
    )


def get_platform_session(request: Request, settings: Settings) -> PlatformAdmin | None:
    """The signed-in platform admin: still active, same password, not signed out."""
    token = request.cookies.get(PLATFORM_COOKIE)
    admin = verify_platform_session(settings, token)
    if admin is None or is_token_revoked(token):
        return None
    master = getattr(request.app.state, "master_db", None)
    row = master.query_one(
        "SELECT is_active, password_hash FROM platform_admins WHERE id = ?", (admin.id,)
    ) if master is not None else None
    if row is None or not row["is_active"]:
        return None
    if not hmac.compare_digest(admin.password_stamp, _password_stamp(settings, row["password_hash"])):
        return None
    return admin


def authenticate_platform_admin(master: MasterStorage, email: str, password: str) -> dict[str, Any] | None:
    row = master.query_one(
        "SELECT * FROM platform_admins WHERE lower(email) = lower(?) AND is_active = 1",
        (email.strip(),),
    )
    if not row:
        verify_password(password, "0" * 64, "0" * 32)  # same time as a real check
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


def is_platform_login_locked(key: str, *, limit: int = 6, window_sec: int = 600) -> bool:
    """Shared across workers and restarts (see ``app.shared_state``)."""
    from ..shared_state import store

    return store().count(f"plat_login:{key}", window_sec) >= limit


def record_platform_login_failure(key: str, *, window_sec: int = 600) -> None:
    from ..shared_state import store

    store().hit(f"plat_login:{key}", window_sec)


def clear_platform_login_failures(key: str) -> None:
    from ..shared_state import store

    store().clear(f"plat_login:{key}")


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
    if consume:
        if not nonce:
            return None
        from ..shared_state import store

        # Single use across every worker process and restart.
        if not store().consume_once(f"nonce:{domain}:{nonce}", exp):
            return None
    return data


def create_mobile_handoff_token(
    settings: Settings,
    tenant_slug: str,
    user_id: int,
    *,
    session_version: int = 0,
    ttl_seconds: int = 60,
    otp_verified: bool = False,
    next_url: str = "",
) -> str:
    """Create a short-lived, single-use signed handoff token for mobile or central-login auto-login.

    ``sv`` pins the token to the user's current ``session_version``: a password change,
    deactivation or role change made in the next minute invalidates it.
    """
    payload: dict[str, Any] = {"slug": tenant_slug, "uid": int(user_id), "sv": int(session_version or 0)}
    if otp_verified:
        payload["ov"] = 1
    if next_url:
        payload["next"] = next_url
    return _sign_scoped_token(
        settings,
        _MOBILE_HANDOFF_DOMAIN,
        payload,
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


# ------------------------------------------------ Secrets encrypted at rest
def _legacy_enc_key(settings: Settings) -> bytes:
    """Key of the old home-made ``enc1:`` scheme, kept only so existing values still decrypt."""
    legacy_signing = hashlib.sha256(b"platform:" + _root_secret(settings)).digest()
    return hashlib.sha256(b"enc:" + legacy_signing).digest()


def encrypt_secret(settings: Settings, plaintext: str) -> str:
    """Encrypt a platform integration secret (e.g. Meta token) at rest in ``master.db``.

    AES-256-GCM (``cryptography``) with a key used for nothing else.
    """
    if not plaintext:
        return ""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = secrets.token_bytes(12)
    ct = AESGCM(derive_key(settings, "secrets-at-rest")).encrypt(nonce, plaintext.encode("utf-8"), b"enc2")
    return "enc2:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_secret(settings: Settings, token: str) -> str:
    if not token:
        return ""
    if token.startswith("enc2:"):
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            raw = base64.urlsafe_b64decode(token[5:].encode("ascii"))
            return AESGCM(derive_key(settings, "secrets-at-rest")).decrypt(raw[:12], raw[12:], b"enc2").decode("utf-8")
        except (binascii.Error, ValueError, InvalidTag) as exc:
            raise ValueError("Secret authentication tag mismatch.") from exc
    if not token.startswith("enc1:"):
        return token
    try:
        raw = base64.urlsafe_b64decode(token[5:].encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Malformed encrypted secret.") from exc
    if len(raw) < 32:
        raise ValueError("Corrupt encrypted secret.")
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    key = _legacy_enc_key(settings)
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
            from ..shared_state import store

            # A code is good once: a shoulder-surfed or phished code cannot be replayed.
            seen = hashlib.sha256(f"{secret_b32}:{counter + offset}".encode()).hexdigest()
            return store().consume_once(f"totp:{seen}", time.time() + 120)
    return False
