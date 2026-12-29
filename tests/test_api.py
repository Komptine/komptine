"""Tests for the komptine REST API."""

from __future__ import annotations

import csv
import io
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import seed_accounts
from komptine.api import create_app
from komptine.db import get_memory_connection, init_db
from tests.dbtemplate import apply_schema
from tests.github_stub import stub_github_issues
from tests.synthetic import fake_iban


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
def _isolate_from_production(monkeypatch):
    """Prevent all API tests from touching production Turso or R2.

    The app fixture monkeypatches get_connection to use local SQLite,
    but helper methods that do ``from komptine.db import get_connection``
    would fall through to real Turso if that patch were ever missing.
    Unsetting the env vars is a safety net: even without the monkeypatch,
    the real get_connection would fail instead of writing to prod.
    """
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for key in (
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "R2_ENDPOINT_URL",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def db_conn():
    """Provide an in-memory SQLite connection with schema applied."""
    conn = get_memory_connection()
    init_db(conn)
    yield conn
    conn.close()


@pytest.fixture
def app(tmp_path, monkeypatch):
    """Create a FastAPI app backed by a temporary on-disk SQLite DB."""
    import sqlite3

    db_file = tmp_path / "test.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA foreign_keys=ON")
    apply_schema(conn)
    conn.close()

    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    return create_app()


@pytest.fixture
def client(app):
    """Provide a TestClient for the API."""
    with TestClient(app) as c:
        yield c


@pytest.fixture
def seeded_app(tmp_path, monkeypatch):
    """An app with seeded accounts and fiscal periods, on its own DB file."""
    import sqlite3

    db_file = tmp_path / "seeded.db"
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
def seeded_client(seeded_app):
    """Provide a TestClient for the seeded API."""
    with TestClient(seeded_app) as c:
        yield c


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


class TestAuth:
    """Tests for password-based auth."""

    def test_password_hashing(self):
        from komptine.auth import hash_password, verify_password

        h = hash_password("secret123")
        assert verify_password("secret123", h) is True
        assert verify_password("wrong", h) is False

    def test_session_roundtrip(self, tmp_path, monkeypatch):
        # Sessions are DB-backed (stateful, revocable): a token verifies only
        # while its row is live and its user still exists in the user store.
        import sqlite3

        from komptine.auth import create_session, hash_password, save_users, verify_session

        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        save_users({"testuser": {"password": hash_password("pw"), "role": "superuser"}})
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        apply_schema(conn)
        token = create_session(conn, "testuser")
        assert verify_session(conn, token) == "testuser"
        assert verify_session(conn, "garbage-token") is None

    def test_unauthenticated_api_returns_401(self, app, monkeypatch, tmp_path):
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))
        with TestClient(app) as client:
            resp = client.get("/accounts")
            assert resp.status_code == 401

    def test_basic_auth_works(self, app, monkeypatch, tmp_path):
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import base64
        import json

        from komptine.auth import hash_password

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))
        with TestClient(app) as client:
            creds = base64.b64encode(b"testuser:testpass").decode()
            resp = client.get("/accounts", headers={"Authorization": f"Basic {creds}"})
            assert resp.status_code == 200

    def test_health_is_public(self, app, monkeypatch, tmp_path):
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))
        with TestClient(app) as client:
            resp = client.get("/health")
            assert resp.status_code == 200

    def test_bearer_auth_works(self, app, monkeypatch, tmp_path):
        """Bearer token grants API access."""
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))

        from komptine.db import get_connection

        conn = get_connection()
        try:
            _, plaintext = issue_token(conn, "testuser", "ci")
        finally:
            conn.close()

        with TestClient(app) as client:
            resp = client.get("/accounts", headers={"Authorization": f"Bearer {plaintext}"})
            assert resp.status_code == 200

    def test_revoked_token_rejected(self, app, monkeypatch, tmp_path):
        """Revoked token returns 401."""
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token, revoke_token

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))

        from komptine.db import get_connection

        conn = get_connection()
        try:
            token_record, plaintext = issue_token(conn, "testuser", "temp")
            revoke_token(conn, token_record["id"])
        finally:
            conn.close()

        with TestClient(app) as client:
            resp = client.get("/accounts", headers={"Authorization": f"Bearer {plaintext}"})
            assert resp.status_code == 401

    def test_invalid_bearer_rejected(self, app, monkeypatch, tmp_path):
        """Invalid Bearer token returns 401."""
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password

        (tmp_path / "users.json").write_text(json.dumps({"testuser": hash_password("testpass")}))

        with TestClient(app) as client:
            resp = client.get("/accounts", headers={"Authorization": "Bearer bogus-token"})
            assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class TestHealth:
    """Tests for the health endpoint."""

    def test_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"

    def test_guide(self, client):
        resp = client.get("/guide")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Komptine"
        assert "openapi_url" in data
        assert "workflow" in data
        assert len(data["workflow"]) > 0
        assert "conventions" in data

    def test_guide_keeps_catalogue_alongside_openapi(self, client):
        guide = client.get("/guide").json()
        catalogue = guide["additional_endpoints"]
        assert "source_bank_transaction_id" in catalogue["implied_vat"]
        assert "carryforward_amount" in catalogue["biztax"]
        assert client.get(guide["openapi_url"]).status_code == 200
        assert client.get(guide["docs_url"]).status_code == 200
        for key in (
            "workflow",
            "agent_workflows",
            "critical_rules",
            "matching_engine",
            "common_errors",
            "conventions",
            "feedback_loop",
        ):
            assert guide[key]

    @pytest.mark.parametrize(
        ("path", "method", "guidance"),
        [
            ("/bank/transactions/{tx_id}/implied-vat", "put", "source_bank_transaction_id"),
            ("/biztax/filing-data/{section}", "put", "carryforward_amount"),
            ("/fixed-assets/{asset_id}", "patch", "useful_life_years"),
            ("/fixed-assets/{asset_id}", "patch", "notes"),
            ("/bnb/debt-maturity", "put", "Never guess"),
            ("/bnb/status", "get", "1109"),
            ("/bank/transactions", "get", "allocation id"),
            ("/wage-redistribution", "post", "NEVER from the 62 balance"),
            ("/wage-reconciliation/no-payroll", "post", "absence of 620"),
            ("/documents/{doc_id}/vat-lines", "put", "apply-reparse"),
            ("/documents/{doc_id}/mark-duplicate", "post", "matching pool"),
            ("/biztax/filing-data/{section}", "put", "car_benefit"),
            ("/biztax/fill-sheet", "get", "computed=true"),
            ("/vat/filings", "post", "payroll VAT"),
            ("/vat/prepare", "get", "/dashboard/vat/filing"),
            ("/positions", "post", "impairment_only"),
            ("/entities/categories", "get", "entity-specific rule"),
        ],
    )
    def test_openapi_keeps_operational_guidance(self, client, path, method, guidance):
        """Agents must find the safeguards after following the guide's schema link."""
        schema = client.get("/openapi.json").json()
        assert guidance in schema["paths"][path][method]["description"]

    def test_hidden_apply_reparse_guidance_is_reachable(self, client):
        schema = client.get("/openapi.json").json()
        # Keep the review-form helper hidden, but publish its shared VAT guard
        # on the visible correction route as well as in the guide.
        assert "/documents/{doc_id}/apply-reparse" not in schema["paths"]
        description = schema["paths"]["/documents/{doc_id}/vat-lines"]["put"]["description"]
        assert "apply-reparse" in description
        assert "Superuser" in description
        assert "closed" in description

    def test_tax_forms_are_in_the_guide_not_the_schema(self, client):
        schema = client.get("/openapi.json").json()
        forms = client.get("/guide").json()["additional_endpoints"]
        assert "/dashboard/form-275u.pdf" not in schema["paths"]
        assert "/dashboard/form-275f.xlsx" not in schema["paths"]
        assert "409 with reasons" in forms["form_275u"]
        assert "DRAFT" in forms["form_275u"]
        assert "100,000" in forms["form_275f"]
        assert "Superuser and user only" in forms["form_275f"]

    def test_guide_books_assets_on_seeded_asset_accounts(self, client):
        """The codes the guide tells an agent to book a fixed asset on are seeded
        asset accounts, not contras — its 2410 sat under 241 (the car VAT cap)."""
        import re

        from komptine.accounts import bundled_chart_labels, is_contra_account

        def _find(node):
            if isinstance(node, dict):
                if "register_fixed_asset" in node:
                    return node["register_fixed_asset"]
                children = node.values()
            elif isinstance(node, list):
                children = node
            else:
                return None
            for child in children:
                found = _find(child)
                if found is not None:
                    return found
            return None

        steps = _find(client.get("/guide").json())["steps"]
        registration = steps[2]["description"]
        assert "deduction_category" in registration
        assert "275U" in registration
        assert "PATCH /fixed-assets/{id}" in registration
        assert "reason" in registration
        text = steps[0]["description"]
        codes = {word: code for code, word in re.findall(r"'(\d{3,})' for (\w+)", text)}
        assert codes == {
            "furniture": "240",
            "vehicles": "241",
            "buildings": "221",
            "installations": "230",
        }
        seeded = bundled_chart_labels()
        for code in codes.values():
            assert code in seeded and not is_contra_account(code)


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


class TestAccounts:
    """Tests for account endpoints."""

    def test_list_accounts_initial(self, client):
        """After init + migrations, only the migration-seeded accounts exist."""
        resp = client.get("/accounts")
        assert resp.status_code == 200
        codes = {a["code"] for a in resp.json()}
        # The chart carries the write-off accounts 6403/6404, 7562 and 6232.
        assert codes == {"4112", "6122", "6232", "6403", "6404", "7562"}

    def test_add_and_get_account(self, client):
        resp = client.post(
            "/accounts",
            json={
                "code": "100",
                "label": "Capital",
                "account_type": "equity",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["code"] == "100"
        assert data["label"] == "Capital"

        # Get by code
        resp = client.get("/accounts/100")
        assert resp.status_code == 200
        assert resp.json()["code"] == "100"

    def test_get_account_not_found(self, client):
        resp = client.get("/accounts/999")
        assert resp.status_code == 404

    def test_account_vat_deduction_is_dated_and_audited(self, client):
        url = "/accounts/6122/vat-deductibility"
        data = {"rate": "0.5", "effective_from": "2025-04-01", "basis": "Half business use"}
        assert client.put(url, json={**data, "basis": " "}).status_code == 400
        assert client.put(url, json={**data, "username": "other"}).status_code == 422
        response = client.put(url, json=data)
        assert response.status_code == 200
        assert response.json()["changed"] is True
        assert client.put(url, json=data).json()["changed"] is False
        assert client.put(url, json={**data, "rate": "1.1"}).status_code in (400, 422)
        assert client.put(url, json={"rate": "0.5"}).status_code == 422

    def test_seed_accounts(self, client):
        resp = client.post("/accounts/seed")
        assert resp.status_code == 200
        data = resp.json()
        assert data["inserted"] > 0
        assert data["stale_labels"] == []

    def test_seed_names_the_superseded_labels_it_leaves_alone(self, client):
        client.post(
            "/accounts",
            json={
                "code": "691",
                "label": "Dotation à la réserve légale",
                "account_type": "expense",
            },
        )
        data = client.post("/accounts/seed").json()
        assert data["stale_labels"] == [
            {
                "code": "691",
                "label": "Dotation à la réserve légale",
                "seeded_label": "Dotation à l'apport",
            }
        ]
        assert client.get("/accounts/691").json()["label"] == "Dotation à la réserve légale"

    def test_add_account_invalid_type(self, client):
        resp = client.post(
            "/accounts",
            json={
                "code": "100",
                "label": "Capital",
                "account_type": "invalid",
            },
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Fiscal periods
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


_SAMPLE_CSV_ROW = {
    "file_hash": "abc123def456abc123def456abc123de",
    "Filename": "invoice1.pdf",
    "ID": "INV-001",
    "IssueDate": "15/01/2025",
    "InvoiceTypeCode": "380",
    "Supplier_PartyName": "Acme Corp",
    "Supplier_CountryCode": "BE",
    "TaxExclusiveAmount": "1000.00",
    "TaxTotal_TaxAmount": "210.00",
    "PayableAmount": "1210.00",
    "PayableAmount_currencyID": "EUR",
    "vat_lines": "0.21:1000.00:210.00:82",
}


class TestDocuments:
    """Tests for document endpoints."""

    def _make_csv(self, rows: list[dict]) -> bytes:
        """Build a CSV file in memory."""
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
        return output.getvalue().encode("utf-8")

    @staticmethod
    def _register_file_hashes(client, rows: list[dict]) -> None:
        """Pre-register file hashes in document_files via direct DB access."""
        from komptine.db import get_connection

        conn = get_connection()
        try:
            for row in rows:
                fh = row.get("file_hash", "").strip()
                if not fh:
                    continue
                existing = conn.execute(
                    "SELECT id FROM document_files WHERE id = ?", (fh,)
                ).fetchone()
                if existing:
                    continue
                conn.execute(
                    "INSERT INTO document_files (id, filename, content_type, file_size) "
                    "VALUES (?, ?, 'application/pdf', 1000)",
                    (fh, row.get("Filename", "unknown.pdf")),
                )
            conn.commit()
        finally:
            conn.close()

    def test_import_and_list_documents(self, client):
        self._register_file_hashes(client, [_SAMPLE_CSV_ROW])
        csv_data = self._make_csv([_SAMPLE_CSV_ROW])

        resp = client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_data, "text/csv")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["inserted"] == 1
        assert data["skipped"] == 0

        # List
        resp = client.get("/documents")
        assert resp.status_code == 200
        docs = resp.json()
        assert len(docs) == 1
        assert docs[0]["supplier_or_customer"] == "Acme Corp"

    def test_get_document(self, client):
        self._register_file_hashes(client, [_SAMPLE_CSV_ROW])
        csv_data = self._make_csv([_SAMPLE_CSV_ROW])
        client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_data, "text/csv")},
        )

        resp = client.get("/documents/abc123def456abc123def456abc123de")
        assert resp.status_code == 200
        assert resp.json()["document_number"] == "INV-001"
        assert "vat_lines" in resp.json()

    def test_get_document_not_found(self, client):
        resp = client.get("/documents/nonexistent")
        assert resp.status_code == 404

    def test_duplicate_import_skipped(self, client):
        self._register_file_hashes(client, [_SAMPLE_CSV_ROW])
        csv_data = self._make_csv([_SAMPLE_CSV_ROW])
        client.post("/documents/import", files={"file": ("test.csv", csv_data, "text/csv")})
        resp = client.post("/documents/import", files={"file": ("test.csv", csv_data, "text/csv")})
        assert resp.json()["inserted"] == 0
        assert resp.json()["skipped"] == 1

    def _import_one(self, client):
        self._register_file_hashes(client, [_SAMPLE_CSV_ROW])
        csv_data = self._make_csv([_SAMPLE_CSV_ROW])
        client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_data, "text/csv")},
        )
        return "abc123def456abc123def456abc123de"

    def test_patch_document_date(self, client):
        doc_id = self._import_one(client)
        resp = client.patch(
            f"/documents/{doc_id}",
            json={"document_date": "2025-03-15"},
        )
        assert resp.status_code == 200
        assert resp.json()["document_date"] == "2025-03-15"

    def test_patch_document_date_extracted(self, client):
        doc_id = self._import_one(client)
        resp = client.patch(
            f"/documents/{doc_id}",
            json={"document_date_extracted": "2025-03-15"},
        )
        assert resp.status_code == 200
        assert resp.json()["document_date_extracted"] == "2025-03-15"

    def test_patch_document_number(self, client):
        doc_id = self._import_one(client)
        resp = client.patch(
            f"/documents/{doc_id}",
            json={"document_number": "INV-999"},
        )
        assert resp.status_code == 200
        assert resp.json()["document_number"] == "INV-999"

    def test_patch_amounts_rejected(self, client):
        """Amount fields cannot be patched — use PUT vat-lines instead."""
        doc_id = self._import_one(client)
        resp = client.patch(
            f"/documents/{doc_id}",
            json={"amount_excl_vat": "2000.00"},
        )
        assert resp.status_code == 400

    def test_patch_multiple_fields(self, client):
        doc_id = self._import_one(client)
        resp = client.patch(
            f"/documents/{doc_id}",
            json={
                "document_date": "2025-06-01",
                "supplier_or_customer": "New Supplier",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["document_date"] == "2025-06-01"
        assert data["supplier_or_customer"] == "New Supplier"

    def test_patch_refreshes_composite_hash(self, client):
        """Patching identifying fields must recompute composite_hash."""
        from komptine.utils import compute_composite_hash

        doc_id = self._import_one(client)
        resp = client.get(f"/documents/{doc_id}")
        original_hash = resp.json()["composite_hash"]

        resp = client.patch(
            f"/documents/{doc_id}",
            json={"supplier_or_customer": "Changed Supplier"},
        )
        assert resp.status_code == 200
        new_hash = resp.json()["composite_hash"]
        assert new_hash != original_hash
        expected = compute_composite_hash(
            "Changed Supplier",
            resp.json()["document_number"],
            resp.json()["document_date"],
        )
        assert new_hash == expected

    def test_patch_no_fields(self, client):
        doc_id = self._import_one(client)
        resp = client.patch(f"/documents/{doc_id}", json={})
        assert resp.status_code == 400

    def test_document_notes(self, client):
        """Document notes should track user and timestamp."""
        doc_id = self._import_one(client)

        # Initially empty
        resp = client.get(f"/documents/{doc_id}/notes")
        assert resp.status_code == 200
        assert resp.json() == []

        # Add a note
        resp = client.post(
            f"/documents/{doc_id}/notes",
            json={"comment": "corrected date"},
        )
        assert resp.status_code == 201
        note = resp.json()
        assert note["comment"] == "corrected date"
        assert "username" in note
        assert "created_at" in note

        # Add another note
        resp = client.post(
            f"/documents/{doc_id}/notes",
            json={"comment": "second note"},
        )
        assert resp.status_code == 201

        # List shows newest first
        resp = client.get(f"/documents/{doc_id}/notes")
        assert resp.status_code == 200
        notes = resp.json()
        assert len(notes) == 2
        assert notes[0]["comment"] == "second note"
        assert notes[1]["comment"] == "corrected date"

    def test_document_notes_empty_comment_rejected(self, client):
        """Empty comments should be rejected."""
        doc_id = self._import_one(client)
        resp = client.post(
            f"/documents/{doc_id}/notes",
            json={"comment": "  "},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Journal entries
# ---------------------------------------------------------------------------


class TestJournal:
    """Tests for journal entry endpoints."""

    def test_create_and_list_entries(self, seeded_client):
        resp = seeded_client.post(
            "/journal/entries",
            json={
                "date": "2025-01-15",
                "journal_code": "OD",
                "description": "Test entry",
                "lines": [
                    {"account_code": "100", "debit": "500", "credit": "0"},
                    {"account_code": "550", "debit": "0", "credit": "500"},
                ],
            },
        )
        assert resp.status_code == 201
        entry_id = resp.json()["entry_id"]
        assert entry_id > 0

        # List
        resp = seeded_client.get("/journal/entries")
        assert resp.status_code == 200
        assert len(resp.json()) >= 1

        # Get
        resp = seeded_client.get(f"/journal/entries/{entry_id}")
        assert resp.status_code == 200
        assert resp.json()["description"] == "Test entry"

    def test_create_unbalanced_entry(self, seeded_client):
        resp = seeded_client.post(
            "/journal/entries",
            json={
                "date": "2025-01-15",
                "journal_code": "OD",
                "description": "Unbalanced",
                "lines": [
                    {"account_code": "100", "debit": "500", "credit": "0"},
                    {"account_code": "550", "debit": "0", "credit": "300"},
                ],
            },
        )
        assert resp.status_code == 400

    def test_delete_entry(self, seeded_client):
        # Create
        resp = seeded_client.post(
            "/journal/entries",
            json={
                "date": "2025-01-15",
                "journal_code": "OD",
                "description": "To delete",
                "lines": [
                    {"account_code": "100", "debit": "100", "credit": "0"},
                    {"account_code": "550", "debit": "0", "credit": "100"},
                ],
            },
        )
        entry_id = resp.json()["entry_id"]

        resp = seeded_client.request(
            "DELETE",
            f"/journal/entries/{entry_id}",
            json={"reason": "test delete"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "deleted"

        # The entry no longer exists; at minimum, the list no longer contains it
        ls = seeded_client.get("/journal/entries").json()
        assert not any(e.get("id") == entry_id for e in ls)


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


class TestReports:
    """Tests for report endpoints."""

    def test_trial_balance_empty(self, client):
        resp = client.get("/reports/trial-balance")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_pnl_empty(self, client):
        resp = client.get("/reports/pnl", params={"from": "2025-01-01", "to": "2025-12-31"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["net_result"] == "0"

    def test_balance_sheet_empty(self, client):
        resp = client.get("/reports/balance-sheet", params={"date": "2025-12-31"})
        assert resp.status_code == 200

    def test_balance_sheet_is_the_one_filed(self, seeded_client):
        """An agent reads this endpoint: it serves the filed presentation. An
        overpaid supplier (440 in debit) is a receivable, never a negative
        payable — 10000 on each side, not 8500."""
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry

        conn = get_connection()
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("10000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("10000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-06-01",
            "OD",
            "Overpaid supplier",
            [
                JournalEntryLine("440", Decimal("1500"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1500")),
            ],
        )
        conn.commit()
        conn.close()

        data = seeded_client.get("/reports/balance-sheet", params={"date": "2025-12-31"}).json()
        assert Decimal(data["total_assets"]) == Decimal("10000")
        assert Decimal(data["total_liabilities_equity"]) == Decimal("10000")

    def test_unmatched_empty(self, client):
        resp = client.get("/match/unmatched-by-entity")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


class TestMatching:
    """Tests for matching endpoints."""

    def test_auto_match_empty(self, client):
        resp = client.post("/match/auto")
        assert resp.status_code == 200
        assert resp.json()["matched"] == 0

    def test_auto_match_always_dry_run(self, client):
        """API forces dry_run=True even when caller passes dry_run=false."""
        resp = client.post("/match/auto?dry_run=false")
        assert resp.status_code == 200
        assert resp.json()["dry_run"] is True

    def test_match_report_empty(self, client):
        resp = client.get("/match/report")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


class TestRules:
    """Tests for rule endpoints."""

    def test_crud_rules(self, seeded_client):
        # Create entity first
        ent_resp = seeded_client.post(
            "/entities",
            json={"name": "Exemple Telecom", "entity_type": "supplier"},
        )
        assert ent_resp.status_code == 201
        entity_id = ent_resp.json()["id"]

        # Create rule
        resp = seeded_client.post(
            "/rules",
            json={
                "entity_id": entity_id,
                "account_code": "612",
                "description": "Telecom",
            },
        )
        assert resp.status_code == 201
        rule_id = resp.json()["id"]

        # List
        resp = seeded_client.get("/rules")
        assert resp.status_code == 200
        assert len(resp.json()) == 1

        # Delete
        resp = seeded_client.delete(f"/rules/{rule_id}")
        assert resp.status_code == 200

        # Verify gone
        resp = seeded_client.get("/rules")
        assert len(resp.json()) == 0


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


class TestAudit:
    """Tests for audit endpoint."""

    def test_audit_clean_db(self, client):
        resp = client.get("/audit")
        assert resp.status_code == 200
        data = resp.json()
        assert data["passed"] is True


# ---------------------------------------------------------------------------
# API docs
# ---------------------------------------------------------------------------


class TestDocs:
    """Verify API documentation endpoints are served."""

    def test_openapi_json(self, client):
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        data = resp.json()
        assert data["info"]["title"] == "Komptine API"
        assert "paths" in data

    def test_swagger_ui(self, client):
        resp = client.get("/docs")
        assert resp.status_code == 200
        assert "swagger" in resp.text.lower()

    def test_redoc(self, client):
        resp = client.get("/redoc")
        assert resp.status_code == 200
        assert "redoc" in resp.text.lower()


# ---------------------------------------------------------------------------
# Close fiscal periods
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Opening balance import
# ---------------------------------------------------------------------------


class TestOpeningImport:
    """Tests for the POST /opening/import endpoint."""

    def test_import_opening_balances(self, seeded_client):
        csv_content = "account_code,debit,credit\n550,10000.00,0\n100,0,10000.00\n"
        resp = seeded_client.post(
            "/opening/import?date=2025-01-01",
            files={"file": ("opening.csv", csv_content, "text/csv")},
        )
        assert resp.status_code == 200
        assert "entry_id" in resp.json()

    def test_import_opening_empty_csv(self, seeded_client):
        csv_content = "account_code,debit,credit\n"
        resp = seeded_client.post(
            "/opening/import?date=2025-01-01",
            files={"file": ("opening.csv", csv_content, "text/csv")},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Excel exports
# ---------------------------------------------------------------------------


class TestExcelExports:
    """Tests for the /export/*.xlsx endpoints."""

    def test_trial_balance_xlsx(self, seeded_client):
        resp = seeded_client.get("/export/trial-balance.xlsx")
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]

    def test_pnl_xlsx(self, seeded_client):
        resp = seeded_client.get("/export/pnl.xlsx?from=2025-01-01&to=2025-12-31")
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]

    def test_balance_sheet_xlsx(self, seeded_client):
        resp = seeded_client.get("/export/balance-sheet.xlsx?date=2025-12-31")
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]

    def test_bank_xlsx_uses_shared_enrichment(self, seeded_client):
        """bank.xlsx doc_status matches the page ladder (incl. Implied)."""
        from komptine.accounts import add_account
        from komptine.db import get_connection
        from komptine.implied_vat import set_implied_vat
        from komptine.journal import JournalEntryLine, create_journal_entry

        conn = get_connection()
        try:
            add_account(conn, "6110", "Services", "expense")
            add_account(conn, "5501", "Bank", "asset")
            # Register IBAN so _enrich_bank_txs can resolve the bank label.
            conn.execute(
                "INSERT OR IGNORE INTO bank_accounts (iban, currency, label, account_code) "
                "VALUES ('BE00', 'EUR', 'Test bank', '5501')"
            )
            conn.execute(
                "INSERT INTO entities (name, entity_type) VALUES ('Supplier X', 'supplier')"
            )
            entity_id = conn.execute("SELECT id FROM entities WHERE name='Supplier X'").fetchone()[
                0
            ]
            for ref, amt, date in (
                ("src-bank", "-121.00", "2025-03-01"),
                ("tgt-bank", "-121.00", "2025-04-01"),
            ):
                conn.execute(
                    "INSERT INTO bank_transactions "
                    "(bank_account, currency, tx_date, booking_date, amount, "
                    "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
                    "VALUES ('BE00', 'EUR', ?, ?, ?, 'X', ?, 'b', '5501', ?)",
                    (date, date, amt, ref, entity_id),
                )
            conn.commit()
            src_id = conn.execute(
                "SELECT id FROM bank_transactions WHERE bank_ref='src-bank'"
            ).fetchone()[0]
            tgt_id = conn.execute(
                "SELECT id FROM bank_transactions WHERE bank_ref='tgt-bank'"
            ).fetchone()[0]
            for tx_id, date in ((src_id, "2025-03-01"), (tgt_id, "2025-04-01")):
                create_journal_entry(
                    conn,
                    date,
                    "FIN",
                    "pay",
                    [
                        JournalEntryLine("6110", Decimal("121"), Decimal("0")),
                        JournalEntryLine("5501", Decimal("0"), Decimal("121")),
                    ],
                    bank_transaction_id=tx_id,
                )
            conn.execute(
                "INSERT INTO documents "
                "(id, composite_hash, document_type, supplier_or_customer, "
                "document_number, document_date, amount_excl_vat, vat_amount, "
                "amount_incl_vat, source_file, entity_id) "
                "VALUES ('doc-iv', 'ch-iv', 'purchase_invoice', 'X', 'N', "
                "'2025-03-01', '100', '21', '121', 'f.pdf', ?)",
                (entity_id,),
            )
            conn.execute(
                "INSERT INTO document_vat_lines "
                "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
                "VALUES ('doc-iv', '0.21', '100', '21', '82')"
            )
            conn.execute(
                "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
                "VALUES (?, 'doc-iv', '121')",
                (src_id,),
            )
            conn.commit()
            set_implied_vat(conn, tgt_id, src_id)
            conn.commit()
        finally:
            conn.close()

        resp = seeded_client.get("/export/bank.xlsx?year=2025")
        assert resp.status_code == 200
        from io import BytesIO

        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(resp.content), data_only=True)
        ws = wb.active
        headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
        status_col = headers.index("Status")
        statuses = {}
        for row in ws.iter_rows(min_row=2, values_only=True):
            if not row[0]:
                continue
            st = row[status_col]
            statuses[st] = statuses.get(st, 0) + 1
        assert "Implied" in statuses, statuses

    def test_ledger_xlsx(self, seeded_client):
        resp = seeded_client.get("/export/ledger/100.xlsx")
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]

    def test_partial_year_windows_are_refused(self, seeded_client):
        """Date-windowed exports accept whole calendar years only (400 else)."""
        partial = [
            "/export/trial-balance.xlsx?from_date=2025-06-01&to_date=2025-12-31",
            "/export/trial-balance.xlsx?from_date=2025-01-01&to_date=2025-06-30",
            "/export/pnl.xlsx?from=2025-02-01&to=2025-12-31",
            "/export/ledger/100.xlsx?from_date=2025-01-01&to_date=2025-11-30",
            "/export/balance-sheet.xlsx?date=2025-06-30",
        ]
        for url in partial:
            resp = seeded_client.get(url)
            assert resp.status_code == 400, url
            assert "Partial-year" in resp.json()["detail"], url

    def test_malformed_export_dates_are_400_not_500(self, seeded_client):
        for url in (
            "/export/balance-sheet.xlsx?date=notadate",
            "/export/trial-balance.xlsx?from_date=garbage",
            "/export/pnl.xlsx?from=2025-13-99&to=2025-12-31",
            "/export/ledger/100.xlsx?to_date=2025-1",
        ):
            resp = seeded_client.get(url)
            assert resp.status_code == 400, url
            assert "ISO date" in resp.json()["detail"], url

    def test_inverted_window_is_refused(self, seeded_client):
        resp = seeded_client.get(
            "/export/trial-balance.xlsx?from_date=2026-01-01&to_date=2025-12-31"
        )
        assert resp.status_code == 400
        assert "after" in resp.json()["detail"]

    def test_full_year_and_multi_year_windows_pass(self, seeded_client):
        """Whole-calendar-year windows — incl. a merged multi-year exercise
        (fy_start always resolves to a January 1st) — stay exportable."""
        for url in (
            "/export/trial-balance.xlsx?from_date=2025-01-01&to_date=2025-12-31",
            "/export/trial-balance.xlsx?from_date=2024-01-01&to_date=2025-12-31",
            "/export/ledger/100.xlsx?to_date=2025-12-31",
        ):
            resp = seeded_client.get(url)
            assert resp.status_code == 200, url

    def test_workbook_zip_bundles_saft(self, seeded_client):
        resp = seeded_client.get("/export/workbook.zip?year=2025")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/zip"
        zf = zipfile.ZipFile(io.BytesIO(resp.content))
        names = zf.namelist()
        assert "workbook-2025.xlsx" in names
        assert "saft-2025.xml" in names
        # the bundled SAF-T is a real OECD audit file
        assert b"urn:OECD:StandardAuditFile-Taxation/2.00" in zf.read("saft-2025.xml")


# ---------------------------------------------------------------------------
# VAT submission import
# ---------------------------------------------------------------------------


class TestVatSubmission:
    """Tests for the POST /vat/submission endpoint."""

    def test_import_submission(self, seeded_client):
        resp = seeded_client.post(
            "/vat/submission",
            json={
                "year": 2025,
                "period": 1,
                "period_type": "quarter",
                "submission_date": "2025-04-20",
                "grids": {"01": "1000.00", "54": "210.00", "59": "100.00"},
                "amount_due": "110.00",
                "reference": "INTERVAT-001",
            },
        )
        assert resp.status_code == 201
        assert "submission_id" in resp.json()

    def test_import_submission_missing_fields(self, seeded_client):
        resp = seeded_client.post(
            "/vat/submission",
            json={"year": 2025},
        )
        assert resp.status_code == 422  # Pydantic validation

    def test_import_submission_over_the_not_filed_marker(self, seeded_client):
        """A quarter holding only the not-filed marker (no date, no grids)
        takes its filed return: 201 under the marker's id, not 400."""
        from komptine import api

        conn = api.get_connection()
        marker_id = conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
            "VALUES ('quarter', 2025, 1, '', '{}')"
        ).lastrowid
        conn.commit()
        conn.close()

        resp = seeded_client.post(
            "/vat/submission",
            json={
                "year": 2025,
                "period": 1,
                "submission_date": "2025-04-20",
                "grids": {"71": "110.00"},
            },
        )
        assert resp.status_code == 201
        assert resp.json() == {"submission_id": marker_id}
        resp = seeded_client.get("/vat/reconcile", params={"year": 2025, "period": 1})
        assert resp.status_code == 200
        assert Decimal(resp.json()["filed"]["71"]) == Decimal("110.00")

    def test_update_submission_files_the_marker_only_with_its_date(self, seeded_client):
        """PATCH /vat/submission: grids for a quarter not filed need its date."""
        from komptine import api

        conn = api.get_connection()
        conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
            "VALUES ('quarter', 2025, 2, '', '{}')"
        )
        conn.commit()
        conn.close()

        resp = seeded_client.patch("/vat/submission/2025/2", json={"71": "110.00"})
        assert resp.status_code == 400
        assert "submission_date" in resp.json()["detail"]
        resp = seeded_client.patch(
            "/vat/submission/2025/2",
            params={"submission_date": "2025-07-18"},
            json={"71": "110.00"},
        )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Guide mentions GitHub Issues feedback loop
# ---------------------------------------------------------------------------


class TestGuideFeedback:
    """Verify /guide points an agent to GitHub Issues for feedback."""

    def test_guide_mentions_github_issues(self, client):
        resp = client.get("/guide")
        assert resp.status_code == 200
        guide = resp.json()
        assert "feedback_loop" in guide
        assert "action" in guide["feedback_loop"]
        assert guide["feedback_loop"]["action"] == "POST /issues"
        assert "GitHub" in guide["feedback_loop"]["note"]

    def test_guide_documents_labels_and_title(self, client):
        """Guide should mention the title and labels options."""
        resp = client.get("/guide")
        guide = resp.json()
        body_text = guide["feedback_loop"]["body"]
        assert "title" in body_text
        assert "labels" in body_text
        note_text = guide["feedback_loop"]["note"]
        assert "Title" in note_text
        assert "Labels" in note_text


class TestCreateIssueValidation:
    """Validation tests for POST /issues (no GitHub calls needed)."""

    def test_reject_body_too_short(self, client):
        resp = client.post("/issues", json={"body": "short"})
        assert resp.status_code == 422
        assert "at least 10" in resp.json()["detail"]

    def test_reject_body_too_long(self, client):
        resp = client.post("/issues", json={"body": "x" * 5001})
        assert resp.status_code == 422
        assert "too long" in resp.json()["detail"]

    def test_reject_invalid_labels(self, client):
        resp = client.post(
            "/issues",
            json={"body": "a valid body here", "labels": ["bug", "nonexistent"]},
        )
        assert resp.status_code == 422
        assert "nonexistent" in resp.json()["detail"]

    def test_reject_title_too_long(self, client):
        resp = client.post(
            "/issues",
            json={"body": "a valid body here", "title": "x" * 201},
        )
        assert resp.status_code == 422
        assert "Title too long" in resp.json()["detail"]

    def test_no_token_returns_500(self, client, monkeypatch):
        monkeypatch.delenv("GITHUB_ISSUES_TOKEN", raising=False)
        resp = client.post("/issues", json={"body": "a valid body here"})
        assert resp.status_code == 500
        assert "not configured" in resp.json()["detail"]

    def test_valid_labels_accepted(self, client, monkeypatch):
        """Valid labels pass validation and reach GitHub with the issue (stubbed)."""
        sent = stub_github_issues(monkeypatch)
        resp = client.post(
            "/issues",
            json={"body": "a valid body here", "labels": ["bug", "enhancement"]},
        )
        assert resp.status_code == 200, resp.text
        assert [s["payload"]["labels"] for s in sent] == [["bug", "enhancement"]]
        assert sent[0]["token"] == "Bearer test-token"

    def test_issues_go_to_the_configured_repository(self, client, monkeypatch):
        import json
        import urllib.request

        sent = []

        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                answer = {"html_url": "https://github.com/x/y/issues/1", "private": True}
                return json.dumps(answer).encode()

        def _urlopen(request, timeout):
            sent.append((request.get_method(), request.full_url))
            return _Response()

        monkeypatch.setenv("GITHUB_ISSUES_TOKEN", "test-token")
        monkeypatch.setenv("KOMPTINE_ISSUES_REPO", "exemple/books")
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
        resp = client.post("/issues", json={"body": "a valid body here", "title": "A title"})
        assert resp.status_code == 200, resp.text
        assert sent == [
            ("GET", "https://api.github.com/repos/exemple/books"),
            ("POST", "https://api.github.com/repos/exemple/books/issues"),
        ]

    def test_no_repository_returns_500(self, client, monkeypatch):
        """Each install names its repository: there is no default one to file into."""
        import urllib.request

        monkeypatch.setenv("GITHUB_ISSUES_TOKEN", "test-token")
        monkeypatch.delenv("KOMPTINE_ISSUES_REPO", raising=False)
        monkeypatch.setattr(
            urllib.request, "urlopen", lambda *a, **k: pytest.fail("no request expected")
        )
        resp = client.post("/issues", json={"body": "a valid body here", "title": "A title"})
        assert resp.status_code == 500
        assert "not configured" in resp.json()["detail"]

    def test_a_malformed_repository_is_refused(self, client, monkeypatch):
        monkeypatch.setenv("GITHUB_ISSUES_TOKEN", "test-token")
        monkeypatch.setenv("KOMPTINE_ISSUES_REPO", "not a repository/../x")
        resp = client.post("/issues", json={"body": "a valid body here", "title": "A title"})
        assert resp.status_code == 500
        assert "misconfigured" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Entity PATCH  (issue #45)
# ---------------------------------------------------------------------------


class TestEntityPatch:
    """Tests for partial entity updates via PATCH."""

    def test_patch_single_field(self, client):
        resp = client.post("/entities", json={"name": "Acme", "entity_type": "supplier"})
        assert resp.status_code == 201
        eid = resp.json()["id"]

        resp = client.patch(f"/entities/{eid}", json={"notes": "updated"})
        assert resp.status_code == 200
        assert resp.json()["notes"] == "updated"
        assert resp.json()["name"] == "Acme"

    def test_patch_set_null(self, client):
        resp = client.post(
            "/entities",
            json={"name": "Acme", "entity_type": "supplier", "notes": "important"},
        )
        eid = resp.json()["id"]

        resp = client.patch(f"/entities/{eid}", json={"notes": None})
        assert resp.status_code == 200
        assert resp.json()["notes"] is None
        assert resp.json()["name"] == "Acme"

    def test_patch_empty_body_rejected(self, client):
        resp = client.post("/entities", json={"name": "Acme"})
        eid = resp.json()["id"]

        resp = client.patch(f"/entities/{eid}", json={})
        assert resp.status_code == 400

    def test_patch_not_found(self, client):
        resp = client.patch("/entities/9999", json={"name": "X"})
        assert resp.status_code == 404

    def test_patch_leaves_other_fields(self, client):
        resp = client.post(
            "/entities",
            json={"name": "Acme", "vat_number": "BE0123456789", "notes": "keep me"},
        )
        eid = resp.json()["id"]

        resp = client.patch(f"/entities/{eid}", json={"name": "Acme Corp"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "Acme Corp"
        assert data["vat_number"] == "123456789"
        assert data["notes"] == "keep me"


# ---------------------------------------------------------------------------
# Document file attach  (issue #47)
# ---------------------------------------------------------------------------


class TestDocumentFileAttach:
    """Tests for POST /documents/{doc_id}/file."""

    @staticmethod
    def _insert_doc(doc_id="doc-no-file"):
        """Insert a document directly via the monkeypatched DB connection."""
        import komptine.db
        from komptine.utils import compute_composite_hash

        conn = komptine.db.get_connection()
        try:
            chash = compute_composite_hash("Acme", "INV-001", "2025-01-15")
            conn.execute(
                "INSERT INTO documents "
                "(id, composite_hash, document_type, supplier_or_customer, "
                " document_number, document_date, "
                " amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
                "VALUES (?, ?, 'purchase_invoice', 'Acme', 'INV-001', "
                " '2025-01-15', '1000.00', '210.00', '1210.00', 'invoice.pdf')",
                (doc_id, chash),
            )
            conn.commit()
        finally:
            conn.close()

    def test_attach_not_found(self, client):
        resp = client.post(
            "/documents/nonexistent/file",
            files={"file": ("test.pdf", b"data", "application/pdf")},
        )
        assert resp.status_code in (400, 404)

    def test_attach_storage_not_configured(self, client):
        self._insert_doc()
        resp = client.post(
            "/documents/doc-no-file/file",
            files={"file": ("test.pdf", b"data", "application/pdf")},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "File storage is not configured."


# ---------------------------------------------------------------------------
# PUT /documents/{doc_id}/vat-lines
# ---------------------------------------------------------------------------


class TestPutDocumentVatLines:
    """Tests for PUT /documents/{doc_id}/vat-lines."""

    @staticmethod
    def _register_hash(doc_id: str) -> None:
        """Pre-register a file hash in document_files."""
        from komptine.db import get_connection

        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT id FROM document_files WHERE id = ?", (doc_id,)
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO document_files (id, filename, content_type, file_size) "
                    "VALUES (?, 'invoice.pdf', 'application/pdf', 1000)",
                    (doc_id,),
                )
                conn.commit()
        finally:
            conn.close()

    def _create_doc(self, client, doc_id="abc123def456abc123def456abc123de", vat_amount="210.00"):
        self._register_hash(doc_id)
        if vat_amount != "0.00":
            vat_lines_str = f"0.21:1000.00:{vat_amount}:82"
        else:
            vat_lines_str = "0:1210.00:0:82"
        csv_content = (
            "file_hash,Filename,ID,IssueDate,InvoiceTypeCode,"
            "Supplier_PartyName,Supplier_CountryCode,"
            "TaxExclusiveAmount,TaxTotal_TaxAmount,PayableAmount,"
            "PayableAmount_currencyID,vat_lines\n"
            f"{doc_id},invoice.pdf,INV-001,15/01/2025,380,"
            f"Acme,BE,1000.00,{vat_amount},1210.00,EUR,{vat_lines_str}\n"
        )
        return client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_content.encode(), "text/csv")},
        )

    DOC_ID = "abc123def456abc123def456abc123de"
    DOC_ID_ZERO = "def456abc123def456abc123def456ab"

    def test_put_vat_lines(self, client):
        self._create_doc(client)
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == self.DOC_ID
        assert len(data["vat_lines"]) == 1
        assert data["vat_lines"][0]["vat_rate"] == "21"
        assert data["vat_lines"][0]["base_amount"] == "1000.00"

    def test_put_replaces_existing_lines(self, client):
        self._create_doc(client)
        client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "6",
                        "base_amount": "500.00",
                        "vat_amount": "30.00",
                        "vat_grid_code": "81",
                    },
                    {
                        "vat_rate": "21",
                        "base_amount": "857.14",
                        "vat_amount": "180.00",
                        "vat_grid_code": "82",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        assert len(resp.json()["vat_lines"]) == 2

    def test_put_recalculates_headline(self, client):
        """Headline amounts are always derived from VAT lines."""
        self._create_doc(client)
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "500.00",
                        "vat_amount": "105.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["amount_excl_vat"] == "500.00"
        assert data["vat_amount"] == "105.00"
        assert data["amount_incl_vat"] == "605.00"

    def test_put_not_found(self, client):
        resp = client.put(
            "/documents/nonexistent/vat-lines",
            json={"vat_lines": []},
        )
        assert resp.status_code == 404

    def test_put_invalid_decimal(self, client):
        self._create_doc(client)
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "abc",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        assert resp.status_code == 400

    def test_put_missing_grid_code_rejected(self, client):
        """VAT lines without vat_grid_code are rejected."""
        self._create_doc(client)
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                    }
                ]
            },
        )
        assert resp.status_code == 422

    def test_put_invalid_grid_code_rejected(self, client):
        """VAT lines with unknown grid codes are rejected."""
        self._create_doc(client)
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "99",
                    }
                ]
            },
        )
        assert resp.status_code == 400
        assert "99" in resp.json()["detail"]

    def test_put_empty_lines_zero_vat(self, client):
        self._create_doc(client, doc_id=self.DOC_ID_ZERO, vat_amount="0.00")
        resp = client.put(
            f"/documents/{self.DOC_ID_ZERO}/vat-lines",
            json={"vat_lines": []},
        )
        assert resp.status_code == 200
        assert resp.json()["vat_lines"] == []
        assert resp.json()["amount_incl_vat"] == "0"

    def test_insurance_correction_via_vat_lines(self, client):
        """Replacing VAT lines with 0% corrects both VAT and totals."""
        self._create_doc(client, vat_amount="210.00")
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "1210.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["vat_amount"] == "0.00"
        assert data["amount_excl_vat"] == "1210.00"
        assert data["amount_incl_vat"] == "1210.00"
        assert len(data["vat_lines"]) == 1

    def test_vat_lines_with_allocation(self, seeded_client):
        """Replacing VAT lines works even when document has allocations."""
        self._create_doc(seeded_client, vat_amount="210.00")
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BE123", "2025-01-15", "2025-01-15", "1210.00", "EUR", "Acme Corp", "test"),
        )
        bt_id = cur.lastrowid
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, ?)",
            (bt_id, self.DOC_ID, "1210.00"),
        )
        conn.commit()
        conn.close()

        resp = seeded_client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "1210.00",
                        "vat_amount": "0.00",
                        "vat_grid_code": "82",
                    }
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["vat_amount"] == "0.00"
        assert resp.json()["amount_excl_vat"] == "1210.00"

    def test_empty_lines_zeros_out_amounts(self, client):
        """Empty lines set all amounts to zero."""
        self._create_doc(client, vat_amount="210.00")
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={"vat_lines": []},
        )
        assert resp.status_code == 200
        assert resp.json()["vat_amount"] == "0"
        assert resp.json()["amount_excl_vat"] == "0"
        assert resp.json()["amount_incl_vat"] == "0"


# ---------------------------------------------------------------------------
# Sale VAT grid enforcement
# ---------------------------------------------------------------------------


class TestSaleVatGridEnforcement:
    """Verify that sale documents get rate-based vat_grid_code enforced."""

    @staticmethod
    def _register_hash(doc_id: str) -> None:
        from komptine.db import get_connection

        conn = get_connection()
        try:
            existing = conn.execute(
                "SELECT id FROM document_files WHERE id = ?", (doc_id,)
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO document_files (id, filename, content_type, file_size) "
                    "VALUES (?, 'sale.pdf', 'application/pdf', 1000)",
                    (doc_id,),
                )
                conn.commit()
        finally:
            conn.close()

    DOC_ID = "sa1e000000000000000000000000000a"

    def _import_sale(self, client, vat_lines_str="0.21:1000.00:210.00:82"):
        """Import a sale_invoice via CSV."""
        self._register_hash(self.DOC_ID)
        csv_content = (
            "file_hash,Filename,ID,IssueDate,InvoiceTypeCode,"
            "Supplier_PartyName,Supplier_CountryCode,"
            "TaxExclusiveAmount,TaxTotal_TaxAmount,PayableAmount,"
            "PayableAmount_currencyID,vat_lines\n"
            f"{self.DOC_ID},sale.pdf,SALE-001,15/01/2025,380,"
            f"Client X,BE,1000.00,210.00,1210.00,EUR,{vat_lines_str}\n"
        )
        return client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_content.encode(), "text/csv")},
        )

    def _set_sale_type(self, doc_id: str) -> None:
        """Switch document_type to sale_invoice."""
        from komptine.db import get_connection

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE documents SET document_type = 'sale_invoice' WHERE id = ?",
                (doc_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def test_csv_import_enforces_sale_grid_21(self, client):
        """CSV import with sale_invoice should override grid to 03 for 21%."""
        self._register_hash(self.DOC_ID)
        csv_content = (
            "file_hash,Filename,ID,IssueDate,InvoiceTypeCode,"
            "Supplier_PartyName,Supplier_CountryCode,"
            "TaxExclusiveAmount,TaxTotal_TaxAmount,PayableAmount,"
            "PayableAmount_currencyID,vat_lines\n"
            # InvoiceTypeCode 380 defaults to purchase; we patch after import
            f"{self.DOC_ID},sale.pdf,SALE-001,15/01/2025,380,"
            f"Client X,BE,1000.00,210.00,1210.00,EUR,0.21:1000.00:210.00:82\n"
        )
        # Default import type is purchase, so grid 82 stays. Instead, test
        # the PUT /vat-lines path on a sale document.
        client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_content.encode(), "text/csv")},
        )
        self._set_sale_type(self.DOC_ID)

        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "82",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        vl = resp.json()["vat_lines"][0]
        assert vl["vat_grid_code"] == "03"

    def test_put_vat_lines_enforces_grid_01_for_6pct(self, client):
        """6% sale should get grid 01 regardless of submitted grid."""
        self._import_sale(client, vat_lines_str="0.06:500.00:30.00:81")
        self._set_sale_type(self.DOC_ID)

        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "6",
                        "base_amount": "500.00",
                        "vat_amount": "30.00",
                        "vat_grid_code": "81",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["vat_lines"][0]["vat_grid_code"] == "01"

    def test_put_vat_lines_enforces_grid_46_for_0pct(self, client):
        """0% sale (intra-community) should get grid 46."""
        self._import_sale(client, vat_lines_str="0:1000.00:0:82")
        self._set_sale_type(self.DOC_ID)

        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "1000.00",
                        "vat_amount": "0",
                        "vat_grid_code": "82",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["vat_lines"][0]["vat_grid_code"] == "46"

    def test_autoliquidation_grid_rejects_nonzero_rate(self, client):
        """Grid 88 with vat_rate != 0 is rejected."""
        self._import_sale(client, vat_lines_str="0:500.00:0:82")
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "500.00",
                        "vat_amount": "105.00",
                        "vat_grid_code": "88",
                    },
                ]
            },
        )
        assert resp.status_code == 400
        assert "autoliquidation" in resp.json()["detail"].lower()

    def test_autoliquidation_grid_accepts_zero(self, client):
        """Grid 88 with vat_rate=0 and vat_amount=0 is accepted."""
        self._import_sale(client, vat_lines_str="0:500.00:0:82")
        resp = client.put(
            f"/documents/{self.DOC_ID}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "0",
                        "base_amount": "500.00",
                        "vat_amount": "0",
                        "vat_grid_code": "88",
                    },
                ]
            },
        )
        assert resp.status_code == 200

    def test_purchase_grid_not_overridden(self, client):
        """Purchase documents should keep their original grid code."""
        doc_id = "pu1ch00000000000000000000000000a"
        self._register_hash(doc_id)
        csv_content = (
            "file_hash,Filename,ID,IssueDate,InvoiceTypeCode,"
            "Supplier_PartyName,Supplier_CountryCode,"
            "TaxExclusiveAmount,TaxTotal_TaxAmount,PayableAmount,"
            "PayableAmount_currencyID,vat_lines\n"
            f"{doc_id},inv.pdf,PUR-001,15/01/2025,380,"
            f"Supplier Y,BE,1000.00,210.00,1210.00,EUR,0.21:1000.00:210.00:82\n"
        )
        client.post(
            "/documents/import",
            files={"file": ("test.csv", csv_content.encode(), "text/csv")},
        )

        resp = client.put(
            f"/documents/{doc_id}/vat-lines",
            json={
                "vat_lines": [
                    {
                        "vat_rate": "21",
                        "base_amount": "1000.00",
                        "vat_amount": "210.00",
                        "vat_grid_code": "82",
                    },
                ]
            },
        )
        assert resp.status_code == 200
        assert resp.json()["vat_lines"][0]["vat_grid_code"] == "82"


# ---------------------------------------------------------------------------
# API Token management
# ---------------------------------------------------------------------------


class TestApiTokens:
    """Tests for API token management."""

    def test_issue_and_validate(self, db_conn, monkeypatch, tmp_path):
        """Issue a token and validate it returns the correct username."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token, validate_bearer_token

        (tmp_path / "users.json").write_text(json.dumps({"alice": hash_password("pass1234")}))

        token_record, plaintext = issue_token(db_conn, "alice", "test-token")
        assert token_record["username"] == "alice"
        assert token_record["label"] == "test-token"
        assert token_record["revoked_at"] is None

        user = validate_bearer_token(db_conn, plaintext)
        assert user == "alice"

    def test_validate_unknown_token(self, db_conn):
        """Unknown token returns None."""
        from komptine.auth import validate_bearer_token

        assert validate_bearer_token(db_conn, "nonexistent") is None

    def test_revoke_prevents_validation(self, db_conn, monkeypatch, tmp_path):
        """Revoked token is rejected on validation."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token, revoke_token, validate_bearer_token

        (tmp_path / "users.json").write_text(json.dumps({"bob": hash_password("pass1234")}))

        token_record, plaintext = issue_token(db_conn, "bob", "ephemeral")
        revoke_token(db_conn, token_record["id"])
        assert validate_bearer_token(db_conn, plaintext) is None

    def test_issue_unknown_user_fails(self, db_conn, monkeypatch, tmp_path):
        """Issuing a token for a nonexistent user raises ValueError."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        (tmp_path / "users.json").write_text(json.dumps({}))

        from komptine.auth import issue_token

        with pytest.raises(ValueError, match="User not found"):
            issue_token(db_conn, "ghost", "lbl")

    def test_list_tokens(self, db_conn, monkeypatch, tmp_path):
        """List tokens with optional username filter."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token, list_tokens

        (tmp_path / "users.json").write_text(
            json.dumps(
                {
                    "alice": hash_password("pass1234"),
                    "bob": hash_password("pass5678"),
                }
            )
        )

        issue_token(db_conn, "alice", "a1")
        issue_token(db_conn, "bob", "b1")
        issue_token(db_conn, "alice", "a2")

        all_tokens = list_tokens(db_conn)
        assert len(all_tokens) == 3

        alice_tokens = list_tokens(db_conn, username="alice")
        assert len(alice_tokens) == 2
        assert all(t["username"] == "alice" for t in alice_tokens)

    def test_revoke_nonexistent_raises(self, db_conn):
        """Revoking a nonexistent token raises ValueError."""
        from komptine.auth import revoke_token

        with pytest.raises(ValueError, match="Token not found"):
            revoke_token(db_conn, 99999)

    def test_deleted_user_token_rejected(self, db_conn, monkeypatch, tmp_path):
        """Token is invalid if the user was removed from users.json."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        from komptine.auth import hash_password, issue_token, validate_bearer_token

        users = {"carol": hash_password("pass1234")}
        users_path = tmp_path / "users.json"
        users_path.write_text(json.dumps(users))

        _, plaintext = issue_token(db_conn, "carol", "will-be-removed")
        assert validate_bearer_token(db_conn, plaintext) == "carol"

        # Remove the user
        users_path.write_text(json.dumps({}))
        assert validate_bearer_token(db_conn, plaintext) is None

    def test_constant_time_authenticate(self, monkeypatch, tmp_path):
        """authenticate_user with unknown user doesn't short-circuit (timing guard)."""
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        import json

        (tmp_path / "users.json").write_text(json.dumps({}))

        from komptine.auth import authenticate_user

        # Should not raise, just return False
        assert authenticate_user("nonexistent", "whatever") is False


class TestBankTransactionPatch:
    """Tests for PATCH /bank/transactions/{tx_id}."""

    @staticmethod
    def _insert_tx(client):
        """Insert a bank transaction with no counterparty and return its ID."""
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BE123", "2025-01-15", "2025-01-15", "-5.00", "EUR", None, "test"),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()
        return tx_id

    @staticmethod
    def _insert_entity(client, name="KBC Bank Fees"):
        """Insert an entity and return its ID."""
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES (?, ?)",
            (name, "supplier"),
        )
        eid = cur.lastrowid
        conn.commit()
        conn.close()
        return eid

    def test_set_entity_id(self, seeded_client):
        """Set entity_id on a bank transaction."""
        tx_id = self._insert_tx(seeded_client)
        eid = self._insert_entity(seeded_client)

        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": eid},
        )
        assert resp.status_code == 200
        assert resp.json()["entity_id"] == eid

    def test_clear_entity_id(self, seeded_client):
        """Clear entity_id by setting it to null."""
        tx_id = self._insert_tx(seeded_client)
        eid = self._insert_entity(seeded_client)

        seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": eid},
        )
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": None},
        )
        assert resp.status_code == 200
        assert resp.json()["entity_id"] is None

    def test_entity_not_found(self, seeded_client):
        """Reject unknown entity_id."""
        tx_id = self._insert_tx(seeded_client)

        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": 99999},
        )
        assert resp.status_code == 400
        assert "Entity" in resp.json()["detail"]

    def test_tx_not_found(self, seeded_client):
        """404 for non-existent transaction."""
        resp = seeded_client.patch(
            "/bank/transactions/99999",
            json={"entity_id": 1},
        )
        assert resp.status_code == 404

    def test_empty_body(self, seeded_client):
        """Reject empty body with no fields to update."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={},
        )
        assert resp.status_code == 400
        assert "No fields" in resp.json()["detail"]

    def test_set_entity_learns_iban(self, seeded_client):
        """Setting entity_id auto-learns the counterparty IBAN."""
        from komptine.db import get_connection
        from komptine.entities import list_ibans

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, counterparty_account, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-01-15",
                "2025-01-15",
                "-200",
                "EUR",
                "UPSILON SA",
                fake_iban(11),
                "test",
            ),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()

        eid = self._insert_entity(seeded_client, "Upsilon")
        seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": eid},
        )

        conn = get_connection()
        ibans = list_ibans(conn, eid)
        conn.close()
        assert len(ibans) == 1
        assert ibans[0].iban == fake_iban(11)

    def test_set_entity_does_not_learn_card_iban(self, seeded_client):
        """Setting entity_id does NOT auto-learn card-payment aggregator codes."""
        from komptine.db import get_connection
        from komptine.entities import list_ibans

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, counterparty_account, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-01-15",
                "2025-01-15",
                "-50",
                "EUR",
                "EXEMPLE RIDE",
                "EUR100000001",
                "test",
            ),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()

        eid = self._insert_entity(seeded_client, "Exemple Ride")
        seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": eid},
        )

        conn = get_connection()
        ibans = list_ibans(conn, eid)
        conn.close()
        assert len(ibans) == 0

    def test_set_counterparty_name(self, seeded_client):
        """Set counterparty_name on a bank transaction."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_name": "UPSILON SA"},
        )
        assert resp.status_code == 200
        assert resp.json()["counterparty_name"] == "UPSILON SA"

    def test_set_counterparty_account(self, seeded_client):
        """Set counterparty_account on a bank transaction."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_account": fake_iban(11)},
        )
        assert resp.status_code == 200
        assert resp.json()["counterparty_account"] == fake_iban(11)

    def test_counterparty_name_auto_resolves_entity(self, seeded_client):
        """Setting counterparty_name auto-resolves entity_id via alias matching."""
        from komptine.db import get_connection

        eid = self._insert_entity(seeded_client, "Upsilon")
        conn = get_connection()
        conn.execute(
            "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, ?, ?)",
            (eid, "UPSILON SA", "manual"),
        )
        conn.commit()
        conn.close()

        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_name": "UPSILON SA"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["counterparty_name"] == "UPSILON SA"
        assert data["entity_id"] == eid

    def test_counterparty_name_no_alias_no_entity(self, seeded_client):
        """Setting counterparty_name with no matching alias leaves entity_id unset."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_name": "UNKNOWN CORP"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["counterparty_name"] == "UNKNOWN CORP"
        assert data["entity_id"] is None

    def test_counterparty_name_with_explicit_entity_skips_resolution(self, seeded_client):
        """Explicit entity_id takes precedence over alias resolution."""
        eid = self._insert_entity(seeded_client, "Manual Entity")
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_name": "SOME NAME", "entity_id": eid},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["counterparty_name"] == "SOME NAME"
        assert data["entity_id"] == eid

    def test_counterparty_name_rejected_when_already_set(self, seeded_client):
        """Cannot overwrite an existing counterparty_name."""
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BE123", "2025-01-15", "2025-01-15", "-100", "EUR", "EXISTING", "test"),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()

        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_name": "NEW NAME"},
        )
        assert resp.status_code == 400
        assert "already set" in resp.json()["detail"]

    def test_counterparty_account_rejected_when_already_set(self, seeded_client):
        """Cannot overwrite an existing counterparty_account."""
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_account, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BE123", "2025-01-15", "2025-01-15", "-100", "EUR", "BE12345", "test"),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()

        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"counterparty_account": "BE99999"},
        )
        assert resp.status_code == 400
        assert "already set" in resp.json()["detail"]

    def test_set_free_comm(self, seeded_client):
        """Set free_comm on a bank transaction with empty communication."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"free_comm": "SALAIRES SECRETARIAT SOCIAL 2025/10"},
        )
        assert resp.status_code == 200
        assert resp.json()["free_comm"] == "SALAIRES SECRETARIAT SOCIAL 2025/10"

    def test_free_comm_rejected_when_already_set(self, seeded_client):
        """Cannot overwrite an existing free_comm."""
        from komptine.db import get_connection

        conn = get_connection()
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "free_comm, import_batch) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("BE123", "2025-01-15", "2025-01-15", "-100", "EUR", "existing comm", "test"),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()

        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"free_comm": "new comm"},
        )
        assert resp.status_code == 400
        assert "already set" in resp.json()["detail"]

    def test_extra_fields_rejected(self, seeded_client):
        """Extra fields in body are rejected (model_config extra=forbid)."""
        tx_id = self._insert_tx(seeded_client)
        resp = seeded_client.patch(
            f"/bank/transactions/{tx_id}",
            json={"entity_id": 1, "amount": "999.99"},
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Bulk lock / bulk book
# ---------------------------------------------------------------------------


class TestBulkLock:
    """Tests for POST /bank/bulk-lock."""

    @staticmethod
    def _setup(client):
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES (?, ?)",
            ("BulkCo", "supplier"),
        )
        eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE999', 'EUR', '550')"
        )
        for i in range(3):
            conn.execute(
                "INSERT INTO bank_transactions "
                "(bank_account, tx_date, booking_date, amount, currency, "
                "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "BE999",
                    f"2025-01-{10 + i:02d}",
                    f"2025-01-{10 + i:02d}",
                    f"-{50 + i}.00",
                    "EUR",
                    "BulkCo",
                    f"BLK{i}",
                    "b",
                    "550",
                    eid,
                ),
            )
        tx_ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM bank_transactions WHERE entity_id = ? ORDER BY id", (eid,)
            ).fetchall()
        ]
        for tx_id in tx_ids[:2]:
            conn.execute(
                "INSERT INTO journal_entries "
                "(journal_code, entry_date, description, bank_transaction_id) "
                "VALUES (?, ?, ?, ?)",
                ("ACH", "2025-01-10", "test", tx_id),
            )
            je_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
                "VALUES (?, ?, ?, ?)",
                (je_id, "611", "50.00", "0.00"),
            )
            conn.execute(
                "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
                "VALUES (?, ?, ?, ?)",
                (je_id, "550", "0.00", "50.00"),
            )
        conn.commit()
        conn.close()
        return eid, tx_ids

    def test_bulk_lock_locks_booked_only(self, seeded_client):
        eid, tx_ids = self._setup(seeded_client)
        resp = seeded_client.post("/bank/bulk-lock", json={"entity_id": eid})
        assert resp.status_code == 200
        data = resp.json()
        assert data["locked"] == 2
        assert data["entity_id"] == eid

    def test_bulk_lock_idempotent(self, seeded_client):
        eid, _ = self._setup(seeded_client)
        seeded_client.post("/bank/bulk-lock", json={"entity_id": eid})
        resp = seeded_client.post("/bank/bulk-lock", json={"entity_id": eid})
        assert resp.json()["locked"] == 0


class TestBulkBook:
    """Tests for POST /bank/bulk-book."""

    @staticmethod
    def _setup(client):
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES (?, ?)",
            ("BookCo", "supplier"),
        )
        eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE888', 'EUR', '550')"
        )
        for i in range(2):
            conn.execute(
                "INSERT INTO bank_transactions "
                "(bank_account, tx_date, booking_date, amount, currency, "
                "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "BE888",
                    f"2025-02-{10 + i:02d}",
                    f"2025-02-{10 + i:02d}",
                    f"-{40 + i}.00",
                    "EUR",
                    "BookCo",
                    f"BK{i}",
                    "b",
                    "550",
                    eid,
                ),
            )
        conn.commit()
        conn.close()
        return eid

    def test_bulk_book(self, seeded_client):
        eid = self._setup(seeded_client)
        resp = seeded_client.post(
            "/bank/bulk-book",
            json={"entity_id": eid, "target_account": "611"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["booked"] == 2
        assert "errors" not in data

    def test_bulk_book_no_unbooked(self, seeded_client):
        eid = self._setup(seeded_client)
        seeded_client.post(
            "/bank/bulk-book",
            json={"entity_id": eid, "target_account": "611"},
        )
        resp = seeded_client.post(
            "/bank/bulk-book",
            json={"entity_id": eid, "target_account": "611"},
        )
        assert resp.json()["booked"] == 0


# ---------------------------------------------------------------------------
# Account-attribution audit trail (book / rebook / unbook)
# ---------------------------------------------------------------------------


class TestBankBookingAudit:
    """Changing a bank transaction's account attribution must be auditable."""

    @staticmethod
    def _setup(client):
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE888', 'EUR', '550')"
        )
        cur = conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, bank_ref, import_batch, account_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("BE888", "2025-02-10", "2025-02-10", "-40.00", "EUR", "BookCo", "BK0", "b", "550"),
        )
        tx_id = cur.lastrowid
        conn.commit()
        conn.close()
        return tx_id

    @staticmethod
    def _audit_rows(action):
        from komptine.db import get_connection

        conn = get_connection()
        rows = conn.execute(
            "SELECT username, entity_id, changes FROM audit_log "
            "WHERE action = ? AND entity_type = 'bank_transaction'",
            (action,),
        ).fetchall()
        conn.close()
        return rows

    def test_book_rebook_unbook_are_audited(self, seeded_client):
        import json

        tx_id = self._setup(seeded_client)

        # Book → audit row with new account, no prior account
        resp = seeded_client.post(f"/bank/transactions/{tx_id}/book", json={"account_code": "611"})
        assert resp.status_code == 200
        rows = self._audit_rows("book")
        assert len(rows) == 1
        assert rows[0]["entity_id"] == str(tx_id)
        assert json.loads(rows[0]["changes"])["account_code"] == {"old": None, "new": "611"}

        # Rebook → audit row recording old→new account
        resp = seeded_client.put(f"/bank/transactions/{tx_id}/rebook", json={"account_code": "612"})
        assert resp.status_code == 200
        rows = self._audit_rows("rebook")
        assert len(rows) == 1
        assert json.loads(rows[0]["changes"])["account_code"] == {"old": "611", "new": "612"}

        # Unbook → audit row recording removal of the attribution
        resp = seeded_client.delete(f"/bank/transactions/{tx_id}/book")
        assert resp.status_code == 200
        rows = self._audit_rows("unbook")
        assert len(rows) == 1
        assert json.loads(rows[0]["changes"])["account_code"] == {"old": "612", "new": None}


# ---------------------------------------------------------------------------
# Biztax (ISoc/VenB corporate tax return)
# ---------------------------------------------------------------------------


class TestBiztax:
    """Tests for biztax API endpoints."""

    @staticmethod
    def _setup(client):
        """Seed minimal data for biztax: journal entries for an income year.

        Uses seeded_client which already has PCMN accounts and 2025 fiscal periods.
        """
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry

        conn = get_connection()
        for code, label, kind in (("62", "Rému", "expense"), ("5500", "Banque", "asset")):
            conn.execute(
                "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
                (code, label, kind),
            )
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("130", Decimal("0"), Decimal("5000")),
                JournalEntryLine("140", Decimal("0"), Decimal("35000")),
                JournalEntryLine("100", Decimal("0"), Decimal("10000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-03-15",
            "VEN",
            "Revenue",
            [
                JournalEntryLine("400", Decimal("10000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("10000")),
            ],
        )
        conn.commit()
        conn.close()

    def test_biztax_return(self, seeded_client):
        """GET /biztax/return returns computed tax return."""
        self._setup(seeded_client)
        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        assert resp.status_code == 200
        data = resp.json()
        assert data["year"] == 2025
        assert data["assessment_year"] == 2026
        assert "cadre_i" in data
        assert "cadre_iii" in data
        assert "cadre_vii" in data
        assert "cadre_viii" in data
        assert "filing_data" in data

    def test_biztax_fill_sheet(self, seeded_client):
        """GET /biztax/fill-sheet: official codes, amounts in BizTax's format."""
        self._setup(seeded_client)
        resp = seeded_client.get("/biztax/fill-sheet", params={"year": 2025})
        assert resp.status_code == 200
        data = resp.json()
        assert data["assessment_year"] == 2026
        lines = {line["code"]: line for s in data["sections"] for line in s["lines"]}
        assert lines["1005"]["start"] == "5000,00"
        assert lines["1008"]["start"] == "35000,00"
        assert lines["1873"]["amount"] == "10000,00"
        assert any(t["tab"] == "275U" for t in data["tabs"])

    def test_biztax_xbrl_export_is_gone(self, seeded_client):
        """The placeholder XBRL BizTax rejected is no longer offered."""
        resp = seeded_client.get("/biztax/export", params={"year": 2025})
        assert resp.status_code == 404

    def test_biztax_filing_data_empty(self, seeded_client):
        """GET /biztax/filing-data returns empty dict when no data saved."""
        resp = seeded_client.get("/biztax/filing-data", params={"year": 2025})
        assert resp.status_code == 200
        assert resp.json() == {}

    def test_biztax_save_and_load_filing_data(self, seeded_client):
        """PUT then GET round-trips filing data for a section."""
        body = {"dividends": "1000.00", "liquidation_advances": "0"}
        resp = seeded_client.put(
            "/biztax/filing-data/IV",
            params={"year": 2025},
            json=body,
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"

        resp = seeded_client.get("/biztax/filing-data", params={"year": 2025})
        data = resp.json()
        assert "IV" in data
        assert data["IV"]["dividends"] == "1000.00"

    def test_biztax_filing_data_upsert(self, seeded_client):
        """PUT twice overwrites the previous data."""
        seeded_client.put(
            "/biztax/filing-data/X",
            params={"year": 2025},
            json={"va1": "500"},
        )
        seeded_client.put(
            "/biztax/filing-data/X",
            params={"year": 2025},
            json={"va1": "750", "va2": "250"},
        )
        resp = seeded_client.get("/biztax/filing-data", params={"year": 2025})
        data = resp.json()["X"]
        assert data["va1"] == "750"
        assert data["va2"] == "250"

    def test_biztax_filing_data_junk_cadre_x_is_400(self, seeded_client):
        """Section X is validated at write — junk crashed every render."""
        resp = seeded_client.put(
            "/biztax/filing-data/X",
            params={"year": 2027},
            json={"va1": "n/a"},
        )
        assert resp.status_code == 400
        assert "not a number" in resp.json()["detail"]
        resp = seeded_client.get("/biztax/filing-data", params={"year": 2027})
        assert "X" not in resp.json()

    def test_biztax_loss_deduction_block_round_trip(self, seeded_client):
        """PUT loss_deduction goes through the validating writer."""
        self._setup(seeded_client)
        resp = seeded_client.put(
            "/biztax/filing-data/loss_deduction",
            params={"year": 2025},
            json={
                "blocked": True,
                "basis": "accroissement_20pct",
                "reference": "AER AJ2026 art. 000.000.003",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"

        data = seeded_client.get("/biztax/return", params={"year": 2025}).json()
        assert data["fiscal_tax"]["loss_deduction_blocked"] is True
        assert data["fiscal_tax"]["loss_block_basis"] == "accroissement_20pct"
        assert data["fiscal_tax"]["loss_block_reference"] == "AER AJ2026 art. 000.000.003"
        assert Decimal(data["fiscal_tax"]["losses_consumed"]) == Decimal("0")

        resp = seeded_client.put(
            "/biztax/filing-data/loss_deduction",
            params={"year": 2025},
            json={"clear": True, "reason": "test correction"},
        )
        assert resp.json()["status"] == "cleared"
        data = seeded_client.get("/biztax/return", params={"year": 2025}).json()
        assert data["fiscal_tax"]["loss_deduction_blocked"] is False

    def test_biztax_loss_deduction_block_requires_a_basis(self, seeded_client):
        resp = seeded_client.put(
            "/biztax/filing-data/loss_deduction",
            params={"year": 2025},
            json={"blocked": True},
        )
        assert resp.status_code >= 400

    def test_biztax_va_majoration_round_trip(self, seeded_client):
        """PUT va_majoration goes through the validating writer."""
        self._setup(seeded_client)
        before = seeded_client.get("/biztax/return", params={"year": 2025}).json()
        isoc = before["fiscal_tax"]["computed_total"]

        resp = seeded_client.put(
            "/biztax/filing-data/va_majoration",
            params={"year": 2025},
            json={"rate_pct": "9", "basis": "taux legal annee comptable 2024"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"

        fiscal = seeded_client.get("/biztax/return", params={"year": 2025}).json()["fiscal_tax"]
        expected = (Decimal(isoc) * Decimal("0.09")).quantize(Decimal("0.01"))
        assert Decimal(fiscal["va_majoration"]["amount"]) == expected
        # The ISoc — and so the 670/450 provision — is untouched by it.
        assert fiscal["computed_total"] == isoc
        assert Decimal(fiscal["total_with_majoration"]) == Decimal(isoc) + expected

        resp = seeded_client.put(
            "/biztax/filing-data/va_majoration",
            params={"year": 2025},
            json={"clear": True, "reason": "test correction"},
        )
        assert resp.json()["status"] == "cleared"
        fiscal = seeded_client.get("/biztax/return", params={"year": 2025}).json()["fiscal_tax"]
        assert fiscal["va_majoration"]["rate"] is None
        assert Decimal(fiscal["va_majoration"]["amount"]) == Decimal("0")

    def test_biztax_va_majoration_rejects_a_bad_rate(self, seeded_client):
        resp = seeded_client.put(
            "/biztax/filing-data/va_majoration",
            params={"year": 2025},
            json={"rate_pct": "0.0675", "basis": "fraction instead of a percentage"},
        )
        assert resp.status_code == 200  # 0.0675% is a legal, if odd, percentage
        resp = seeded_client.put(
            "/biztax/filing-data/va_majoration",
            params={"year": 2025},
            json={"rate_pct": "675", "basis": "typo"},
        )
        assert resp.status_code == 400

    def test_biztax_sme_rate_round_trip(self, seeded_client):
        """PUT sme_rate goes through the validating writer."""
        self._setup(seeded_client)
        resp = seeded_client.put(
            "/biztax/filing-data/sme_rate",
            params={"year": 2025},
            json={"applies": True, "basis": "petite societe art. 1:24 CSA"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"

        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        assert stored["sme_rate"] == {
            "applies": "1",
            "basis": "petite societe art. 1:24 CSA",
            "note": "",
        }
        # The return displays the rate the tax was computed at.
        data = seeded_client.get("/biztax/return", params={"year": 2025}).json()
        assert data["cadre_viii"]["is_sme"] is True
        assert data["fiscal_tax"]["is_sme"] is True

        resp = seeded_client.put(
            "/biztax/filing-data/sme_rate",
            params={"year": 2025},
            json={"clear": True, "reason": "test correction"},
        )
        assert resp.json()["status"] == "cleared"
        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        assert "sme_rate" not in stored

    @pytest.mark.parametrize(
        "section",
        [
            "sme_rate",
            "va_majoration",
            "liberalites",
            "loss_deduction",
            "enrolled_tax",
            "car_benefit",
        ],
    )
    def test_dedicated_clear_requires_reason(self, seeded_client, section):
        resp = seeded_client.put(
            f"/biztax/filing-data/{section}", params={"year": 2025}, json={"clear": True}
        )
        assert resp.status_code == 400
        resp = seeded_client.put(
            f"/biztax/filing-data/{section}",
            params={"year": 2025},
            json={"clear": True, "reason": "test correction"},
        )
        assert resp.status_code == 200

    def test_biztax_sme_rate_rejects_junk(self, seeded_client):
        """No basis, no 'applies', and a non-boolean flag are all refused."""
        for body in ({"applies": True}, {"note": "no applies key"}, {"applies": "maybe"}):
            resp = seeded_client.put(
                "/biztax/filing-data/sme_rate", params={"year": 2025}, json=body
            )
            assert resp.status_code == 400, body
        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        assert "sme_rate" not in stored

    def test_biztax_small_company_round_trip(self, seeded_client):
        """PUT small_company goes through the audited writer; junk is refused (art. 1:24 CSA)."""
        url = "/biztax/filing-data/small_company"
        junk = ({"applies": True}, {"basis": "no applies"}, {"applies": "maybe", "basis": "x"})
        for body in junk:
            resp = seeded_client.put(url, params={"year": 2025}, json=body)
            assert resp.status_code == 400, body
        resp = seeded_client.put(
            url, params={"year": 2025}, json={"applies": True, "basis": "aucun critère dépassé"}
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"
        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        assert stored["small_company"] == {
            "applies": "1",
            "basis": "aucun critère dépassé",
            "note": "",
        }

    def test_biztax_enrolled_tax_round_trip(self, seeded_client):
        """PUT enrolled_tax stores the full AER register entry."""
        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={
                "amount": "1234.56",
                "reference": "AER test 1",
                "note": "note",
                "dispatch_date": "2023-03-07",
                "contested": True,
                "borne_amount": "1000.00",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "saved"

        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        data = stored["enrolled_tax"]
        assert data["amount"] == "1234.56"
        assert data["reference"] == "AER test 1"
        assert data["dispatch_date"] == "2023-03-07"
        assert data["contested"] is True
        assert data["borne_amount"] == "1000.00"

        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={"clear": True, "reason": "test correction"},
        )
        assert resp.json()["status"] == "cleared"
        assert (
            "enrolled_tax"
            not in seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        )

    def test_biztax_enrolled_tax_amount_update_keeps_forclusion_fields(self, seeded_client):
        """An amount-only PUT must not erase dispatch_date/contested/borne_amount.

        The API writer keeps the fields that drive aer_status instead of rebuilding
        the payload from three fields.
        """
        seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={
                "amount": "1234.56",
                "reference": "AER test 1",
                "dispatch_date": "2023-03-07",
                "contested": True,
                "borne_amount": "1000.00",
                "note": "first pass",
            },
        )
        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={"amount": "2000.00"},
        )
        assert resp.status_code == 200

        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        data = stored["enrolled_tax"]
        assert data["amount"] == "2000.00"
        assert data["reference"] == "AER test 1"  # kept
        assert data["dispatch_date"] == "2023-03-07"
        assert data["contested"] is True
        assert data["borne_amount"] == "1000.00"
        assert data["note"] == "first pass"

    def test_biztax_enrolled_tax_explicit_null_clears_one_field(self, seeded_client):
        """An explicit null/"" clears an optional field — absence keeps it."""
        seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={
                "amount": "1234.56",
                "reference": "AER test 1",
                "dispatch_date": "2023-03-07",
                "contested": True,
                "borne_amount": "1000.00",
            },
        )
        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={"dispatch_date": None, "contested": False, "borne_amount": ""},
        )
        assert resp.status_code == 200

        stored = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        data = stored["enrolled_tax"]
        assert "dispatch_date" not in data
        assert "contested" not in data
        assert "borne_amount" not in data
        assert data["amount"] == "1234.56"

    def test_biztax_enrolled_tax_rejects_incomplete_first_write(self, seeded_client):
        """amount/reference are mandatory when no entry exists yet — 400, not 500."""
        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={"note": "no amount, no reference"},
        )
        assert resp.status_code == 400

        resp = seeded_client.put(
            "/biztax/filing-data/enrolled_tax",
            params={"year": 2025},
            json={"amount": "not a number", "reference": "AER test 1"},
        )
        assert resp.status_code == 400

    def test_biztax_filing_data_missing_field_is_400(self, seeded_client):
        """A body without the mandatory key is a 400, never a KeyError 500."""
        resp = seeded_client.put(
            "/biztax/filing-data/loss_deduction",
            params={"year": 2025},
            json={"basis": "no blocked key"},
        )
        assert resp.status_code == 400
        resp = seeded_client.put(
            "/biztax/filing-data/va_majoration",
            params={"year": 2025},
            json={"basis": "no rate_pct key"},
        )
        assert resp.status_code == 400

    def test_biztax_filing_data_string_false_is_false(self, seeded_client):
        """JSON "false" must not block the loss deduction."""
        resp = seeded_client.put(
            "/biztax/filing-data/loss_deduction",
            params={"year": 2025},
            json={"blocked": "false", "basis": "not blocked"},
        )
        assert resp.status_code == 200
        data = seeded_client.get("/biztax/filing-data", params={"year": 2025}).json()
        assert data["loss_deduction"]["blocked"] is False

    def test_biztax_return_includes_filing_data(self, seeded_client):
        """GET /biztax/return includes saved filing data."""
        self._setup(seeded_client)
        seeded_client.put(
            "/biztax/filing-data/XI",
            params={"year": 2025},
            json={"precompte_mobilier": "200"},
        )
        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        data = resp.json()
        assert data["filing_data"]["XI"]["precompte_mobilier"] == "200"

    def test_biztax_return_has_cadre_vi(self, seeded_client):
        """GET /biztax/return includes cadre_vi."""
        self._setup(seeded_client)
        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        data = resp.json()
        assert "cadre_vi" in data
        vi = data["cadre_vi"]
        assert "assets" in vi
        assert "current_year_deduction" in vi
        assert "carryforward_in" in vi
        assert "deduction_used" in vi
        assert "carryforward_out" in vi

    def test_biztax_cadre_vi_with_asset(self, seeded_client):
        """Cadre VI computes investment deduction from qualifying fixed assets."""
        self._setup(seeded_client)

        from komptine.db import get_connection
        from komptine.fixed_assets import add_asset

        conn = get_connection()
        add_asset(
            conn,
            label="Laptop",
            asset_account="241",
            depreciation_account="6302",
            accumulated_account="2419",
            acquisition_date="2025-06-15",
            acquisition_cost=Decimal("2000"),
            useful_life_years=3,
            deduction_category="digital",
        )
        conn.commit()
        conn.close()

        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        data = resp.json()
        vi = data["cadre_vi"]

        assert len(vi["assets"]) == 1
        asset = vi["assets"][0]
        assert asset["label"] == "Laptop"
        assert asset["deduction_category"] == "digital"
        # Régime from 01.01.2025: the base deduction is 20 % for digital assets
        # (10 % otherwise) and needs no attestation.
        assert asset["deduction_rate"] == "20"
        assert asset["column"] == "digital"
        # 2000 * 20% = 400
        assert asset["deduction_amount"] == "400.00"
        assert vi["current_year_deduction"] == "400.00"
        assert vi["deduction_used"] == "400.00"

    def test_biztax_cadre_vi_unclassified_asset(self, seeded_client):
        """An unclassified asset is reported as such and uses the ordinary rate."""
        self._setup(seeded_client)

        from komptine.db import get_connection
        from komptine.fixed_assets import add_asset

        conn = get_connection()
        add_asset(
            conn,
            label="Office furniture",
            asset_account="240",
            depreciation_account="6302",
            accumulated_account="2409",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("5000"),
            useful_life_years=10,
        )
        conn.commit()
        conn.close()

        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        vi = resp.json()["cadre_vi"]

        assert len(vi["assets"]) == 1
        assert vi["assets"][0]["deduction_category"] is None
        assert vi["assets"][0]["deduction_rate"] == "10"
        # 5000 * 10% = 500
        assert vi["current_year_deduction"] == "500.00"

    def test_biztax_cadre_vi_carryforward(self, seeded_client):
        """Carry-forward from prior years is loaded from filing data."""
        self._setup(seeded_client)

        seeded_client.put(
            "/biztax/filing-data/VI_carryforward",
            params={"year": 2025},
            json={"carryforward_amount": "1500.00"},
        )

        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        vi = resp.json()["cadre_vi"]

        assert vi["carryforward_in"] == "1500.00"
        assert vi["total_available"] == "1500.00"
        # With 10,000 revenue and no expenses, profit is positive
        assert vi["deduction_used"] == "1500.00"
        assert vi["carryforward_out"] == "0.00"

    def test_biztax_cadre_viii_includes_investment_deduction(self, seeded_client):
        """Cadre VIII taxable base subtracts Cadre VI investment deduction."""
        self._setup(seeded_client)

        from komptine.db import get_connection
        from komptine.fixed_assets import add_asset

        conn = get_connection()
        add_asset(
            conn,
            label="Server",
            asset_account="241",
            depreciation_account="6302",
            accumulated_account="2419",
            acquisition_date="2025-04-01",
            acquisition_cost=Decimal("10000"),
            useful_life_years=5,
            deduction_category="digital",
        )
        conn.commit()
        conn.close()

        resp = seeded_client.get("/biztax/return", params={"year": 2025})
        data = resp.json()
        viii = data["cadre_viii"]

        assert "investment_deduction" in viii
        # 10000 * 13.5% = 1350
        # 10000 * 20% — the 2025 digital base rate
        assert Decimal(viii["investment_deduction"]) == Decimal("2000.00")

    def test_fixed_asset_deduction_category_via_api(self, seeded_client):
        """PATCH /fixed-assets/{id} can update deduction_category."""
        from komptine.db import get_connection
        from komptine.fixed_assets import add_asset

        conn = get_connection()
        aid = add_asset(
            conn,
            label="Test asset",
            asset_account="240",
            depreciation_account="6302",
            accumulated_account="2409",
            acquisition_date="2025-01-15",
            acquisition_cost=Decimal("3000"),
            useful_life_years=5,
        )
        conn.commit()
        conn.close()

        # Initially null (standard)
        resp = seeded_client.get(f"/fixed-assets/{aid}")
        assert resp.status_code == 200
        assert resp.json()["asset"]["deduction_category"] is None

        # Update to digital
        resp = seeded_client.patch(
            f"/fixed-assets/{aid}",
            json={"deduction_category": "digital", "reason": "software licence"},
        )
        assert resp.status_code == 200

        resp = seeded_client.get(f"/fixed-assets/{aid}")
        assert resp.json()["asset"]["deduction_category"] == "digital"

    def test_register_from_booking_never_registers_a_contra(self, seeded_client):
        """A sale through the bank debits 2409 (the furniture's depreciation):
        it is not an asset — registering it created 24099 for it."""
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry

        conn = get_connection()
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE123', 'EUR', '550')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES ('BE123', '2025-09-01', '2025-09-01', '150.00', 'Alpha NV', "
            "'REF-SALE', 'b1', '550')"
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        create_journal_entry(
            conn,
            "2025-09-01",
            "FIN",
            "Sale of furniture",
            [
                JournalEntryLine("550", Decimal("150"), Decimal("0")),
                JournalEntryLine("2409", Decimal("300"), Decimal("0")),
                JournalEntryLine("240", Decimal("0"), Decimal("450")),
            ],
            bank_transaction_id=tx_id,
        )
        conn.commit()
        conn.close()

        resp = seeded_client.post(
            "/fixed-assets/from-booking",
            json={"bank_transaction_id": tx_id, "useful_life_years": 5},
        )
        assert resp.status_code == 400
        assert "No fixed-asset account debit" in resp.json()["detail"]
        assert seeded_client.get("/accounts/24099").status_code == 404
        assert seeded_client.get("/fixed-assets/pending").json() == []


class TestFixedAssetGridFollowsTheBooks:
    """What the books capitalise is declared on grid 83; what they charge keeps its grid."""

    REGISTER = "/fixed-assets/from-booking"

    @staticmethod
    def _purchase(lines, booking, *, invoiced="2025-09-01", paid="2025-09-01") -> int:
        """An invoice of ``[(base, vat, grid)]``, paid and booked over ``[(account, amount)]``."""
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry

        iban = fake_iban(46)
        excl = sum((Decimal(base) for base, _, _ in lines), Decimal("0"))
        vat = sum((Decimal(line_vat) for _, line_vat, _ in lines), Decimal("0"))
        incl = excl + vat
        conn = get_connection()
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
            (iban,),
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES (?, ?, ?, ?, 'Alpha NV', 'REF-46', 'b1', '550')",
            (iban, paid, paid, str(-incl)),
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        create_journal_entry(
            conn,
            paid,
            "FIN",
            "Alpha NV",
            [
                JournalEntryLine(account, Decimal(amount), Decimal("0"))
                for account, amount in booking
            ]
            + [JournalEntryLine("550", Decimal("0"), incl)],
            bank_transaction_id=tx_id,
        )
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
            "amount_incl_vat, supplier_or_customer, document_number, document_date, source_file) "
            "VALUES ('inv46', 'h-inv46', 'purchase_invoice', ?, ?, ?, 'Alpha NV', 'F-46', "
            "?, 'inv46.pdf')",
            (str(excl), str(vat), str(incl), invoiced),
        )
        for base, line_vat, grid in lines:
            conn.execute(
                "INSERT INTO document_vat_lines "
                "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
                "VALUES ('inv46', '0.21', ?, ?, ?)",
                (base, line_vat, grid),
            )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, 'inv46', ?)",
            (tx_id, str(incl)),
        )
        conn.commit()
        conn.close()
        return tx_id

    @staticmethod
    def _grids() -> dict[str, Decimal]:
        """Grids 82, 83 and 59 of the third quarter of 2025."""
        from komptine.db import get_connection
        from komptine.vat import compute_vat_return

        conn = get_connection()
        try:
            grids = compute_vat_return(conn, 2025, 3).grids
            return {grid: grids[grid] for grid in ("82", "83", "59")}
        finally:
            conn.close()

    @staticmethod
    def _note_ties(client) -> bool:
        checks = client.get("/audit?year=2025").json()["checks"]
        return next(c for c in checks if c["name"] == "Fixed-asset note vs balance sheet")["passed"]

    def test_a_laptop_and_small_tools_on_one_invoice(self, seeded_client):
        """The laptop is capitalised on 240 (grid 83), the tools charged on 6122 (grid 82)."""
        tx_id = self._purchase(
            [("1500.00", "315.00", "83"), ("100.00", "21.00", "82")],
            [("240", "1815.00"), ("6122", "121.00")],
        )

        resp = seeded_client.post(
            self.REGISTER, json={"bank_transaction_id": tx_id, "useful_life_years": 3}
        )
        assert resp.status_code == 201, resp.text
        asset = seeded_client.get(f"/fixed-assets/{resp.json()['id']}").json()["asset"]
        assert Decimal(asset["acquisition_cost"]) == Decimal("1815.00")
        assert Decimal(asset["net_acquisition_cost"]) == Decimal("1500.00")
        # The register and the balance sheet agree, and nothing is left to register.
        assert self._note_ties(seeded_client)
        assert seeded_client.get("/fixed-assets/pending").json() == []
        # Each line is declared on its own grid.
        assert self._grids() == {
            "82": Decimal("100.00"),
            "83": Decimal("1500.00"),
            "59": Decimal("336.00"),
        }

    def test_equipment_read_on_82_and_capitalised_goes_to_83(self, seeded_client):
        """A chair at 600.00 read on grid 82 and booked on 240: refused with its reason,
        then registered once its line is on 83. No VAT moves."""
        tx_id = self._purchase([("600.00", "126.00", "82")], [("240", "726.00")])
        body = {"bank_transaction_id": tx_id, "useful_life_years": 3}

        resp = seeded_client.post(self.REGISTER, json=body)
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "document inv46: 726.00 on grid 82" in detail
        assert "n° 155 and 156" in detail
        before = self._grids()

        line = {
            "vat_rate": "21",
            "base_amount": "600.00",
            "vat_amount": "126.00",
            "vat_grid_code": "83",
        }
        put = seeded_client.put("/documents/inv46/vat-lines", json={"vat_lines": [line]})
        assert put.status_code == 200, put.text
        assert seeded_client.post(self.REGISTER, json=body).status_code == 201

        after = self._grids()
        assert (before["82"], before["83"]) == (Decimal("600.00"), Decimal("0"))
        assert (after["82"], after["83"]) == (Decimal("0"), Decimal("600.00"))
        assert before["59"] == after["59"] == Decimal("126.00")
        assert self._note_ties(seeded_client)

    def test_the_same_equipment_charged_to_the_year_stays_on_82(self, seeded_client):
        """The other way out: the payment rebooked on a charge, and no asset."""
        tx_id = self._purchase([("600.00", "126.00", "82")], [("240", "726.00")])

        resp = seeded_client.put(
            f"/bank/transactions/{tx_id}/rebook", json={"account_code": "6122"}
        )
        assert resp.status_code == 200, resp.text
        assert seeded_client.get("/fixed-assets/pending").json() == []
        assert self._grids() == {
            "82": Decimal("600.00"),
            "83": Decimal("0"),
            "59": Decimal("126.00"),
        }
        assert self._note_ties(seeded_client)

    def test_an_invoice_of_a_closed_year_is_taken_as_declared(self, seeded_client):
        """Invoiced in December 2024 on grid 82, paid and capitalised in January 2025.

        Once 2024 is closed neither way out is left: the line cannot move, nor the
        payment be rebooked. The asset is registered with the grid as it was declared.
        """
        from komptine.db import get_connection
        from komptine.year_close import close_year

        tx_id = self._purchase(
            [("600.00", "126.00", "82")],
            [("240", "726.00")],
            invoiced="2024-12-20",
            paid="2025-01-10",
        )
        body = {"bank_transaction_id": tx_id, "useful_life_years": 3}
        assert seeded_client.post(self.REGISTER, json=body).status_code == 400

        conn = get_connection()
        close_year(conn, 2024, "agent", force_warnings=True)
        conn.commit()
        conn.close()
        line = {
            "vat_rate": "21",
            "base_amount": "600.00",
            "vat_amount": "126.00",
            "vat_grid_code": "83",
        }
        put = seeded_client.put("/documents/inv46/vat-lines", json={"vat_lines": [line]})
        assert put.status_code == 400
        rebook = seeded_client.put(
            f"/bank/transactions/{tx_id}/rebook", json={"account_code": "6122"}
        )
        assert rebook.status_code == 400

        resp = seeded_client.post(self.REGISTER, json=body)
        assert resp.status_code == 201, resp.text
        asset = seeded_client.get(f"/fixed-assets/{resp.json()['id']}").json()["asset"]
        assert Decimal(asset["net_acquisition_cost"]) == Decimal("600.00")
        assert self._note_ties(seeded_client)


class TestFiledYearAllocationGuard:
    """BNB-filed-year guards: POST /match/manual and POST .../link-document."""

    @staticmethod
    def _seed_match_pair(mark_filed=True):
        """Entity + 2026 bank TX + document dated 2024; optionally 2024 BNB-filed."""
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES ('Exemple Consulting', 'supplier')"
        )
        eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, bank_ref, import_batch, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2026-01-12",
                "2026-01-12",
                "-363.00",
                "EUR",
                "Exemple Consulting",
                "REF_IOTA",
                "test",
                eid,
            ),
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_exemple_2024",
                "hash_iota",
                "purchase_invoice",
                "Exemple Consulting",
                "F2024-101",
                "2024-11-15",
                "300.00",
                "63.00",
                "363.00",
                "iota.pdf",
                eid,
            ),
        )
        if mark_filed:
            conn.execute(
                "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
                "VALUES (2024, '2025-07-31T00:00:00', 'test')"
            )
        conn.commit()
        conn.close()
        return tx_id

    def test_match_manual_blocked(self, seeded_client):
        tx_id = self._seed_match_pair()
        resp = seeded_client.post(
            "/match/manual",
            json={"bank_tx_id": tx_id, "document_id": "doc_exemple_2024"},
        )
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "BNB-filed year 2024" in detail
        assert "2024-11-15" in detail

    def test_match_manual_override(self, seeded_client):
        tx_id = self._seed_match_pair()
        resp = seeded_client.post(
            "/match/manual",
            json={
                "bank_tx_id": tx_id,
                "document_id": "doc_exemple_2024",
                "allow_filed_year": True,
                "reason": "Facture 2024 payée en 2026, correction voulue",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "matched"
        assert resp.json()["allocated_amount"] == "363.00"

    def test_match_manual_not_filed_allowed(self, seeded_client):
        tx_id = self._seed_match_pair(mark_filed=False)
        resp = seeded_client.post(
            "/match/manual",
            json={"bank_tx_id": tx_id, "document_id": "doc_exemple_2024"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "matched"

    @staticmethod
    def _seed_od_entry_and_doc(seeded_client, mark_filed=True):
        """OD entry (2026) + unallocated document; optionally 2024 BNB-filed."""
        from komptine.db import get_connection

        resp = seeded_client.post(
            "/journal/entries",
            json={
                "date": "2026-01-31",
                "journal_code": "OD",
                "description": "Facture à recevoir",
                "lines": [
                    {"account_code": "100", "debit": "363.00", "credit": "0"},
                    {"account_code": "550", "debit": "0", "credit": "363.00"},
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        entry_id = resp.json()["entry_id"]

        conn = get_connection()
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_edl_2024",
                "hash_edl",
                "purchase_invoice",
                "Exemple Consulting",
                "F2024-102",
                "2024-11-15",
                "300.00",
                "63.00",
                "363.00",
                "edl.pdf",
            ),
        )
        if mark_filed:
            conn.execute(
                "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
                "VALUES (2024, '2025-07-31T00:00:00', 'test')"
            )
        conn.commit()
        conn.close()
        return entry_id

    def test_link_document_blocked_filed_vat_date(self, seeded_client):
        entry_id = self._seed_od_entry_and_doc(seeded_client)
        resp = seeded_client.post(
            f"/journal/entries/{entry_id}/link-document",
            json={"document_id": "doc_edl_2024", "vat_date": "2024-11-15"},
        )
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert "BNB-filed year 2024" in detail
        assert "2024-11-15" in detail

        from komptine.db import get_connection

        conn = get_connection()
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM entry_document_links WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()["n"]
        conn.close()
        assert n == 0

    def test_link_document_override(self, seeded_client):
        entry_id = self._seed_od_entry_and_doc(seeded_client)
        resp = seeded_client.post(
            f"/journal/entries/{entry_id}/link-document",
            json={
                "document_id": "doc_edl_2024",
                "vat_date": "2024-11-15",
                "allow_filed_year": True,
                "reason": "Facture 2024 payée en 2026, correction voulue",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["allocated_amount"] == "363.00"

    def test_link_document_open_year_vat_date_allowed(self, seeded_client):
        """A vat_date in an open year is fine even when the doc is dated in a filed year."""
        entry_id = self._seed_od_entry_and_doc(seeded_client)
        resp = seeded_client.post(
            f"/journal/entries/{entry_id}/link-document",
            json={"document_id": "doc_edl_2024", "vat_date": "2026-01-31"},
        )
        assert resp.status_code == 201

    def test_link_document_not_filed_allowed(self, seeded_client):
        entry_id = self._seed_od_entry_and_doc(seeded_client, mark_filed=False)
        resp = seeded_client.post(
            f"/journal/entries/{entry_id}/link-document",
            json={"document_id": "doc_edl_2024", "vat_date": "2024-11-15"},
        )
        assert resp.status_code == 201


class TestIntegrityWaiverDeleteReason:
    """DELETE /fiscal-periods/integrity-waiver/{id} demands a reason and audits it.

    Deleting a waiver makes a closed year's snapshot difference count again in
    ``is_clean``: a decision whose author and reason belong in the audit trail.
    """

    @staticmethod
    def _waiver(seeded_client) -> int:
        resp = seeded_client.post(
            "/fiscal-periods/integrity-waiver",
            json={
                "year": 2025,
                "section": "pnl",
                "account_or_grid": "6110",
                "snapshot_value": "100.00",
                "computed_value": "110.00",
                "delta": "10.00",
                "waiver_type": "accepted",
                "reason": "Arrondi",
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["id"]

    @pytest.mark.parametrize("body", [None, {"reason": "   "}])
    def test_a_missing_or_blank_reason_is_refused(self, seeded_client, body):
        from komptine.db import get_connection

        waiver_id = self._waiver(seeded_client)
        resp = seeded_client.request(
            "DELETE", f"/fiscal-periods/integrity-waiver/{waiver_id}", json=body
        )
        assert resp.status_code == 400
        assert "reason" in resp.json()["detail"]
        conn = get_connection()
        assert conn.execute("SELECT COUNT(*) FROM integrity_waivers").fetchone()[0] == 1
        conn.close()

    def test_the_reason_and_the_user_reach_the_audit_trail(self, seeded_client):
        import json

        from komptine.db import get_connection

        waiver_id = self._waiver(seeded_client)
        resp = seeded_client.request(
            "DELETE",
            f"/fiscal-periods/integrity-waiver/{waiver_id}",
            json={"reason": "Écart expliqué par une écriture"},
        )
        assert resp.status_code == 200, resp.text
        conn = get_connection()
        rows = conn.execute(
            "SELECT username, action, changes FROM audit_log "
            "WHERE entity_type = 'integrity_waiver' AND entity_id = ? ORDER BY id",
            (str(waiver_id),),
        ).fetchall()
        conn.close()
        assert [(r["username"], r["action"]) for r in rows] == [
            ("system", "create"),
            ("system", "delete"),
        ]
        assert json.loads(rows[1]["changes"])["reason"] == "Écart expliqué par une écriture"


class TestUnlinkAllocationReason:
    """DELETE /match/allocation/{id} demands a reason and records it both sides.

    Unlinking un-documents a payment and withdraws that document's VAT from the
    computed return, so it is a decision in the sense of
    ``audit.require_audit_identity`` — the same posture as void/unvoid/
    mark-duplicate. Before this the route logged under
    ``entity_type="allocation"`` with the *bank transaction*'s id, a pair no
    audit-log reader queries, and never recorded a reason at all.
    """

    @staticmethod
    def _seed_allocation(seeded_client):
        """Entity + 2026 bank TX + same-year document, matched. Returns alloc id."""
        from komptine.db import get_connection

        conn = get_connection()
        conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Unlink BV', 'supplier')")
        eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, bank_ref, import_batch, entity_id) "
            "VALUES ('BE999', '2026-03-02', '2026-03-02', '-121.00', 'EUR', "
            "'Unlink BV', 'REF_UNLINK', 'test', ?)",
            (eid,),
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES ('doc_unlink_001', 'hash_unlink', 'purchase_invoice', 'Unlink BV', "
            "'F2026-1', '2026-03-01', '100.00', '21.00', '121.00', 'unlink.pdf', ?)",
            (eid,),
        )
        conn.commit()
        conn.close()

        resp = seeded_client.post(
            "/match/manual",
            json={"bank_tx_id": tx_id, "document_id": "doc_unlink_001"},
        )
        assert resp.status_code == 200, resp.text

        conn = get_connection()
        alloc_id = conn.execute(
            "SELECT id FROM allocations WHERE bank_transaction_id = ?", (tx_id,)
        ).fetchone()["id"]
        conn.close()
        return tx_id, alloc_id

    def test_missing_body_is_rejected(self, seeded_client):
        _, alloc_id = self._seed_allocation(seeded_client)
        resp = seeded_client.request("DELETE", f"/match/allocation/{alloc_id}")
        assert resp.status_code == 400
        assert "reason" in resp.json()["detail"]

    def test_blank_reason_is_rejected(self, seeded_client):
        _, alloc_id = self._seed_allocation(seeded_client)
        resp = seeded_client.request(
            "DELETE", f"/match/allocation/{alloc_id}", json={"reason": "   "}
        )
        assert resp.status_code == 400

    def test_rejected_unlink_leaves_the_allocation_intact(self, seeded_client):
        from komptine.db import get_connection

        _, alloc_id = self._seed_allocation(seeded_client)
        seeded_client.request("DELETE", f"/match/allocation/{alloc_id}")

        conn = get_connection()
        remaining = conn.execute(
            "SELECT COUNT(*) AS cnt FROM allocations WHERE id = ?", (alloc_id,)
        ).fetchone()["cnt"]
        conn.close()
        assert remaining == 1

    def test_reason_reaches_both_audit_rows(self, seeded_client):
        import json

        from komptine.db import get_connection

        tx_id, alloc_id = self._seed_allocation(seeded_client)
        resp = seeded_client.request(
            "DELETE",
            f"/match/allocation/{alloc_id}",
            json={"reason": "Amsterdam charge, London invoice"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["document_id"] == "doc_unlink_001"

        conn = get_connection()
        rows = conn.execute(
            "SELECT entity_type, entity_id, changes FROM audit_log "
            "WHERE action = 'allocation_delete' ORDER BY entity_type"
        ).fetchall()
        conn.close()

        assert [(r["entity_type"], r["entity_id"]) for r in rows] == [
            ("bank_transaction", str(tx_id)),
            ("document", "doc_unlink_001"),
        ]
        for row in rows:
            assert json.loads(row["changes"])["reason"] == "Amsterdam charge, London invoice"


class TestWageWaiverRevokeGuard:
    """DELETE /wage-reconciliation/waiver/{id} must not reach a no-payroll declaration."""

    def _declare(self, client):
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry
        from komptine.year_close import declare_no_payroll_year

        conn = get_connection()
        for code, label, kind in (("62", "Rému", "expense"), ("5500", "Banque", "asset")):
            conn.execute(
                "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
                (code, label, kind),
            )
        create_journal_entry(
            conn,
            "2024-01-15",
            "FIN",
            "Bank: Exemple",
            [
                JournalEntryLine("62", Decimal("400.00"), Decimal("0")),
                JournalEntryLine("5500", Decimal("0"), Decimal("400.00")),
            ],
        )
        conn.commit()
        waiver_id = declare_no_payroll_year(
            conn, 2024, explanation="No staff in 2024", validated_by="tester"
        )
        conn.close()
        return waiver_id

    def test_generic_revoke_route_refuses_the_declaration(self, seeded_client):
        from komptine.db import get_connection
        from komptine.year_close import load_no_payroll_declaration

        waiver_id = self._declare(seeded_client)

        resp = seeded_client.delete(f"/wage-reconciliation/waiver/{waiver_id}")
        assert resp.status_code == 400, resp.text
        detail = resp.json()["detail"]
        assert "no-payroll declaration" in detail
        assert "/wage-reconciliation/no-payroll/2024" in detail

        conn = get_connection()
        still_there = load_no_payroll_declaration(conn, 2024)
        conn.close()
        assert still_there is not None

    def test_dedicated_route_withdraws_it(self, seeded_client):
        from komptine.db import get_connection
        from komptine.year_close import load_no_payroll_declaration

        self._declare(seeded_client)

        resp = seeded_client.delete("/wage-reconciliation/no-payroll/2024")
        assert resp.status_code == 200, resp.text

        conn = get_connection()
        gone = load_no_payroll_declaration(conn, 2024)
        conn.close()
        assert gone is None


@pytest.mark.parametrize("scoped", [False, True])
def test_matching_stream_matches_preview_with_warnings_ambiguity_and_capacity(
    seeded_client, scoped
):
    """The streamed preview uses the same proposals, including the final ambiguity update."""
    import json

    from komptine.db import get_connection
    from komptine.matching import _create_allocation

    conn = get_connection()
    entity = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'supplier') RETURNING id"
    ).fetchone()[0]

    def doc(doc_id, amount, day):
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
            "entity_id, document_number) "
            "VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, '0', ?, 'synthetic.pdf', ?, ?)",
            (doc_id, doc_id, day, amount, amount, entity, doc_id),
        )

    def tx(ref, amount):
        return conn.execute(
            "INSERT INTO bank_transactions (bank_account, currency, tx_date, booking_date, "
            "amount, counterparty_name, bank_ref, import_batch, account_code, entity_id) "
            "VALUES ('test', 'EUR', '2025-07-01', '2025-07-01', ?, 'Alpha NV', ?, "
            "'test', '550', ?) RETURNING id",
            (amount, ref, entity),
        ).fetchone()[0]

    tx("resolve", "-100")
    doc("old", "100", "2025-01-01")
    doc("recent", "100", "2025-06-15")
    tx("ambiguous", "-200")
    doc("amb1", "200", "2025-06-10")
    doc("amb2", "200", "2025-06-11")
    comm_tx = tx("structured-tie", "-400")
    doc("comm1", "400", "2025-06-15")
    doc("comm2", "400", "2025-06-16")
    reference = "+++123/4567/89002+++"
    conn.execute(
        "UPDATE bank_transactions SET structured_comm = ? WHERE id = ?", (reference, comm_tx)
    )
    conn.execute(
        "UPDATE documents SET structured_comm = ? WHERE id IN ('comm1', 'comm2')", (reference,)
    )
    capacity_tx = tx("capacity", "-300")
    doc("replacement", "300", "2025-06-15")
    doc("allocated", "298", "2025-06-15")
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 2, '2025-07-20', '{}')"
    )
    conn.commit()
    _create_allocation(conn, capacity_tx, "allocated", Decimal("298"))
    conn.commit()
    conn.close()

    params = {"entity_id": entity} if scoped else {}
    preview = seeded_client.post("/match/auto", params=params).json()
    response = seeded_client.post("/match/auto-stream", params=params)
    assert response.status_code == 200
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    results = {e["strategy"]: e for e in events if e["event"] == "strategy_done"}
    update = next(e for e in events if e["event"] == "ambiguity_update")
    assert any(a["document_id"] == "recent" for a in results["entity_amount"]["ambiguous"])
    assert all(a["document_id"] != "recent" for a in update["ambiguous"])
    results[update["strategy"]]["ambiguous"] = update["ambiguous"]
    results[update["strategy"]]["ambiguous_reverse"] = update["ambiguous_reverse"]
    done = next(e for e in events if e["event"] == "done")
    for key in ("matches", "ambiguous", "ambiguous_reverse", "warnings"):
        actual = [item for result in results.values() for item in result[key]]
        if key == "warnings":
            actual.extend(done["doc_warnings"])
        assert sorted(actual, key=str) == sorted(preview[key], key=str)
    assert any("VAT-period bleed" in w["text"] for w in preview["warnings"])
    assert any(m["match_type"] == "replacement" for m in preview["matches"])
    assert preview["ambiguous"]
    comm_choices = [a for a in preview["ambiguous"] if a["bank_tx_id"] == comm_tx]
    assert {a["document_id"] for a in comm_choices} == {"comm1", "comm2"}
    assert len(comm_choices) == 2
    assert all(a["document_id"] != "recent" for a in preview["ambiguous"])


def test_entity_stream_not_blocked_by_unrelated_unmapped_counterparty(seeded_client):
    """« Run for entity » streams its match although another TX has no entity (93ae65e0)."""
    import json

    from komptine.db import get_connection

    conn = get_connection()
    entity = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'supplier') RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id, "
        "document_number) "
        "VALUES ('alpha1', 'alpha1', 'purchase_invoice', 'Alpha NV', '2025-06-15', '100', "
        "'0', '100', 'synthetic.pdf', ?, 'A-1')",
        (entity,),
    )
    for ref, day, name, entity_id in (
        ("alpha", "2025-07-01", "Alpha NV", entity),
        ("other", "2024-07-01", "Beta BV", None),
    ):
        conn.execute(
            "INSERT INTO bank_transactions (bank_account, currency, tx_date, booking_date, "
            "amount, counterparty_name, bank_ref, import_batch, account_code, entity_id) "
            "VALUES ('test', 'EUR', ?, ?, '-100', ?, ?, 'test', '550', ?)",
            (day, day, name, ref, entity_id),
        )
    conn.commit()
    conn.close()

    def events(params):
        text = seeded_client.post("/match/auto-stream", params=params).text
        return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]

    scoped = events({"entity_id": entity})
    assert not [e for e in scoped if e["event"] == "error"]
    matched = [m for e in scoped if e["event"] == "strategy_done" for m in e["matches"]]
    assert [m["document_id"] for m in matched] == ["alpha1"]
    # Unscoped, the unmapped counterparty still blocks the run.
    assert [e["event"] for e in events({})] == ["error"]
