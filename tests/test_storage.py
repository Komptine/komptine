"""Tests for R2 document file storage and document_files table."""

from __future__ import annotations

from io import BytesIO
from unittest.mock import MagicMock

import pytest

from komptine.documents import (
    auto_link_file_to_document,
    create_document_file,
    delete_document_file,
    get_document,
    get_document_file,
    list_document_files,
    set_file_key,
)
from komptine.exceptions import StorageError, ValidationError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DOC_INSERT = (
    "INSERT INTO documents "
    "(id, composite_hash, document_type, supplier_or_customer, "
    "document_number, document_date, amount_excl_vat, vat_amount, "
    "amount_incl_vat, currency, source_file) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
DOC_VALS = (
    "doc1",
    "comp1",
    "purchase_invoice",
    "Acme",
    "INV-1",
    "2024-01-01",
    "100.00",
    "21.00",
    "121.00",
    "EUR",
    "invoice.pdf",
)


def _insert_doc(conn, doc_id="doc1", source_file="invoice.pdf"):
    vals = list(DOC_VALS)
    vals[0] = doc_id
    vals[-1] = source_file
    conn.execute(DOC_INSERT, tuple(vals))
    conn.commit()


# ---------------------------------------------------------------------------
# is_r2_configured
# ---------------------------------------------------------------------------


def test_is_r2_configured_all_set(monkeypatch):
    from komptine.storage import is_r2_configured

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "bucket")
    assert is_r2_configured() is True


def test_is_r2_configured_missing(monkeypatch):
    from komptine.storage import is_r2_configured

    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("R2_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("R2_BUCKET_NAME", raising=False)
    assert is_r2_configured() is False


def test_is_r2_configured_partial(monkeypatch):
    from komptine.storage import is_r2_configured

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.delenv("R2_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("R2_BUCKET_NAME", raising=False)
    assert is_r2_configured() is False


# ---------------------------------------------------------------------------
# R2 upload / download / delete (mocked boto3)
# ---------------------------------------------------------------------------


def test_upload_file_calls_put_object(monkeypatch):
    import komptine.storage as storage

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")

    mock_client = MagicMock()
    storage._client = mock_client

    try:
        key = storage.upload_file("doc123", b"pdf-content", "invoice.pdf", "application/pdf")
        assert key == "doc123"
        mock_client.put_object.assert_called_once_with(
            Bucket="test-bucket",
            Key="doc123",
            Body=b"pdf-content",
            ContentType="application/pdf",
            Metadata={"original_filename": "invoice.pdf"},
        )
    finally:
        storage._client = None


def test_upload_file_guesses_content_type(monkeypatch):
    import komptine.storage as storage

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")

    mock_client = MagicMock()
    storage._client = mock_client

    try:
        storage.upload_file("doc123", b"pdf-content", "invoice.pdf")
        call_kwargs = mock_client.put_object.call_args[1]
        assert call_kwargs["ContentType"] == "application/pdf"
    finally:
        storage._client = None


def test_upload_file_raises_storage_error(monkeypatch):
    import komptine.storage as storage

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")

    mock_client = MagicMock()
    mock_client.put_object.side_effect = Exception("network error")
    storage._client = mock_client

    try:
        with pytest.raises(StorageError, match="Failed to upload"):
            storage.upload_file("doc123", b"data", "file.pdf")
    finally:
        storage._client = None


def test_upload_file_not_configured(monkeypatch):
    import komptine.storage as storage

    monkeypatch.delenv("R2_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("R2_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.delenv("R2_BUCKET_NAME", raising=False)
    storage._client = None

    with pytest.raises(StorageError, match="not configured"):
        storage.upload_file("doc123", b"data", "file.pdf")


def test_download_file_returns_data(monkeypatch):
    import komptine.storage as storage

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")

    mock_client = MagicMock()
    mock_client.get_object.return_value = {
        "Body": BytesIO(b"file-content"),
        "ContentType": "application/pdf",
        "Metadata": {"original_filename": "invoice.pdf"},
    }
    storage._client = mock_client

    try:
        data, filename, content_type = storage.download_file("doc123")
        assert data == b"file-content"
        assert filename == "invoice.pdf"
        assert content_type == "application/pdf"
        mock_client.get_object.assert_called_once_with(Bucket="test-bucket", Key="doc123")
    finally:
        storage._client = None


def test_delete_file_calls_delete_object(monkeypatch):
    import komptine.storage as storage

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")

    mock_client = MagicMock()
    storage._client = mock_client

    try:
        storage.delete_file("doc123")
        mock_client.delete_object.assert_called_once_with(Bucket="test-bucket", Key="doc123")
    finally:
        storage._client = None


# ---------------------------------------------------------------------------
# document_files DB layer
# ---------------------------------------------------------------------------


def test_create_document_file_orphan(db_conn):
    create_document_file(db_conn, "hash1", "invoice.pdf", "application/pdf", 1024)
    df = get_document_file(db_conn, "hash1")
    assert df is not None
    assert df.filename == "invoice.pdf"
    assert df.file_size == 1024
    assert df.document_id is None


def test_create_document_file_linked(db_conn):
    _insert_doc(db_conn)
    create_document_file(db_conn, "doc1", "invoice.pdf", "application/pdf", 1024, "doc1")
    df = get_document_file(db_conn, "doc1")
    assert df.document_id == "doc1"
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == "doc1"


def test_list_document_files(db_conn):
    create_document_file(db_conn, "h1", "a.pdf", "application/pdf", 100)
    _insert_doc(db_conn, "doc1")
    create_document_file(db_conn, "doc1", "invoice.pdf", "application/pdf", 200, "doc1")

    all_files = list_document_files(db_conn)
    assert len(all_files) == 2

    unlinked = list_document_files(db_conn, unlinked_only=True)
    assert len(unlinked) == 1
    assert unlinked[0].id == "h1"


def test_delete_document_file_orphan(db_conn):
    create_document_file(db_conn, "h1", "a.pdf", "application/pdf", 100)
    doc_id = delete_document_file(db_conn, "h1", username="tester", reason="wrong upload")
    assert doc_id is None
    assert get_document_file(db_conn, "h1") is None


def test_delete_document_file_linked_clears_file_key(db_conn):
    _insert_doc(db_conn)
    create_document_file(db_conn, "doc1", "invoice.pdf", "application/pdf", 200, "doc1")
    doc_id = delete_document_file(db_conn, "doc1", username="tester", reason="wrong upload")
    assert doc_id == "doc1"
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == ""


def test_delete_document_file_not_found(db_conn):
    with pytest.raises(ValidationError, match="not found"):
        delete_document_file(db_conn, "nonexistent", username="tester", reason="wrong upload")


# ---------------------------------------------------------------------------
# auto_link_file_to_document
# ---------------------------------------------------------------------------


def test_auto_link_on_document_create(db_conn):
    """auto_link matches by hash: document_files.id must equal documents.id."""
    create_document_file(db_conn, "shared_hash", "invoice.pdf", "application/pdf", 1024)
    _insert_doc(db_conn, doc_id="shared_hash", source_file="invoice.pdf")
    auto_link_file_to_document(db_conn, "shared_hash")

    df = get_document_file(db_conn, "shared_hash")
    assert df.document_id == "shared_hash"
    doc = get_document(db_conn, "shared_hash")
    assert doc.file_key == "shared_hash"


def test_auto_link_no_matching_file(db_conn):
    _insert_doc(db_conn)
    auto_link_file_to_document(db_conn, "doc1")
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == ""


def test_auto_link_already_linked(db_conn):
    _insert_doc(db_conn)
    create_document_file(db_conn, "filehash1", "invoice.pdf", "application/pdf", 1024, "doc1")
    auto_link_file_to_document(db_conn, "doc1")
    df = get_document_file(db_conn, "filehash1")
    assert df.document_id == "doc1"


# ---------------------------------------------------------------------------
# set_file_key
# ---------------------------------------------------------------------------


def test_set_file_key(db_conn):
    _insert_doc(db_conn)
    set_file_key(db_conn, "doc1", "doc1")
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == "doc1"


def test_set_file_key_can_clear(db_conn):
    _insert_doc(db_conn)
    set_file_key(db_conn, "doc1", "doc1")
    set_file_key(db_conn, "doc1", "")
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == ""


def test_document_file_key_default_empty(db_conn):
    _insert_doc(db_conn)
    doc = get_document(db_conn, "doc1")
    assert doc.file_key == ""


def test_r2_clients_use_separate_prefixes(monkeypatch):
    import boto3

    from komptine import storage

    calls = []
    monkeypatch.setattr(boto3, "client", lambda *args, **kwargs: calls.append(kwargs) or object())
    for prefix in ("R2", "OTHER_R2"):
        for suffix in ("ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
            monkeypatch.setenv(f"{prefix}_{suffix}", f"{prefix}-{suffix}")
    storage._client = None
    try:
        assert storage._get_client() is storage._get_client()
        storage._new_r2_client("OTHER_R2")
        assert [(call["endpoint_url"], call["aws_access_key_id"]) for call in calls] == [
            ("R2-ENDPOINT_URL", "R2-ACCESS_KEY_ID"),
            ("OTHER_R2-ENDPOINT_URL", "OTHER_R2-ACCESS_KEY_ID"),
        ]
    finally:
        storage._client = None


def test_another_companys_settings_get_another_client(monkeypatch):
    """One process, two companies in turn: the first one's client never serves the second."""
    import komptine.storage as storage

    built = []

    def fake(prefix):
        built.append(object())
        return built[-1]

    monkeypatch.setattr(storage, "_new_r2_client", fake)
    monkeypatch.setattr(storage, "_client", None)
    monkeypatch.setattr(storage, "_built", None)
    for name in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
        monkeypatch.setenv(f"R2_{name}", "x")

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://alpha.r2.example")
    first = storage._get_client()
    assert storage._get_client() is first  # the same settings: the same client

    monkeypatch.setenv("R2_ENDPOINT_URL", "https://beta.r2.example")
    second = storage._get_client()
    assert second is not first
    assert len(built) == 2
