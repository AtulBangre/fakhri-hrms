"""Safe handling of uploaded files.

Three rules, because uploads are the classic way into a server:

1. **Never trust the filename.** The stored name is a random hex string plus a
   whitelisted extension; the original name is kept only as a display label.
2. **Sniff the bytes.** The declared content type is ignored; the magic number
   decides whether a file is a PDF, JPEG, PNG or WebP.
3. **Cap the size** before writing anything, and keep everything under
   ``data/uploads/<kind>/`` — no user-controlled path ever reaches ``open()``.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from pathlib import Path

from .config import Settings

#: Allowed types by magic number → (mime, extension)
ALLOWED = {
    "pdf": (b"%PDF-", "application/pdf", ".pdf"),
    "jpeg": (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    "png": (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    "webp": (b"RIFF", "image/webp", ".webp"),
}

MAX_BYTES = 8 * 1024 * 1024  # 8 MB


class UploadError(ValueError):
    """Rejected upload (too big, wrong type, empty)."""


@dataclass(slots=True)
class StoredFile:
    stored_name: str
    filename: str
    mime: str
    size: int
    sha256: str


def enforce_storage_quota(settings: Settings, tenant: dict | None, extra_bytes: int = 0) -> None:
    """Enforce ``plan.max_storage_mb`` across tenant DB + uploads in SaaS mode."""
    if not getattr(settings, "saas_mode", False) or not tenant or tenant.get("is_primary"):
        return
    cap_mb = int(tenant.get("max_storage_mb") or 512)
    cap_bytes = cap_mb * 1024 * 1024
    used = storage_used_bytes(settings)
    if used + extra_bytes > cap_bytes:
        raise UploadError(f"Organization storage quota ({cap_mb} MB) reached. Upgrade plan for more space.")
    _bump_storage_used(settings, extra_bytes)


#: The full disk walk runs at most this often per organisation; uploads in between add to it.
STORAGE_RECOUNT_SECONDS = 3600


def storage_used_bytes(settings: Settings) -> int:
    """Bytes used by the organisation's folder (database + uploads), from a cached running total.

    Walking every file on each upload made uploads slower as a tenant grew. The total is
    recounted at most hourly and kept in the shared store between recounts.
    """
    from .shared_state import store

    key = f"storage_used:{Path(settings.data_dir).resolve()}"
    cached = store().get(key)
    if cached is not None:
        return int(cached)
    root = Path(settings.data_dir)
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) if root.exists() else 0
    store().put(key, used, STORAGE_RECOUNT_SECONDS)
    return used


def _bump_storage_used(settings: Settings, extra_bytes: int) -> None:
    if extra_bytes <= 0:
        return
    from .shared_state import store

    key = f"storage_used:{Path(settings.data_dir).resolve()}"
    cached = store().get(key)
    if cached is not None:
        store().put(key, int(cached) + int(extra_bytes), STORAGE_RECOUNT_SECONDS)


def read_capped(fileobj, limit: int = MAX_BYTES, chunk: int = 256 * 1024) -> bytes:
    """Read an upload in chunks and stop as soon as it passes ``limit`` (SEC-06).

    Reading the whole body first and checking afterwards lets one request fill
    the server's memory; this never holds more than ``limit + chunk`` bytes.
    """
    parts: list[bytes] = []
    total = 0
    while True:
        piece = fileobj.read(chunk)
        if not piece:
            break
        total += len(piece)
        if total > limit:
            raise UploadError(f"The file is too large; the limit is {limit / 1_048_576:.0f} MB.")
        parts.append(piece)
    return b"".join(parts)


def sniff(data: bytes) -> tuple[str, str] | None:
    """Return ``(mime, extension)`` for an allowed payload, else None."""
    if not data:
        return None
    for _key, (magic, mime, extension) in ALLOWED.items():
        if data.startswith(magic):
            if magic == b"RIFF" and not data[8:12] == b"WEBP":
                continue
            return mime, extension
    return None


def upload_dir(settings: Settings, kind: str) -> Path:
    """``data/uploads/<kind>/`` — ``kind`` is a fixed word chosen by our code."""
    if kind not in ("documents", "receipts", "selfies", "proofs", "avatars", "punches", "face_requests", "leave", "branding", "letters"):
        raise ValueError("unknown upload kind")
    path = Path(settings.data_dir) / "uploads" / kind
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_upload(settings: Settings, kind: str, data: bytes, *, original_name: str | None = None) -> StoredFile:
    """Validate and write one file. Raises :class:`UploadError`."""
    if not data:
        raise UploadError("The file is empty.")
    if len(data) > MAX_BYTES:
        raise UploadError(f"The file is too large ({len(data) / 1_048_576:.1f} MB); the limit is 8 MB.")

    detected = sniff(data)
    if detected is None:
        raise UploadError("Only PDF, JPEG, PNG or WebP files are accepted.")

    mime, extension = detected
    stored_name = secrets.token_hex(16) + extension
    target = upload_dir(settings, kind) / stored_name
    target.write_bytes(data)

    clean = (original_name or f"file{extension}").strip()
    clean = clean.replace("/", "_").replace("\\", "_")[:120] or f"file{extension}"
    return StoredFile(
        stored_name=stored_name,
        filename=clean,
        mime=mime,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def path_for(settings: Settings, kind: str, stored_name: str) -> Path:
    """Resolve a stored file, refusing anything that is not a plain filename."""
    if not stored_name or "/" in stored_name or "\\" in stored_name or stored_name.startswith("."):
        raise UploadError("Invalid file reference.")
    path = upload_dir(settings, kind) / stored_name
    if not path.exists():
        raise UploadError("That file is no longer on the server.")
    return path


def delete_file(settings: Settings, kind: str, stored_name: str | None) -> None:
    if not stored_name:
        return
    try:
        path_for(settings, kind, stored_name).unlink()
    except (UploadError, OSError):
        pass


def human_size(size: int | None) -> str:
    if not size:
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1_048_576:.1f} MB"
