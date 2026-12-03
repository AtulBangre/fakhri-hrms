"""Encrypted SQLite online backup & restore verification for Supabase Storage DR."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from ..config import Settings
from .master_db import MasterStorage


def _backup_key(secret_key: str) -> bytes:
    raw = (secret_key or "dev-backup-key").encode("utf-8")
    return hashlib.sha256(b"backup:" + raw).digest()


def create_encrypted_snapshot(data_dir: Path, out_file: Path, secret_key: str) -> dict[str, int]:
    """Safely snapshot ``master.db`` + all active tenant DBs, verify integrity, and encrypt."""
    data_dir = Path(data_dir)
    out_file = Path(out_file)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    db_count = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        tar_path = tmp_dir / "snapshot.tar.gz"
        master_src = data_dir / "master.db"
        snap_root = tmp_dir / "snap"
        snap_root.mkdir()

        if master_src.exists():
            dst = snap_root / "master.db"
            _safe_sqlite_copy(master_src, dst)
            db_count += 1
            master = MasterStorage(master_src)
            try:
                for t in master.query("SELECT * FROM tenants ORDER BY is_primary DESC, id ASC"):
                    t_src = Path(t["db_path"])
                    if t_src.exists():
                        t_dst = snap_root / "tenants" / t["slug"] / "hrms.db"
                        _safe_sqlite_copy(t_src, t_dst)
                        db_count += 1
            finally:
                master.close()

        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(snap_root, arcname=".")

        plaintext = tar_path.read_bytes()
        key = _backup_key(secret_key)
        nonce = secrets.token_bytes(16)
        stream = _keystream(key, nonce, len(plaintext))
        ct = bytes(a ^ b for a, b in zip(plaintext, stream))
        tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        out_file.write_bytes(b"FKHR1" + nonce + ct + tag)

    return {"databases_backed_up": db_count, "encrypted_bytes": out_file.stat().st_size}


def upload_snapshot_to_supabase(
    enc_file: Path,
    *,
    supabase_url: str,
    service_role_key: str,
    bucket: str = "hrms-backups",
    object_name: str | None = None,
) -> dict[str, Any]:
    """Upload an encrypted ``.fkhr`` snapshot to a private Supabase Storage bucket."""
    import httpx

    if not supabase_url or not service_role_key:
        raise ValueError("Supabase URL and service_role key are required for off-site upload.")
    name = object_name or Path(enc_file).name
    url = f"{supabase_url.rstrip('/')}/storage/v1/object/{bucket}/{name}"
    res = httpx.post(
        url,
        headers={
            "Authorization": f"Bearer {service_role_key}",
            "apikey": service_role_key,
            "Content-Type": "application/octet-stream",
            "x-upsert": "true",
        },
        content=Path(enc_file).read_bytes(),
        timeout=60.0,
    )
    res.raise_for_status()
    return {"ok": True, "bucket": bucket, "object": name, "status_code": res.status_code}


def restore_encrypted_snapshot(enc_file: Path, target_dir: Path, secret_key: str) -> None:
    """Decrypt and extract a snapshot archive, verifying HMAC authentication."""
    blob = Path(enc_file).read_bytes()
    if not blob.startswith(b"FKHR1") or len(blob) < 53:
        raise ValueError("Invalid encrypted backup header.")
    nonce, ct, tag = blob[5:21], blob[21:-32], blob[-32:]
    key = _backup_key(secret_key)
    expected = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Backup integrity/HMAC verification failed.")
    pt = bytes(a ^ b for a, b in zip(ct, _keystream(key, nonce, len(ct))))
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
        tmp.write(pt)
        tmp_path = Path(tmp.name)
    try:
        with tarfile.open(tmp_path, "r:gz") as tf:
            tf.extractall(target_dir, filter="data")
    finally:
        tmp_path.unlink(missing_ok=True)


def _safe_sqlite_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    s_conn = sqlite3.connect(str(src))
    d_conn = sqlite3.connect(str(dst))
    try:
        s_conn.backup(d_conn)
        chk = d_conn.execute("PRAGMA integrity_check;").fetchone()
        if not chk or chk[0] != "ok":
            raise RuntimeError(f"Backup integrity failed for {src}")
    finally:
        d_conn.close()
        s_conn.close()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    ctr = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + ctr.to_bytes(4, "big"), hashlib.sha256).digest())
        ctr += 1
    return bytes(out[:length])
