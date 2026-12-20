"""SHA-256 is stored only when the bytes match the file's MD5 and size."""

from __future__ import annotations

import hashlib
from decimal import Decimal

import pytest

from komptine.documents import create_document_file
from komptine.exceptions import StorageError, ValidationError
from komptine.file_sha256 import (
    _as_size,
    content_sha256,
    hash_null_document_files,
    store_file_sha256,
)

PAYLOAD = b"invoice-bytes"
MD5 = hashlib.md5(PAYLOAD).hexdigest()
SHA = hashlib.sha256(PAYLOAD).hexdigest()


def test_content_sha256_checks_the_bytes_and_accepts_a_decimal_size():
    assert content_sha256(PAYLOAD, MD5, len(PAYLOAD)) == SHA
    assert content_sha256(bytearray(PAYLOAD), MD5, Decimal(len(PAYLOAD))) == SHA
    with pytest.raises(ValidationError, match="file_bytes_required"):
        content_sha256("invoice-bytes", MD5, len(PAYLOAD))
    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        content_sha256(PAYLOAD, MD5, len(PAYLOAD) - 1)
    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        content_sha256(PAYLOAD, "ab" * 16, len(PAYLOAD))
    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        _as_size(True)
    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        _as_size(Decimal("3.5"))


def test_create_document_file_records_sha256_and_rejects_a_mismatch(db_conn):
    create_document_file(db_conn, MD5, "invoice.pdf", "application/pdf", len(PAYLOAD), data=PAYLOAD)
    row = db_conn.execute("SELECT sha256 FROM document_files WHERE id = ?", (MD5,)).fetchone()
    assert row["sha256"] == SHA

    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        create_document_file(
            db_conn, "ab" * 16, "other.pdf", "application/pdf", len(PAYLOAD), data=PAYLOAD
        )
    count = db_conn.execute("SELECT COUNT(*) AS n FROM document_files").fetchone()["n"]
    assert count == 1


def test_create_without_bytes_leaves_sha256_null(db_conn):
    create_document_file(db_conn, MD5, "invoice.pdf", "application/pdf", len(PAYLOAD))
    row = db_conn.execute("SELECT sha256 FROM document_files WHERE id = ?", (MD5,)).fetchone()
    assert row["sha256"] is None


def test_store_does_not_replace_a_different_digest(db_conn):
    create_document_file(db_conn, MD5, "invoice.pdf", "application/pdf", len(PAYLOAD), data=PAYLOAD)
    assert store_file_sha256(db_conn, MD5, PAYLOAD) == SHA
    with pytest.raises(ValidationError, match="file_identity_mismatch"):
        store_file_sha256(db_conn, MD5, b"other-bytes-entirely")
    row = db_conn.execute("SELECT sha256 FROM document_files WHERE id = ?", (MD5,)).fetchone()
    assert row["sha256"] == SHA


def test_hash_null_skips_missing_and_mismatched_bytes(db_conn):
    bad = b"bad-bytes"
    bad_md5 = hashlib.md5(bad).hexdigest()
    missing = "cd" * 16
    create_document_file(db_conn, MD5, "good.pdf", "application/pdf", len(PAYLOAD))
    create_document_file(db_conn, bad_md5, "bad.pdf", "application/pdf", len(bad))
    create_document_file(db_conn, missing, "gone.pdf", "application/pdf", 4)

    def read_bytes(file_id: str) -> bytes:
        if file_id == MD5:
            return PAYLOAD
        if file_id == bad_md5:
            return b"not-the-stored-object"
        raise StorageError(f"File not found in storage: {file_id}")

    counts = hash_null_document_files(db_conn, read_bytes, limit=10)
    assert counts["hashed"] == 1
    assert counts["mismatch"] == 1
    assert counts["missing"] == 1
    assert counts["error"] == 0
    assert counts["written"] == [{"md5": MD5, "size": len(PAYLOAD), "sha256": SHA}]
    stored = {
        row["id"]: row["sha256"]
        for row in db_conn.execute("SELECT id, sha256 FROM document_files").fetchall()
    }
    assert stored[MD5] == SHA
    assert stored[bad_md5] is None
    assert stored[missing] is None

    again = hash_null_document_files(db_conn, read_bytes, limit=10)
    assert again["hashed"] == 0
    assert again["written"] == []
    assert again["mismatch"] == 1
    assert again["missing"] == 1


def test_hash_null_rejects_a_bad_limit(db_conn):
    with pytest.raises(ValidationError, match="invalid_limit"):
        hash_null_document_files(db_conn, lambda _file_id: PAYLOAD, limit=0)
    with pytest.raises(ValidationError, match="invalid_limit"):
        hash_null_document_files(db_conn, lambda _file_id: PAYLOAD, limit=201)
    with pytest.raises(ValidationError, match="invalid_limit"):
        hash_null_document_files(db_conn, lambda _file_id: PAYLOAD, limit=True)


def test_hash_null_counts_a_download_error_and_continues(db_conn):
    other = b"second-file"
    other_md5 = hashlib.md5(other).hexdigest()
    create_document_file(db_conn, MD5, "good.pdf", "application/pdf", len(PAYLOAD))
    create_document_file(db_conn, other_md5, "other.pdf", "application/pdf", len(other))

    def read_bytes(file_id: str) -> bytes:
        if file_id == MD5:
            raise StorageError("Failed to download file for document " + file_id)
        return other

    counts = hash_null_document_files(db_conn, read_bytes, limit=10)
    assert counts["error"] == 1
    assert counts["hashed"] == 1
    assert counts["written"][0]["md5"] == other_md5
