"""Editing a document's fields: the checks PATCH and apply-reparse share.

``PATCH /documents/{id}`` changed ``document_date``, ``document_type``, ``entity_id``
and ``currency`` with no closed-year check (only its ``vat_lines`` branch was
guarded), accepted ``"2025-3-1"`` as a date, let a purchase with grid-82 lines become
a ``sale_invoice``, and answered 500 on an unknown type. ``apply-reparse`` guarded only
the old date and wrote its field updates with no audit row.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from tests.dbtemplate import apply_schema

CLOSED, OPEN = "d" * 32, "e" * 32


@pytest.fixture
def connect(tmp_path, monkeypatch):
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.execute("INSERT INTO entities (id, name, entity_type) VALUES (1, 'Alpha NV', 'supplier')")
    seed.execute("INSERT INTO entities (id, name, entity_type) VALUES (2, 'Beta SRL', 'supplier')")
    for doc_id, day in ((CLOSED, "2024-06-30"), (OPEN, "2025-03-01")):
        seed.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
            "VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, '100.00', '21.00', '121.00', "
            "'x.pdf', 1)",
            (doc_id, f"ch-{doc_id}", f"F-{doc_id[:2]}", day),
        )
        seed.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.21', '100.00', '21.00', '82')",
            (doc_id,),
        )
    seed.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) "
        "VALUES (2024, '2025-03-01T00:00:00', 'marie', '{}', '{}', '[]', '{}')"
    )
    seed.commit()
    seed.close()
    for target in ("komptine.db.get_connection", "komptine.api.get_connection"):
        monkeypatch.setattr(target, _connect)
    return _connect


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _field(connect, doc_id: str, column: str):
    conn = connect()
    try:
        return conn.execute(f"SELECT {column} FROM documents WHERE id = ?", (doc_id,)).fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("document_date", "2024-07-01"),
        ("document_type", "receipt"),
        ("entity_id", 2),
        ("currency", "USD"),
    ],
)
def test_a_closed_years_figures_cannot_be_patched(client, connect, field, value):
    before = _field(connect, CLOSED, field)
    response = client.patch(f"/documents/{CLOSED}", json={field: value})
    assert response.status_code == 400, response.text
    assert _field(connect, CLOSED, field) == before


def test_a_document_cannot_be_moved_into_a_closed_year(client, connect):
    response = client.patch(f"/documents/{OPEN}", json={"document_date": "2024-12-31"})
    assert response.status_code == 400, response.text
    assert _field(connect, OPEN, "document_date") == "2025-03-01"


def test_a_closed_years_description_can_still_be_corrected(client, connect):
    response = client.patch(f"/documents/{CLOSED}", json={"description": "Entretien annuel"})
    assert response.status_code == 200, response.text
    assert _field(connect, CLOSED, "description") == "Entretien annuel"


def test_a_date_must_be_iso(client, connect):
    response = client.patch(f"/documents/{OPEN}", json={"document_date": "2025-3-1"})
    assert response.status_code == 400
    assert "YYYY-MM-DD" in response.json()["detail"]
    assert _field(connect, OPEN, "document_date") == "2025-03-01"


def test_an_unknown_type_is_a_400_not_a_500(client):
    response = client.patch(f"/documents/{OPEN}", json={"document_type": "bon_de_commande"})
    assert response.status_code == 400
    assert "Invalid document_type" in response.json()["detail"]


def test_a_purchase_with_purchase_grids_cannot_become_a_sale_alone(client, connect):
    response = client.patch(f"/documents/{OPEN}", json={"document_type": "sale_invoice"})
    assert response.status_code == 400
    assert "grid 82" in response.json()["detail"]
    assert _field(connect, OPEN, "document_type") == "purchase_invoice"


def test_apply_reparse_refuses_a_new_date_in_a_closed_year(client, connect):
    response = client.post(f"/documents/{OPEN}/apply-reparse", json={"document_date": "2024-12-31"})
    assert response.status_code == 400, response.text
    assert _field(connect, OPEN, "document_date") == "2025-03-01"


def test_apply_reparse_audits_its_field_updates(client, connect):
    response = client.post(f"/documents/{OPEN}/apply-reparse", json={"document_number": "F-77"})
    assert response.status_code == 200, response.text
    conn = connect()
    row = conn.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type = 'document' AND entity_id = ?",
        (OPEN,),
    ).fetchone()
    conn.close()
    changes = json.loads(row["changes"])
    assert changes["document_number"] == {"old": "F-ee", "new": "F-77"}
    assert changes["source"]["new"] == "apply-reparse"
