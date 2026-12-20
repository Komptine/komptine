"""Tests for document parse attempt tracking."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import seed_accounts
from komptine.api import create_app
from komptine.documents import (
    get_parse_attempts,
    save_parse_attempt,
)
from tests.dbtemplate import apply_schema

# --- Fixtures ---


def _make_local_get_connection(db_file):
    """Return a get_connection replacement that opens a local SQLite file."""
    import sqlite3

    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


@pytest.fixture(autouse=True)
def _disable_auth(monkeypatch):
    """Disable auth for all tests."""
    monkeypatch.setenv("KOMPTINE_AUTH", "0")


@pytest.fixture
def seeded_app(tmp_path, monkeypatch):
    """App with seeded accounts and fiscal periods."""
    import sqlite3

    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA foreign_keys=ON")
    apply_schema(conn)

    csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
    seed_accounts(conn, csv_path)
    conn.close()

    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    return create_app()


@pytest.fixture
def client(seeded_app):
    """Provide a TestClient."""
    with TestClient(seeded_app) as c:
        yield c


SAMPLE_PARSED = {
    "document_type": "purchase_invoice",
    "supplier_or_customer": "Test Supplier SA",
    "document_number": "INV-001",
    "document_date": "2025-03-15",
    "due_date": "2025-04-15",
    "amount_excl_vat": "100.00",
    "vat_amount": "21.00",
    "amount_incl_vat": "121.00",
    "currency": "EUR",
    "description": "Test services",
    "supplier_country_code": "BE",
    "supplier_vat": "BE0123.456.789",
    "structured_comm": "+++123/4567/89002+++",
    "payment_reference": "BE12 3456 7890 1234",
    "vat_lines": [
        {
            "vat_rate": "0.21",
            "base_amount": "100.00",
            "vat_amount": "21.00",
            "vat_grid_code": "82",
        }
    ],
}


# --- Unit tests for save/get ---


class TestSaveParseAttempt:
    """Tests for save_parse_attempt and get_parse_attempts."""

    def test_save_and_retrieve(self, db_conn):
        """Saving a parse attempt persists all fields."""
        row_id = save_parse_attempt(db_conn, "abc123", SAMPLE_PARSED, source="parse")
        assert row_id is not None

        attempts = get_parse_attempts(db_conn, "abc123")
        assert len(attempts) == 1
        a = attempts[0]
        assert a.file_hash == "abc123"
        assert a.source == "parse"
        assert a.document_type == "purchase_invoice"
        assert a.supplier_or_customer == "Test Supplier SA"
        assert a.document_number == "INV-001"
        assert a.document_date == "2025-03-15"
        assert a.due_date == "2025-04-15"
        assert a.amount_excl_vat == "100.00"
        assert a.vat_amount == "21.00"
        assert a.amount_incl_vat == "121.00"
        assert a.currency == "EUR"
        assert a.description == "Test services"
        assert a.supplier_country_code == "BE"
        assert a.supplier_vat == "BE0123.456.789"
        assert a.structured_comm == "+++123/4567/89002+++"
        assert a.payment_reference == "BE12 3456 7890 1234"
        assert a.vat_lines == SAMPLE_PARSED["vat_lines"]
        assert a.parsed_at is not None

    def test_multiple_attempts_ordered_newest_first(self, db_conn):
        """Multiple attempts for the same file are returned newest first."""
        save_parse_attempt(db_conn, "abc123", SAMPLE_PARSED, source="parse")

        second_parsed = {**SAMPLE_PARSED, "supplier_or_customer": "Updated Name"}
        save_parse_attempt(db_conn, "abc123", second_parsed, source="reparse")

        attempts = get_parse_attempts(db_conn, "abc123")
        assert len(attempts) == 2
        assert attempts[0].supplier_or_customer == "Updated Name"
        assert attempts[0].source == "reparse"
        assert attempts[1].supplier_or_customer == "Test Supplier SA"
        assert attempts[1].source == "parse"

    def test_no_attempts_returns_empty(self, db_conn):
        """Querying a nonexistent file returns an empty list."""
        attempts = get_parse_attempts(db_conn, "nonexistent")
        assert attempts == []

    def test_null_vat_lines(self, db_conn):
        """A parse result with no vat_lines is stored as NULL."""
        parsed_no_vat = {**SAMPLE_PARSED}
        del parsed_no_vat["vat_lines"]
        save_parse_attempt(db_conn, "abc123", parsed_no_vat)

        attempts = get_parse_attempts(db_conn, "abc123")
        assert attempts[0].vat_lines is None

    def test_different_files_isolated(self, db_conn):
        """Attempts for different files are isolated."""
        save_parse_attempt(db_conn, "file_a", SAMPLE_PARSED)
        save_parse_attempt(db_conn, "file_b", SAMPLE_PARSED)

        assert len(get_parse_attempts(db_conn, "file_a")) == 1
        assert len(get_parse_attempts(db_conn, "file_b")) == 1


# --- API integration tests ---


def _insert_test_document(client, monkeypatch):
    """Insert a test document with file via the API, mocking R2 storage."""
    monkeypatch.setenv("R2_ENDPOINT_URL", "https://fake")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "fake")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fake")
    monkeypatch.setenv("R2_BUCKET_NAME", "fake")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")

    with patch("komptine.storage.upload_file", return_value="fakeid"):
        resp = client.post(
            "/documents",
            data={
                "document_type": "purchase_invoice",
                "supplier_or_customer": "Theta SA",
                "document_number": "INV-2025-001",
                "document_date": "2025-01-15",
                "amount_incl_vat": "121.00",
                "currency": "EUR",
                "vat_lines_json": json.dumps(
                    [
                        {
                            "vat_rate": "21",
                            "base_amount": "100.00",
                            "vat_amount": "21.00",
                            "vat_grid_code": "82",
                        }
                    ]
                ),
            },
            files={"file": ("invoice.pdf", b"%PDF-1.4 test content", "application/pdf")},
        )
    assert resp.status_code == 201, resp.json()
    return resp.json()["document_id"]


class TestParseEndpointRecordsAttempt:
    """POST /documents/parse saves a parse attempt."""

    def test_parse_records_attempt(self, client, monkeypatch):
        """Parsing a document stores the attempt in document_parse_attempts."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")

        with patch("komptine.docparse.parse_document", return_value=SAMPLE_PARSED):
            resp = client.post(
                "/documents/parse",
                files={"file": ("invoice.pdf", b"%PDF-1.4 test content", "application/pdf")},
            )

        assert resp.status_code == 200
        file_md5 = resp.json()["file_md5"]

        from komptine.api import get_connection

        conn = get_connection()
        try:
            attempts = get_parse_attempts(conn, file_md5)
            assert len(attempts) == 1
            assert attempts[0].source == "parse"
            assert attempts[0].supplier_or_customer == "Test Supplier SA"
        finally:
            conn.close()


class TestReparseRecordsAttempt:
    """POST /documents/{doc_id}/reparse saves a parse attempt."""

    def test_reparse_records_attempt(self, client, monkeypatch):
        """Re-parsing a document stores the attempt in document_parse_attempts."""
        doc_id = _insert_test_document(client, monkeypatch)

        new_parsed = {
            **SAMPLE_PARSED,
            "supplier_or_customer": "Theta NV",
        }

        with (
            patch(
                "komptine.storage.download_file",
                return_value=(b"%PDF-1.4 test", "invoice.pdf", "application/pdf"),
            ),
            patch("komptine.docparse.parse_document", return_value=new_parsed),
        ):
            resp = client.post(f"/documents/{doc_id}/reparse")

        assert resp.status_code == 200

        from komptine.api import get_connection

        conn = get_connection()
        try:
            attempts = get_parse_attempts(conn, doc_id)
            assert len(attempts) >= 1
            assert attempts[0].source == "reparse"
            assert attempts[0].supplier_or_customer == "Theta NV"
        finally:
            conn.close()


class TestParseHistoryEndpoint:
    """GET /documents/{doc_id}/parse-history returns all attempts."""

    def test_parse_history_returns_attempts(self, client, monkeypatch):
        """Parse history endpoint returns attempts for an existing document."""
        doc_id = _insert_test_document(client, monkeypatch)

        # Manually insert a parse attempt for this doc
        from komptine.api import get_connection

        conn = get_connection()
        try:
            save_parse_attempt(conn, doc_id, SAMPLE_PARSED, source="parse")
        finally:
            conn.close()

        resp = client.get(f"/documents/{doc_id}/parse-history")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["source"] == "parse"
        assert data[0]["supplier_or_customer"] == "Test Supplier SA"
        assert data[0]["vat_lines"] == SAMPLE_PARSED["vat_lines"]

    def test_parse_history_404_for_missing_doc(self, client):
        """Parse history returns 404 for nonexistent document."""
        resp = client.get("/documents/nonexistent/parse-history")
        assert resp.status_code == 404

    def test_parse_history_empty_for_unparse_doc(self, client, monkeypatch):
        """A document with no parse attempts returns an empty list."""
        doc_id = _insert_test_document(client, monkeypatch)
        resp = client.get(f"/documents/{doc_id}/parse-history")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_parse_history_most_recent_first(self, client, monkeypatch):
        """Multiple parse attempts are returned newest first."""
        doc_id = _insert_test_document(client, monkeypatch)

        from komptine.api import get_connection

        conn = get_connection()
        try:
            save_parse_attempt(conn, doc_id, SAMPLE_PARSED, source="parse")
            second = {**SAMPLE_PARSED, "supplier_or_customer": "Updated"}
            save_parse_attempt(conn, doc_id, second, source="reparse")
        finally:
            conn.close()

        resp = client.get(f"/documents/{doc_id}/parse-history")
        data = resp.json()
        assert len(data) == 2
        assert data[0]["source"] == "reparse"
        assert data[0]["supplier_or_customer"] == "Updated"
        assert data[1]["source"] == "parse"
