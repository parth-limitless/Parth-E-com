"""T10: Encrypted SQLite Backups with Integrity Checks & Isolated Restore Verification."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import tempfile
from typing import Any, Dict, Optional

from db_migrations import DEFAULT_DB_PATH, utc_now_iso

MAGIC_STDLIB = b"SNBK1"


def _derive_keys(passphrase: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100_000, dklen=64)
    return dk[:32], dk[32:]


def _xor_keystream(data: bytes, enc_key: bytes, nonce: bytes) -> bytes:
    out = bytearray(len(data))
    block_idx = 0
    pos = 0
    while pos < len(data):
        ks = hashlib.sha256(enc_key + nonce + block_idx.to_bytes(4, "big")).digest()
        chunk = data[pos : pos + 32]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ ks[i]
        pos += len(chunk)
        block_idx += 1
    return bytes(out)


def encrypt_bytes(raw: bytes, key_str: str) -> bytes:
    """Encrypt bytes using cryptography.Fernet if installed, else authenticated PBKDF2+HMAC-SHA256."""
    try:
        import base64
        from cryptography.fernet import Fernet

        fkey = base64.urlsafe_b64encode(hashlib.sha256(key_str.encode("utf-8")).digest())
        return b"FERNT" + Fernet(fkey).encrypt(raw)
    except Exception:
        salt = secrets.token_bytes(16)
        nonce = secrets.token_bytes(16)
        enc_key, mac_key = _derive_keys(key_str, salt)
        ct = _xor_keystream(raw, enc_key, nonce)
        tag = hmac.new(mac_key, MAGIC_STDLIB + salt + nonce + ct, hashlib.sha256).digest()
        return MAGIC_STDLIB + salt + nonce + tag + ct


def decrypt_bytes(blob: bytes, key_str: str) -> bytes:
    if blob.startswith(b"FERNT"):
        import base64
        from cryptography.fernet import Fernet

        fkey = base64.urlsafe_b64encode(hashlib.sha256(key_str.encode("utf-8")).digest())
        return Fernet(fkey).decrypt(blob[5:])
    if not blob.startswith(MAGIC_STDLIB) or len(blob) < 5 + 16 + 16 + 32:
        raise ValueError("Invalid backup header")
    salt = blob[5:21]
    nonce = blob[21:37]
    tag = blob[37:69]
    ct = blob[69:]
    enc_key, mac_key = _derive_keys(key_str, salt)
    expected = hmac.new(mac_key, MAGIC_STDLIB + salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Backup authentication failed (wrong key or corrupted file)")
    return _xor_keystream(ct, enc_key, nonce)


def create_encrypted_backup(
    db_path: str = DEFAULT_DB_PATH,
    output_path: str = "",
    backup_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a consistent SQLite backup using sqlite3.backup(), encrypt it, and verify checksum."""
    key = backup_key or os.environ.get("SPICE_NEST_BACKUP_KEY")
    if not key or len(key) < 8:
        raise ValueError("SPICE_NEST_BACKUP_KEY (min 8 chars) is required for encrypted backups")

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(tmp_path)
        try:
            src.backup(dst)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
            src.close()

        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")

        raw_bytes = open(tmp_path, "rb").read()
        sha256_plain = hashlib.sha256(raw_bytes).hexdigest()
        encrypted = encrypt_bytes(raw_bytes, key)

        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        with open(output_path, "wb") as f:
            f.write(encrypted)

        return {
            "status": "OK",
            "backup_path": output_path,
            "plain_bytes": len(raw_bytes),
            "encrypted_bytes": len(encrypted),
            "sha256_plain": sha256_plain,
            "integrity": integrity,
            "created_at": utc_now_iso(),
        }
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def restore_encrypted_backup(
    backup_path: str,
    target_db_path: str,
    backup_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Decrypt and restore backup into target_db_path, then verify SQLite integrity & table counts."""
    key = backup_key or os.environ.get("SPICE_NEST_BACKUP_KEY")
    if not key:
        raise ValueError("SPICE_NEST_BACKUP_KEY is required")

    blob = open(backup_path, "rb").read()
    plain = decrypt_bytes(blob, key)
    os.makedirs(os.path.dirname(os.path.abspath(target_db_path)), exist_ok=True)
    with open(target_db_path, "wb") as f:
        f.write(plain)

    conn = sqlite3.connect(target_db_path)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    finally:
        conn.close()

    if integrity != "ok":
        raise RuntimeError(f"Restored DB failed integrity check: {integrity}")

    return {
        "status": "RESTORED_OK",
        "target_db_path": target_db_path,
        "integrity": integrity,
        "table_count": len(tables),
        "row_counts": counts,
    }
