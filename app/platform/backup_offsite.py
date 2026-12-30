"""Encrypted SQLite online backups (whole platform or one tenant) and restore verification.

Format ``FKHR2`` (current): AES-256-GCM over 1 MiB chunks. Every chunk has its own nonce
(random 8-byte prefix + chunk counter) and authenticates its index and an end marker, so
chunks cannot be reordered, dropped or truncated without the restore failing.

The key comes from ``HRMS_BACKUP_KEY`` when set (recommended: keep it in a password
manager, separate from the server), otherwise it is derived from the platform secret
for the purpose "backup", never the session-signing key itself. ``FKHR1`` archives
written by older releases still restore.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from ..config import Settings
from .master_db import MasterStorage

logger = logging.getLogger("hrms.platform.backup")


_CHUNK_SIZE = 65536
_GCM_CHUNK = 1024 * 1024
_MAGIC_V2 = b"FKHR2"


def backup_key_v2(secret_key: str) -> bytes:
    """256-bit backup key: ``HRMS_BACKUP_KEY`` if set, else derived from the platform secret."""
    import os

    dedicated = (os.environ.get("HRMS_BACKUP_KEY") or "").strip()
    if dedicated:
        return hashlib.sha256(b"fakhri-hrms/backup-key:" + dedicated.encode("utf-8")).digest()
    raw = (secret_key or "").strip()
    if not raw:
        raise ValueError("secret_key (or HRMS_BACKUP_KEY) is required for encrypted backup/restore.")
    return hmac.new(raw.encode("utf-8"), b"fakhri-hrms/v2/backup", hashlib.sha256).digest()


def _restore_keys_v2(secret_key: str) -> list[bytes]:
    """Keys to try on restore: the current one, then the secret-derived key.

    Archives made before ``HRMS_BACKUP_KEY`` was set used the key derived from the
    secret, and must stay restorable after the dedicated key is introduced.
    """
    keys = [backup_key_v2(secret_key)]
    raw = (secret_key or "").strip()
    if raw:
        derived = hmac.new(raw.encode("utf-8"), b"fakhri-hrms/v2/backup", hashlib.sha256).digest()
        if derived not in keys:
            keys.append(derived)
    return keys


def _encrypt_file_v2(src: Path, dst: Path, key: bytes) -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aead = AESGCM(key)
    prefix = secrets.token_bytes(8)
    size = src.stat().st_size
    total = max(1, -(-size // _GCM_CHUNK))
    with src.open("rb") as fin, dst.open("wb") as fout:
        fout.write(_MAGIC_V2 + prefix)
        for idx in range(total):
            chunk = fin.read(_GCM_CHUNK)
            last = idx == total - 1
            aad = _MAGIC_V2 + idx.to_bytes(4, "big") + (b"\x01" if last else b"\x00")
            ct = aead.encrypt(prefix + idx.to_bytes(4, "big"), chunk, aad)
            fout.write(len(ct).to_bytes(4, "big") + ct)


def _decrypt_file_v2(src: Path, dst: Path, key: bytes) -> None:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    aead = AESGCM(key)
    with src.open("rb") as fin, dst.open("wb") as fout:
        if fin.read(5) != _MAGIC_V2:
            raise ValueError("Invalid encrypted backup header.")
        prefix = fin.read(8)
        idx = 0
        saw_last = False
        while True:
            head = fin.read(4)
            if not head:
                break
            if saw_last or len(head) != 4:
                raise ValueError("Backup integrity verification failed.")
            ct = fin.read(int.from_bytes(head, "big"))
            nonce = prefix + idx.to_bytes(4, "big")
            for last_flag in (b"\x00", b"\x01"):
                try:
                    pt = aead.decrypt(nonce, ct, _MAGIC_V2 + idx.to_bytes(4, "big") + last_flag)
                except InvalidTag:
                    continue
                saw_last = last_flag == b"\x01"
                break
            else:
                raise ValueError("Backup integrity verification failed.")
            fout.write(pt)
            idx += 1
        if not saw_last:
            raise ValueError("Backup is truncated: integrity verification failed.")


def _backup_key(secret_key: str) -> bytes:
    raw_str = (secret_key or "").strip()
    if not raw_str:
        raise ValueError("secret_key is required for encrypted backup/restore.")
    return hashlib.sha256(b"backup:" + raw_str.encode("utf-8")).digest()


def _xor_stream(key: bytes, nonce: bytes, data: bytes, start_ctr: int) -> tuple[bytes, int]:
    """XOR ``data`` with deterministic HMAC-SHA256 keystream starting at ``start_ctr``."""
    out = bytearray(len(data))
    ctr = start_ctr
    offset = 0
    while offset < len(data):
        block = hmac.new(key, nonce + ctr.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(len(block), len(data) - offset)
        for i in range(take):
            out[offset + i] = data[offset + i] ^ block[i]
        offset += take
        ctr += 1
    return bytes(out), ctr


def create_encrypted_snapshot(data_dir: Path, out_file: Path, secret_key: str) -> dict[str, int]:
    """Safely snapshot ``master.db`` + all active tenant DBs & uploads, verify integrity, and stream-encrypt."""
    data_dir = Path(data_dir)
    out_file = Path(out_file)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    db_count = 0
    key = backup_key_v2(secret_key)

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
                    raw_uploads = t.get("uploads_dir")
                    u_src = Path(raw_uploads) if raw_uploads else (t_src.parent / "uploads")
                    if u_src.is_dir():
                        import shutil

                        u_dst = snap_root / "tenants" / t["slug"] / "uploads"
                        shutil.copytree(u_src, u_dst, dirs_exist_ok=True)
            finally:
                master.close()

        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(snap_root, arcname=".")

        _encrypt_file_v2(tar_path, out_file, key)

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
    """Verify, decrypt and extract a snapshot archive (``FKHR2``, or legacy ``FKHR1``)."""
    enc_path = Path(enc_file)
    with enc_path.open("rb") as probe:
        magic = probe.read(5)
    if magic == _MAGIC_V2:
        target_dir = Path(target_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            last_error: Exception | None = None
            for key in _restore_keys_v2(secret_key):
                try:
                    _decrypt_file_v2(enc_path, tmp_path, key)
                    last_error = None
                    break
                except ValueError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
            with tarfile.open(tmp_path, "r:gz") as tf:
                tf.extractall(target_dir, filter="data")
        finally:
            tmp_path.unlink(missing_ok=True)
        return
    size = enc_path.stat().st_size
    if size < 53:
        raise ValueError("Invalid encrypted backup header.")
    key = _backup_key(secret_key)
    ct_len = size - 53

    with enc_path.open("rb") as f:
        magic = f.read(5)
        if magic != b"FKHR1":
            raise ValueError("Invalid encrypted backup header.")
        nonce = f.read(16)
        mac = hmac.new(key, nonce, hashlib.sha256)
        remaining = ct_len
        while remaining > 0:
            chunk = f.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                break
            mac.update(chunk)
            remaining -= len(chunk)
        tag = f.read(32)
        if len(tag) != 32 or not hmac.compare_digest(tag, mac.digest()):
            raise ValueError("Backup integrity/HMAC verification failed.")

    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        ctr = 0
        with enc_path.open("rb") as src_f, tmp_path.open("wb") as dst_f:
            src_f.seek(21)
            remaining = ct_len
            while remaining > 0:
                chunk = src_f.read(min(_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                pt_chunk, ctr = _xor_stream(key, nonce, chunk, ctr)
                dst_f.write(pt_chunk)
                remaining -= len(chunk)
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


def create_tenant_snapshot(tenant: dict[str, Any], out_file: Path, secret_key: str) -> dict[str, int]:
    """One organisation only (database + uploads), so it can be restored on its own."""
    import shutil

    out_file = Path(out_file)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "snap"
        root.mkdir()
        t_src = Path(tenant["db_path"])
        if t_src.exists():
            _safe_sqlite_copy(t_src, root / "hrms.db")
        raw_uploads = tenant.get("uploads_dir")
        u_src = Path(raw_uploads) if raw_uploads else (t_src.parent / "uploads")
        if u_src.is_dir():
            shutil.copytree(u_src, root / "uploads", dirs_exist_ok=True)
        tar_path = Path(tmp) / "tenant.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            tf.add(root, arcname=".")
        _encrypt_file_v2(tar_path, out_file, backup_key_v2(secret_key))
    return {"encrypted_bytes": out_file.stat().st_size}


def run_tenant_backups(data_dir: Path, secret_key: str, *, keep: int = 7) -> dict[str, Any]:
    """Back up ``master.db`` and every live tenant into separate dated archives.

    Layout: ``backups/<YYYYmmdd-HHMM>/master.fkhr`` and ``.../tenants/<slug>.fkhr``.
    Only the newest ``keep`` runs are kept. Intended to run as a background job.
    """
    import shutil
    from datetime import datetime, timezone

    data_dir = Path(data_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    run_dir = data_dir / "backups" / "runs" / stamp
    (run_dir / "tenants").mkdir(parents=True, exist_ok=True)
    key = backup_key_v2(secret_key)
    done: list[str] = []
    failed: list[str] = []
    master_src = data_dir / "master.db"
    if master_src.exists():
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "master.db"
            _safe_sqlite_copy(master_src, copy)
            _encrypt_file_v2(copy, run_dir / "master.fkhr", key)
        master = MasterStorage(master_src)
        try:
            tenants = master.query("SELECT * FROM tenants WHERE archived_at IS NULL ORDER BY id")
        finally:
            master.close()
        for t in tenants:
            try:
                create_tenant_snapshot(t, run_dir / "tenants" / f"{t['slug']}.fkhr", secret_key)
                done.append(t["slug"])
            except Exception:  # pragma: no cover - one bad tenant must not stop the rest
                failed.append(t["slug"])
    runs = sorted(p for p in (data_dir / "backups" / "runs").iterdir() if p.is_dir())
    for old in runs[:-max(1, keep)]:
        shutil.rmtree(old, ignore_errors=True)
    return {"run": stamp, "tenants": len(done), "failed": failed, "path": str(run_dir)}


def restore_tenant_snapshot(enc_file: Path, target_dir: Path, secret_key: str) -> None:
    """Restore one tenant archive into ``target_dir`` (``hrms.db`` + ``uploads/``)."""
    restore_encrypted_snapshot(enc_file, target_dir, secret_key)


def verify_tenant_snapshot(enc_file: Path, secret_key: str) -> None:
    """Restore one archive into a scratch folder and check its database: proof that the backup works."""
    with tempfile.TemporaryDirectory() as tmp:
        restore_tenant_snapshot(enc_file, Path(tmp), secret_key)
        database = Path(tmp) / "hrms.db"
        if not database.is_file():
            raise RuntimeError(f"{enc_file.name} holds no database")
        conn = sqlite3.connect(str(database))
        try:
            if conn.execute("PRAGMA integrity_check;").fetchone()[0] != "ok":
                raise RuntimeError(f"{enc_file.name} is damaged")
            conn.execute("SELECT COUNT(*) FROM employees").fetchone()
        finally:
            conn.close()


def _folder_bytes(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() else 0


def run_daily_backup(master: MasterStorage, settings: Any) -> dict[str, Any]:
    """Back up everything, copy it off this disk, and test-restore one workspace (a different one each day).

    Refuses to start when the disk is short of space: a full disk would stop the live databases.
    """
    import shutil
    from datetime import datetime, timezone

    data_dir = Path(settings.data_dir)
    secret = settings.secret_key or settings.load_or_create_secret()
    try:
        live = _folder_bytes(data_dir / "tenants") + _folder_bytes(data_dir / "uploads")
        free = shutil.disk_usage(data_dir).free
        if free < 2 * live + 500 * 1024 * 1024:
            raise RuntimeError(f"not enough disk space ({free // 1048576} MB free)")
        result = run_tenant_backups(data_dir, secret)
        run_dir = Path(result["path"])
        archives = sorted((run_dir / "tenants").glob("*.fkhr"))
        if archives:
            pick = archives[datetime.now(timezone.utc).toordinal() % len(archives)]
            verify_tenant_snapshot(pick, secret)
            result["restore_tested"] = pick.stem
        if settings.backup_copy_dir:
            target = Path(settings.backup_copy_dir)
            if not target.is_dir():
                raise RuntimeError("HRMS_BACKUP_COPY_DIR is not available")
            shutil.copytree(run_dir, target / run_dir.name, dirs_exist_ok=True)
            copies = sorted(p for p in target.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}-\d{4}", p.name))
            for old in copies[:-30]:
                shutil.rmtree(old, ignore_errors=True)
            result["copied"] = True
        if result["failed"]:
            raise RuntimeError("not backed up: " + ", ".join(result["failed"]))
    except Exception as exc:
        logger.exception("daily backup failed")
        master.log_audit("system", "DAILY_BACKUP_FAILED", details={"error": str(exc)[:300]})
        return {"ok": False, "error": str(exc)}
    master.log_audit("system", "DAILY_BACKUP", details={k: v for k, v in result.items() if k != "path"})
    return {"ok": True, **result}
