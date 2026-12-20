"""The matching page's writes.

``POST /match/apply-selected`` applies the pairs a user ticked on
``/dashboard/matching``. A replacement first unlinks the payment's current
documents; a refused pair does not leave the payment undocumented: each selected match
is all-or-nothing.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine.api import create_app
from komptine.exceptions import ValidationError
from komptine.matching import _create_allocation, manual_match
from tests.dbtemplate import apply_schema

TX = 1
ALPHA, BETA = 1, 2


def _connect(db_file):
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _document(conn, doc_id: str, entity_id: int | None, name: str, amount: str, day: str) -> None:
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'purchase_invoice', ?, ?, ?, ?, '0.00', ?, ?, ?)",
        (
            doc_id,
            f"ch-{doc_id}",
            name,
            f"F-{doc_id}",
            day,
            amount,
            amount,
            f"{doc_id}.pdf",
            entity_id,
        ),
    )


def _payment(conn, tx_id: int, day: str, amount: str) -> None:
    """A payment to Alpha NV from the company's bank account."""
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
        " import_batch, account_code, entity_id) "
        "VALUES (?, 'BE123', ?, ?, ?, 'Alpha NV', ?, 'b1', '550', ?)",
        (tx_id, day, day, amount, f"R{tx_id}", ALPHA),
    )


@pytest.fixture
def db_file(tmp_path):
    """A payment of 100.00 to Alpha NV, Alpha's invoice d1 and Beta SRL's invoice d2."""
    path = tmp_path / "matching.db"
    conn = _connect(path)
    apply_schema(conn)
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('550', 'Banque', 'asset')"
    )
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, 'Alpha NV', 'supplier')", (ALPHA,)
    )
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, 'Beta SRL', 'supplier')", (BETA,)
    )
    _payment(conn, TX, "2025-03-10", "-100.00")
    _document(conn, "d1", ALPHA, "Alpha NV", "100.00", "2025-03-01")
    _document(conn, "d2", BETA, "Beta SRL", "100.00", "2025-03-02")
    conn.commit()
    manual_match(conn, TX, "d1")
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def client(db_file, monkeypatch):
    def fake(*_args, **_kwargs):
        return _connect(db_file)

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    with TestClient(create_app()) as c:
        yield c


def _apply(client, **match):
    response = client.post("/match/apply-selected", json={"matches": [match]})
    assert response.status_code == 200, response.text
    return response.json()


def _links(db_file) -> list[str]:
    conn = _connect(db_file)
    try:
        return [
            r["document_id"]
            for r in conn.execute(
                "SELECT document_id FROM allocations WHERE bank_transaction_id = ? ORDER BY id",
                (TX,),
            )
        ]
    finally:
        conn.close()


def _count(db_file, sql: str, *params) -> int:
    conn = _connect(db_file)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def test_a_refused_replacement_keeps_the_old_link(client, db_file):
    result = _apply(
        client, bank_tx_id=TX, document_id="d2", amount="100.00", match_type="replacement"
    )

    assert result["applied"] == 0
    assert "Entity mismatch" in result["errors"][0]
    assert _links(db_file) == ["d1"]
    assert _count(db_file, "SELECT COUNT(*) FROM audit_log WHERE action = 'allocation_delete'") == 0


def test_a_survivor_that_is_neither_entity_is_refused_and_merges_nothing(client, db_file):
    result = _apply(
        client,
        bank_tx_id=TX,
        document_id="d2",
        amount="100.00",
        match_type="replacement",
        entity_survivor=999,
    )

    assert result["applied"] == 0
    assert "neither the bank TX entity" in result["errors"][0]
    assert _links(db_file) == ["d1"]
    assert _count(db_file, "SELECT COUNT(*) FROM entities WHERE id IN (?, ?)", ALPHA, BETA) == 2


def test_a_replacement_with_a_valid_survivor_relinks_and_merges(client, db_file):
    result = _apply(
        client,
        bank_tx_id=TX,
        document_id="d2",
        amount="100.00",
        match_type="replacement",
        entity_survivor=ALPHA,
    )

    assert result == {"applied": 1, "errors": []}
    assert _links(db_file) == ["d2"]
    assert _count(db_file, "SELECT COUNT(*) FROM entities WHERE id = ?", BETA) == 0
    assert _count(db_file, "SELECT COUNT(*) FROM audit_log WHERE action = 'allocation_delete'") == 2


def test_an_amount_above_the_remaining_one_is_refused(client, db_file):
    conn = _connect(db_file)
    _document(conn, "d3", ALPHA, "Alpha NV", "500.00", "2025-03-03")
    conn.commit()
    conn.close()

    result = _apply(
        client, bank_tx_id=TX, document_id="d3", amount="100.02", match_type="replacement"
    )

    assert result["applied"] == 0
    assert "unallocated" in result["errors"][0]
    assert _links(db_file) == ["d1"]


def test_the_matches_before_a_refused_one_stay_applied(client, db_file):
    conn = _connect(db_file)
    _payment(conn, 2, "2025-03-12", "-40.00")
    _document(conn, "d4", ALPHA, "Alpha NV", "40.00", "2025-03-04")
    conn.commit()
    conn.close()

    response = client.post(
        "/match/apply-selected",
        json={
            "matches": [
                {"bank_tx_id": 2, "document_id": "d4", "amount": "40.00"},
                {
                    "bank_tx_id": TX,
                    "document_id": "d2",
                    "amount": "100.00",
                    "match_type": "replacement",
                },
            ]
        },
    )

    assert response.json()["applied"] == 1
    assert _count(db_file, "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id = 2") == 1
    assert _links(db_file) == ["d1"]


@pytest.mark.parametrize(
    ("bank_amount", "doc_amount", "refused_side"),
    [("-121.00", "500.00", "Bank transaction"), ("-500.00", "121.00", "Document")],
)
def test_the_choke_point_ceilings_refuse_beyond_the_tolerance(
    db_file, bank_amount, doc_amount, refused_side
):
    """Each side's remaining amount bounds an allocation, within 0.01."""
    conn = _connect(db_file)
    _payment(conn, 3, "2025-03-15", bank_amount)
    _document(conn, "d5", ALPHA, "Alpha NV", doc_amount, "2025-03-05")
    conn.commit()

    with pytest.raises(ValidationError, match=f"{refused_side} .* has only 121.00 unallocated"):
        _create_allocation(conn, 3, "d5", Decimal("121.02"))
    _create_allocation(conn, 3, "d5", Decimal("121.01"))  # within the tolerance
    conn.close()


# A ticked pair goes through ``_reconcile_entities_for_match`` before the allocation.


def _second_pair(db_file, *, payment_party: int | None, document_party: int | None) -> None:
    """Payment 2 (-100.00) and invoice d6 (100.00), each with the given party or none."""
    conn = _connect(db_file)
    _payment(conn, 2, "2025-03-12", "-100.00")
    conn.execute("UPDATE bank_transactions SET entity_id = ? WHERE id = 2", (payment_party,))
    _document(conn, "d6", document_party, "Gamma SRL", "100.00", "2025-03-06")
    conn.commit()
    conn.close()


def _parties(db_file) -> tuple[int | None, int | None]:
    """The party of payment 2, and the party of invoice d6."""
    conn = _connect(db_file)
    try:
        payment = conn.execute("SELECT entity_id FROM bank_transactions WHERE id = 2").fetchone()
        document = conn.execute("SELECT entity_id FROM documents WHERE id = 'd6'").fetchone()
        return payment[0], document[0]
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("payment_party", "document_party", "refusal"),
    [
        (ALPHA, None, "Document d6 has no entity; assign an entity before matching"),
        (None, ALPHA, "Bank transaction 2 has no entity; assign an entity before matching"),
    ],
    ids=["document-without-party", "payment-without-party"],
)
def test_a_side_without_a_party_is_refused_never_filled_in(
    client, db_file, payment_party, document_party, refusal
):
    """As ``komptine match auto`` does: the party is set first, never copied."""
    _second_pair(db_file, payment_party=payment_party, document_party=document_party)

    result = _apply(client, bank_tx_id=2, document_id="d6", amount="100.00")

    assert result == {"applied": 0, "errors": [refusal]}
    assert _parties(db_file) == (payment_party, document_party)
    assert _count(db_file, "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id = 2") == 0
    audits = "SELECT COUNT(*) FROM audit_log WHERE entity_type = 'allocation' AND entity_id = '2'"
    assert _count(db_file, audits) == 0


def test_a_pair_goes_through_once_the_party_is_set(client, db_file):
    _second_pair(db_file, payment_party=ALPHA, document_party=None)
    assert _apply(client, bank_tx_id=2, document_id="d6", amount="100.00")["applied"] == 0
    conn = _connect(db_file)
    conn.execute("UPDATE documents SET entity_id = ? WHERE id = 'd6'", (ALPHA,))
    conn.commit()
    conn.close()

    result = _apply(client, bank_tx_id=2, document_id="d6", amount="100.00")

    assert result == {"applied": 1, "errors": []}
    assert _count(db_file, "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id = 2") == 1


def test_two_parties_are_never_merged_without_a_survivor(client, db_file):
    _second_pair(db_file, payment_party=ALPHA, document_party=BETA)

    result = _apply(client, bank_tx_id=2, document_id="d6", amount="100.00")

    assert result["applied"] == 0
    assert "Entity mismatch" in result["errors"][0]
    assert _count(db_file, "SELECT COUNT(*) FROM entities WHERE id IN (?, ?)", ALPHA, BETA) == 2
    assert _parties(db_file) == (ALPHA, BETA)
    assert _count(db_file, "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id = 2") == 0


def test_an_intermediary_pays_for_another_party_without_a_merge(client, db_file):
    _second_pair(db_file, payment_party=ALPHA, document_party=BETA)
    conn = _connect(db_file)
    conn.execute("UPDATE entities SET is_intermediary = 1 WHERE id = ?", (ALPHA,))
    conn.commit()
    conn.close()

    result = _apply(client, bank_tx_id=2, document_id="d6", amount="100.00")

    assert result == {"applied": 1, "errors": []}
    assert _count(db_file, "SELECT COUNT(*) FROM entities WHERE id IN (?, ?)", ALPHA, BETA) == 2
    assert _parties(db_file) == (ALPHA, BETA)
