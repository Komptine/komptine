"""Tests for document re-parse feature."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import seed_accounts
from komptine.api import create_app
from tests.dbtemplate import apply_schema
from tests.synthetic import fake_vat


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


class TestReparseEndpoint:
    """Tests for POST /documents/{doc_id}/reparse."""

    def test_reparse_returns_comparison(self, client, monkeypatch):
        """Re-parsing returns old vs new field comparison."""
        doc_id = _insert_test_document(client, monkeypatch)

        new_parsed = {
            "document_type": "purchase_invoice",
            "supplier_or_customer": "Theta NV",
            "document_number": "INV-2025-001",
            "document_date": "2025-01-15",
            "due_date": "2025-02-15",
            "amount_excl_vat": "100.00",
            "vat_amount": "21.00",
            "amount_incl_vat": "121.00",
            "currency": "EUR",
            "description": "Telecom services",
            "supplier_country_code": "BE",
            "supplier_vat": fake_vat(1),
            "structured_comm": None,
            "payment_reference": None,
            "vat_lines": [
                {
                    "vat_rate": "0.21",
                    "base_amount": "100.00",
                    "vat_amount": "21.00",
                    "vat_grid_code": "82",
                }
            ],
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
        data = resp.json()
        assert data["document_id"] == doc_id
        assert data["any_changed"] is True
        comp = data["comparison"]
        assert comp["supplier_or_customer"]["old"] == "Theta SA"
        assert comp["supplier_or_customer"]["new"] == "Theta NV"
        assert comp["supplier_or_customer"]["changed"] is True
        assert comp["document_number"]["changed"] is False

    def test_reparse_no_changes(self, client, monkeypatch):
        """When re-parse produces same values, any_changed is False for scalar fields."""
        doc_id = _insert_test_document(client, monkeypatch)

        # DB stores vat_rate as "21", normalize_parsed returns "21.00"
        # so VAT lines will show as changed; scalar fields should not
        same_parsed = {
            "document_type": "purchase_invoice",
            "supplier_or_customer": "Theta SA",
            "document_number": "INV-2025-001",
            "document_date": "2025-01-15",
            "due_date": None,
            "amount_excl_vat": "100.00",
            "vat_amount": "21.00",
            "amount_incl_vat": "121.00",
            "currency": "EUR",
            "description": None,
            "supplier_country_code": None,
            "supplier_vat": None,
            "structured_comm": None,
            "payment_reference": None,
            "vat_lines": [
                {
                    "vat_rate": "21",
                    "base_amount": "100.00",
                    "vat_amount": "21.00",
                    "vat_grid_code": "82",
                }
            ],
        }

        with (
            patch(
                "komptine.storage.download_file",
                return_value=(b"%PDF-1.4 test", "invoice.pdf", "application/pdf"),
            ),
            patch("komptine.docparse.parse_document", return_value=same_parsed),
        ):
            resp = client.post(f"/documents/{doc_id}/reparse")

        assert resp.status_code == 200
        data = resp.json()
        assert data["any_changed"] is False
        comp = data["comparison"]
        assert comp["supplier_or_customer"]["changed"] is False
        assert comp["amount_incl_vat"]["changed"] is False
        assert comp["vat_lines"]["changed"] is False

    def test_reparse_document_not_found(self, client, monkeypatch):
        """Returns 404 for non-existent document."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
        monkeypatch.setenv("R2_ENDPOINT_URL", "https://fake")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "fake")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fake")
        monkeypatch.setenv("R2_BUCKET_NAME", "fake")

        resp = client.post("/documents/nonexistent123/reparse")
        assert resp.status_code == 404

    def test_reparse_no_file_attached(self, client, monkeypatch):
        """Returns 400 when document has no file."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
        monkeypatch.setenv("R2_ENDPOINT_URL", "https://fake")
        monkeypatch.setenv("R2_ACCESS_KEY_ID", "fake")
        monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "fake")
        monkeypatch.setenv("R2_BUCKET_NAME", "fake")

        doc_id = _insert_test_document(client, monkeypatch)

        # Remove file_key to simulate no file
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute("UPDATE documents SET file_key = '' WHERE id = ?", (doc_id,))
        conn.commit()
        conn.close()

        resp = client.post(f"/documents/{doc_id}/reparse")
        assert resp.status_code == 400
        assert "no file attached" in resp.json()["detail"].lower()


class TestApplyReparseEndpoint:
    """Tests for POST /documents/{doc_id}/apply-reparse."""

    def test_apply_updates_fields(self, client, monkeypatch):
        """Applying reparse updates the requested fields."""
        doc_id = _insert_test_document(client, monkeypatch)

        resp = client.post(
            f"/documents/{doc_id}/apply-reparse",
            json={
                "supplier_or_customer": "Theta NV",
                "description": "Updated description",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["supplier_or_customer"] == "Theta NV"
        assert data["description"] == "Updated description"
        assert data["document_number"] == "INV-2025-001"

    def test_apply_updates_vat_lines(self, client, monkeypatch):
        """Applying reparse with vat_lines replaces them and recalculates amounts."""
        doc_id = _insert_test_document(client, monkeypatch)

        resp = client.post(
            f"/documents/{doc_id}/apply-reparse",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "200.00",
                        "vat_amount": "42.00",
                        "vat_grid_code": "82",
                    },
                ],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["amount_excl_vat"] == "200.00"
        assert data["vat_amount"] == "42.00"
        assert data["amount_incl_vat"] == "242.00"
        assert len(data["vat_lines"]) == 1

    def test_apply_reparse_document_not_found(self, client, monkeypatch):
        """Returns 404 for non-existent document."""
        resp = client.post(
            "/documents/nonexistent123/apply-reparse",
            json={"supplier_or_customer": "Test"},
        )
        assert resp.status_code == 404

    def test_apply_updates_composite_hash(self, client, monkeypatch):
        """Composite hash is recomputed when identifying fields change."""
        doc_id = _insert_test_document(client, monkeypatch)

        # Get original hash
        resp1 = client.get(f"/documents/{doc_id}")
        original_hash = resp1.json()["composite_hash"]

        # Change supplier name -> composite_hash should change
        resp2 = client.post(
            f"/documents/{doc_id}/apply-reparse",
            json={"supplier_or_customer": "Different Company"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["composite_hash"] != original_hash

    def test_apply_with_no_fields_is_noop(self, client, monkeypatch):
        """Sending empty body returns the document unchanged."""
        doc_id = _insert_test_document(client, monkeypatch)

        resp = client.post(f"/documents/{doc_id}/apply-reparse", json={})
        assert resp.status_code == 200
        assert resp.json()["supplier_or_customer"] == "Theta SA"
