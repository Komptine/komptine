"""SHA-256 of a stored document file, checked against its MD5 and size.

The digest is the hash of the object bytes. A missing object or a byte
mismatch stays null. This module does not apply migrations and does not
write the file to disk.
"""

from __future__ import annotations

import hashlib
import logging
from decimal import Decimal

from komptine.exceptions import StorageError, ValidationError

logger = logging.getLogger("komptine.file_sha256")

_MAX_BATCH = 200


def _as_size(value: object) -> int:
    """Return a byte length. Booleans and fractional numbers are not lengths."""
    if isinstance(value, bool) or value is None:
        raise ValidationError("file_identity_mismatch")
    if isinstance(value, int):
        return value
    # libsql can return a Decimal for an INTEGER column.
    if isinstance(value, Decimal) and value == int(value) and int(value) >= 0:
        return int(value)
    raise ValidationError("file_identity_mismatch")


def content_sha256(data: bytes, md5: str, size: int) -> str:
    """SHA-256 of stored bytes that are exactly this MD5 and this size."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValidationError("file_bytes_required")
    raw = bytes(data)
    if len(raw) != _as_size(size):
        raise ValidationError("file_identity_mismatch")
    if not isinstance(md5, str) or hashlib.md5(raw).hexdigest() != md5:
        raise ValidationError("file_identity_mismatch")
    return hashlib.sha256(raw).hexdigest()


def store_file_sha256(conn, file_id: str, data: bytes) -> str:
    """Store the SHA-256 of an existing document file after checking its bytes.

    An existing different digest is left unchanged and raised. The same digest
    is returned as-is.
    """
    if not isinstance(file_id, str) or file_id.strip() == "":
        raise ValidationError("invalid_md5")
    row = conn.execute(
        "SELECT id, file_size, sha256 FROM document_files WHERE id = ?",
        (file_id,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"File {file_id} not found")
    digest = content_sha256(data, row["id"], _as_size(row["file_size"]))
    current = row["sha256"]
    if isinstance(current, str) and current != "":
        if current != digest:
            raise ValidationError("file_identity_mismatch")
        return digest
    cursor = conn.execute(
        "UPDATE document_files SET sha256 = ? WHERE id = ? AND sha256 IS NULL",
        (digest, row["id"]),
    )
    if getattr(cursor, "rowcount", None) == 1:
        return digest
    fresh = conn.execute(
        "SELECT sha256 FROM document_files WHERE id = ?",
        (row["id"],),
    ).fetchone()
    if fresh is not None and fresh["sha256"] == digest:
        return digest
    raise ValidationError("file_identity_mismatch")


def hash_null_document_files(conn, read_bytes, limit: int = 50) -> dict:
    """Hash up to ``limit`` document files whose SHA-256 is still null.

    ``read_bytes(md5)`` returns the stored object. A missing object or a byte
    mismatch is counted and that row stays null. Nothing is invented. Each
    stored digest is committed on its own.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_BATCH:
        raise ValidationError("invalid_limit")
    rows = conn.execute(
        "SELECT id, file_size FROM document_files WHERE sha256 IS NULL ORDER BY id LIMIT ?",
        (limit,),
    ).fetchall()
    counts = {"hashed": 0, "missing": 0, "mismatch": 0, "error": 0, "written": []}
    for row in rows:
        file_id = row["id"]
        try:
            data = read_bytes(file_id)
        except StorageError as exc:
            kind = "missing" if "not found in storage" in str(exc) else "error"
            counts[kind] += 1
            logger.warning("sha256 skip %s %s", file_id, kind)
            continue
        except Exception:
            counts["error"] += 1
            logger.warning("sha256 skip %s error", file_id)
            continue
        try:
            digest = store_file_sha256(conn, file_id, data)
            conn.commit()
        except ValidationError:
            counts["mismatch"] += 1
            logger.warning("sha256 skip %s mismatch", file_id)
            continue
        counts["hashed"] += 1
        counts["written"].append(
            {"md5": file_id, "size": _as_size(row["file_size"]), "sha256": digest}
        )
    return counts
