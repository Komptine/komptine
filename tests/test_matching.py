"""Tests for matching engine and auto-booking."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from komptine.accounts import add_account
from komptine.entities import add_alias, create_entity
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry, get_journal_entry
from komptine.matching import (
    _build_match_context,
    _check_unmapped_documents,
    _filter_by_entity,
    _sign_compatible,
    allocation_audit,
    apply_match_candidate,
    attribution_audit,
    book_bank_transaction,
    create_offset,
    find_match_candidates,
    manual_match,
    match_report,
    matchable_entities,
    recalculate_vat_entries,
)


def _run_production_match(conn, dry_run=False, *, year=None, entity_id=None):
    """Exercise candidate discovery and the CLI's per-candidate writer.

    Like ``komptine match auto``, a candidate the writer refuses is rolled back and
    skipped. ``skipped`` keeps it with the reason, so a test can tell a pair the
    engine never proposed from one the writer refused.
    """
    candidates, ambiguous, reverse, warnings = find_match_candidates(conn, year=year)
    if entity_id is not None:
        candidates, ambiguous, reverse, warnings = _filter_by_entity(
            entity_id,
            _build_match_context(conn, year=year),
            candidates,
            ambiguous,
            reverse,
            warnings,
        )
    applied, skipped = [], []
    for candidate in candidates:
        if not dry_run:
            try:
                apply_match_candidate(conn, candidate)
            except ValidationError as exc:
                conn.rollback()
                skipped.append((candidate, str(exc)))
                continue
        applied.append(candidate)
    return SimpleNamespace(
        matches=applied,
        skipped=skipped,
        ambiguous=ambiguous,
        ambiguous_reverse=reverse,
        warnings=warnings,
    )


@pytest.fixture
def matching_db(db_conn):
    """DB with accounts, periods, bank transactions, and documents for matching tests."""
    # Accounts
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )

    # Entities
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme SPRL', 'supplier')")
    acme_entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Client ABC', 'customer')")
    client_entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Telenet', 'supplier')")
    telenet_entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Bank transactions
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-15",
            "2025-01-15",
            "-121.00",
            "Acme SPRL",
            None,
            "REF001",
            "batch1",
            "550",
            acme_entity_id,
        ),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-20",
            "2025-01-20",
            "5000.00",
            "Client ABC",
            "+++123/4567/89002+++",
            "REF002",
            "batch1",
            "550",
            client_entity_id,
        ),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-02-01",
            "2025-02-01",
            "-50.00",
            "Telenet",
            None,
            "REF003",
            "batch1",
            "550",
            telenet_entity_id,
        ),
    )

    # Documents
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, structured_comm, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_001",
            "hash1",
            "purchase_invoice",
            "Acme SPRL",
            "INV-001",
            "2025-01-10",
            "100.00",
            "21.00",
            "121.00",
            "inv001.pdf",
            None,
            acme_entity_id,
        ),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, structured_comm, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_client_002",
            "hash2",
            "sale_invoice",
            "Client ABC",
            "SALE-002",
            "2025-01-18",
            "4132.23",
            "867.77",
            "5000.00",
            "sale002.pdf",
            "+++123/4567/89002+++",
            client_entity_id,
        ),
    )

    db_conn.commit()
    return db_conn


# --- auto_match ---


def test_auto_match_structured_comm(matching_db):
    """Strategy 1: Structured communication matches."""
    result = _run_production_match(matching_db)
    comm_matches = [m for m in result.matches if m.strategy == "structured_comm"]
    assert len(comm_matches) == 1
    assert comm_matches[0].document_id == "doc_client_002"


def test_auto_match_structured_comm_in_free_comm(matching_db):
    """Strategy 1 pass 2: Structured comm digits found in bank tx free_comm."""
    matching_db.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Telecom Exemple', 'supplier')"
    )
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "-75.00",
            "Telecom Exemple",
            None,
            "DOMICILIATION 111222333491 TELECOM EXEMPLE",
            "REF010",
            "batch2",
            "550",
            entity_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, structured_comm, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_telecom_001",
            "hash_telecom",
            "purchase_invoice",
            "Telecom Exemple",
            "TEL-001",
            "2025-02-25",
            "61.98",
            "13.02",
            "75.00",
            "telecom.pdf",
            "+++111/2223/33491+++",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    comm_matches = [m for m in result.matches if m.strategy == "structured_comm"]
    telecom_match = [m for m in comm_matches if m.document_id == "doc_telecom_001"]
    assert len(telecom_match) == 1
    assert (
        telecom_match[0].bank_tx_id
        == matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF010'"
        ).fetchone()["id"]
    )


def test_auto_match_dry_run(matching_db):
    """Dry run produces matches but doesn't create allocations."""
    result = _run_production_match(matching_db, dry_run=True)
    assert len(result.matches) >= 1

    # No allocations created
    alloc_count = matching_db.execute("SELECT COUNT(*) as cnt FROM allocations").fetchone()["cnt"]
    assert alloc_count == 0


def test_auto_match_idempotent(matching_db):
    """Running auto_match twice doesn't duplicate allocations."""
    _run_production_match(matching_db)
    result2 = _run_production_match(matching_db)
    assert len(result2.matches) == 0


def test_auto_match_entity_amount(matching_db):
    """Strategy 3: Entity + amount matches when entity_id is set on both sides."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Telenet')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.execute("INSERT INTO entities (name) VALUES ('OtherCo')")
    other_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_telenet_001",
            "hash_tel",
            "purchase_invoice",
            "Telenet NV",
            "TEL-001",
            "2025-02-01",
            "41.32",
            "8.68",
            "50.00",
            "tel.pdf",
            entity_id,
        ),
    )
    # Second doc with same amount but different entity
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_other_001",
            "hash_oth",
            "purchase_invoice",
            "OtherCo",
            "OTH-001",
            "2025-02-01",
            "41.32",
            "8.68",
            "50.00",
            "oth.pdf",
            other_id,
        ),
    )
    # Set entity_id on the Telenet bank transaction (tx #3, amount -50.00)
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (entity_id,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    entity_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    # TX#1 (Acme) ↔ doc_acme_001, TX#3 (Telenet) ↔ doc_telenet_001
    assert len(entity_matches) == 2
    telenet_match = [m for m in entity_matches if m.document_id == "doc_telenet_001"]
    assert len(telenet_match) == 1
    assert telenet_match[0].amount == Decimal("50.00")


def test_auto_match_amount_scale_mismatch(matching_db):
    """A bank amount stored without decimals ("25000") must still match
    a document stored with decimals ("25000.00").

    Amounts are TEXT and different sources write different decimal scales (the
    bank importer may write "25000" while the document parser writes "25000.00").
    The amount-bucket keys are normalized so numerically-equal amounts collide.
    """
    matching_db.execute("INSERT INTO entities (name) VALUES ('BigCo')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Document: amount with two decimal places.
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_bigco_001",
            "hash_big",
            "purchase_invoice",
            "BigCo",
            "BIG-001",
            "2025-03-01",
            "25000.00",
            "0.00",
            "25000.00",
            "big.pdf",
            entity_id,
        ),
    )
    # Bank transaction: numerically-equal amount with NO decimal places.
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-05",
            "2025-03-05",
            "-25000",
            "BigCo",
            None,
            "REF_BIG",
            "batch1",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    big_matches = [m for m in result.matches if m.document_id == "doc_bigco_001"]
    assert len(big_matches) == 1
    assert big_matches[0].strategy == "entity_amount"
    assert big_matches[0].amount == Decimal("25000.00")


def test_auto_match_payment_reference(matching_db):
    """Strategy 2: Payment reference found in bank free_comm for same entity."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('SupplierX')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, payment_reference) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_supx_001",
            "hash_supx",
            "purchase_invoice",
            "SupplierX",
            "SUP-001",
            "2025-03-01",
            "82.64",
            "17.36",
            "100.00",
            "sup.pdf",
            entity_id,
            "RF-2025-0042",
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-05",
            "2025-03-05",
            "-100.00",
            "SupplierX",
            "Paiement facture RF-2025-0042 merci",
            "REF010",
            "batch2",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    ref_matches = [m for m in result.matches if m.strategy == "payment_reference"]
    assert len(ref_matches) == 1
    assert ref_matches[0].document_id == "doc_supx_001"
    assert ref_matches[0].amount == Decimal("100.00")


def test_auto_match_payment_reference_different_entity_no_match(matching_db):
    """Payment reference matching requires same entity on both sides."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('EntityA')")
    entity_a = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.execute("INSERT INTO entities (name) VALUES ('EntityB')")
    entity_b = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, payment_reference) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_ea_001",
            "hash_ea",
            "purchase_invoice",
            "EntityA",
            "EA-001",
            "2025-03-01",
            "50.00",
            "10.50",
            "60.50",
            "ea.pdf",
            entity_a,
            "PAY-999",
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-05",
            "2025-03-05",
            "-60.50",
            "EntityB",
            "Payment PAY-999",
            "REF011",
            "batch2",
            "550",
            entity_b,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    ref_matches = [m for m in result.matches if m.strategy == "payment_reference"]
    assert len(ref_matches) == 0


def test_auto_match_payment_reference_ambiguous_skipped(matching_db):
    """When multiple bank TXs of same entity contain the same payment ref, skip."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('AmbigCo')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, payment_reference) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_amb_001",
            "hash_amb",
            "purchase_invoice",
            "AmbigCo",
            "AMB-001",
            "2025-03-01",
            "41.32",
            "8.68",
            "50.00",
            "amb.pdf",
            entity_id,
            "REF-AMBIG",
        ),
    )
    for i in range(2):
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "free_comm, bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                f"2025-03-0{i + 1}",
                f"2025-03-0{i + 1}",
                "-50.00",
                "AmbigCo",
                f"Paiement REF-AMBIG lot {i}",
                f"REF02{i}",
                "batch2",
                "550",
                entity_id,
            ),
        )
    matching_db.commit()

    result = _run_production_match(matching_db)
    ref_matches = [m for m in result.matches if m.strategy == "payment_reference"]
    assert len(ref_matches) == 0


def test_auto_match_document_number(matching_db):
    """Document number found in bank free_comm for same entity triggers a match."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Luminus')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_lum_001",
            "hash_lum",
            "purchase_invoice",
            "Luminus",
            "INV-2025-7890",
            "2025-04-01",
            "82.64",
            "17.36",
            "100.00",
            "lum.pdf",
            entity_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-10",
            "2025-04-10",
            "-100.00",
            "Luminus",
            "Domiciliation INV-2025-7890",
            "REF020",
            "batch3",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    doc_num_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(doc_num_matches) == 1
    assert doc_num_matches[0].document_id == "doc_lum_001"
    assert doc_num_matches[0].amount == Decimal("100.00")


def test_auto_match_document_number_ambiguous_skipped(matching_db):
    """When multiple bank TXs contain the same document number, skip."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Luminus')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_lum_002",
            "hash_lum2",
            "purchase_invoice",
            "Luminus",
            "INV-AMB",
            "2025-04-01",
            "41.32",
            "8.68",
            "50.00",
            "lum2.pdf",
            entity_id,
        ),
    )
    for i in range(2):
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "free_comm, bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                f"2025-04-0{i + 1}",
                f"2025-04-0{i + 1}",
                "-50.00",
                "Luminus",
                f"Domiciliation INV-AMB lot {i}",
                f"REF03{i}",
                "batch3",
                "550",
                entity_id,
            ),
        )
    matching_db.commit()

    result = _run_production_match(matching_db)
    doc_num_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(doc_num_matches) == 0


def test_auto_match_document_number_different_entity_no_match(matching_db):
    """Document number matching requires same entity on both sides."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Luminus')")
    entity_lum = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.execute("INSERT INTO entities (name) VALUES ('Engie')")
    entity_eng = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_lum_003",
            "hash_lum3",
            "purchase_invoice",
            "Luminus",
            "INV-CROSS",
            "2025-04-01",
            "50.00",
            "10.50",
            "60.50",
            "lum3.pdf",
            entity_lum,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-10",
            "2025-04-10",
            "-60.50",
            "Engie",
            "Domiciliation INV-CROSS",
            "REF040",
            "batch3",
            "550",
            entity_eng,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    doc_num_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(doc_num_matches) == 0


def test_auto_match_document_number_amount_mismatch_no_match(matching_db):
    """Document number match is rejected when amounts differ."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Luminus')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_lum_amt",
            "hash_lum_amt",
            "purchase_invoice",
            "Luminus",
            "INV-AMT-001",
            "2025-04-01",
            "82.64",
            "17.36",
            "100.00",
            "lum_amt.pdf",
            entity_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-10",
            "2025-04-10",
            "-75.00",
            "Luminus",
            "Domiciliation INV-AMT-001",
            "REF050",
            "batch3",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    doc_num_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(doc_num_matches) == 0


def test_auto_match_document_number_currency_mismatch_no_match(matching_db):
    """Document number match is rejected when currencies differ."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('Luminus')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_lum_cur",
            "hash_lum_cur",
            "purchase_invoice",
            "Luminus",
            "INV-CUR-001",
            "2025-04-01",
            "82.64",
            "17.36",
            "100.00",
            "USD",
            "lum_cur.pdf",
            entity_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-10",
            "2025-04-10",
            "-100.00",
            "Luminus",
            "Domiciliation INV-CUR-001",
            "REF051",
            "batch3",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    doc_num_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(doc_num_matches) == 0


def test_auto_match_entity_amount_ambiguous_skipped(matching_db):
    """Strategy 3 skips when multiple documents match the same entity + amount."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('DuplicateCo')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    for i in range(2):
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"doc_dup_{i}",
                f"hash_dup_{i}",
                "purchase_invoice",
                "DuplicateCo",
                f"DUP-{i}",
                "2025-02-01",
                "41.32",
                "8.68",
                "50.00",
                "dup.pdf",
                entity_id,
            ),
        )
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (entity_id,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    entity_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    # DuplicateCo is ambiguous (2 docs with same amount) so skipped,
    # but Acme TX#1 ↔ doc_acme_001 still matches (unambiguous).
    assert len(entity_matches) == 1
    assert entity_matches[0].document_id == "doc_acme_001"


def test_entity_amount_deduplicates_by_composite_hash(matching_db):
    """Duplicate docs (same composite_hash) should not cause ambiguity."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('DupHashCo')")
    entity_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Two documents with the SAME composite_hash (effective duplicates)
    for i in range(2):
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"doc_samehash_{i}",
                "same_hash_value",
                "purchase_invoice",
                "DupHashCo",
                "INV-SAME",
                "2025-02-01",
                "41.32",
                "8.68",
                "50.00",
                "same.pdf",
                entity_id,
            ),
        )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-02-01",
            "2025-02-01",
            "-50.00",
            "DupHashCo",
            "REF_DUPHASH",
            "batch4",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_DUPHASH'"
    ).fetchone()["id"]
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    assert tx_id in matched_tx_ids
    # Should not appear as ambiguous
    ambiguous_tx_ids = {a.bank_tx_id for a in result.ambiguous}
    assert tx_id not in ambiguous_tx_ids


def test_auto_match_warns_unmapped_documents(matching_db):
    """auto_match warns about documents without entity_id."""
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_noent_1",
            "hash_ne1",
            "purchase_invoice",
            "NoEntity1",
            "NE-001",
            "2025-01-10",
            "80.00",
            "16.80",
            "96.80",
            "ne1.pdf",
        ),
    )
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_noent_2",
            "hash_ne2",
            "purchase_invoice",
            "NoEntity2",
            "NE-002",
            "2025-01-11",
            "90.00",
            "18.90",
            "108.90",
            "ne2.pdf",
        ),
    )
    matching_db.commit()
    warnings = _check_unmapped_documents(matching_db)
    assert len(warnings) >= 2
    assert any("doc_noent_1" in w["text"] for w in warnings)
    assert any("doc_noent_2" in w["text"] for w in warnings)


def test_auto_match_warns_structured_comm_amount_mismatch(matching_db):
    """Structured comm match skips and warns when bank TX and document amounts differ."""
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '4500.00' "
        "WHERE structured_comm = '+++123/4567/89002+++'",
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    comm_matches = [m for m in result.matches if m.strategy == "structured_comm"]
    assert len(comm_matches) == 0
    mismatch_warnings = [w for w in result.warnings if "Structured comm" in w["text"]]
    assert len(mismatch_warnings) == 1
    assert "4500" in mismatch_warnings[0]["text"]
    assert "5000" in mismatch_warnings[0]["text"]


def test_auto_match_no_warning_when_amounts_match(matching_db):
    """No amount-mismatch warning when structured comm amounts agree."""
    result = _run_production_match(matching_db, dry_run=True)
    mismatch_warnings = [w for w in result.warnings if "Structured comm" in w["text"]]
    assert len(mismatch_warnings) == 0


# --- recurring (non-identifying) structured communications ---


def _add_comm_doc(conn, doc_id, date, amount, comm, entity_id):
    """A further document carrying an already-used structured communication."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, structured_comm, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"hash_{doc_id}",
            "sale_invoice",
            "Client ABC",
            doc_id.upper(),
            date,
            amount,
            "0.00",
            amount,
            f"{doc_id}.pdf",
            comm,
            entity_id,
        ),
    )


def test_recurring_structured_comm_warns_once_without_naming_a_document(matching_db):
    """A reference on several open documents names none of them.

    An SPF VAT OGM or a syndic provision reference sits on every statement the
    counterparty sends, so "TX amount ≠ document amount" against an arbitrary
    member of the set is noise pointing at the wrong pièce.
    """
    entity_id = matching_db.execute(
        "SELECT entity_id FROM documents WHERE id = 'doc_client_002'"
    ).fetchone()[0]
    _add_comm_doc(
        matching_db, "doc_stmt_a", "2025-02-10", "1234.00", "+++123/4567/89002+++", entity_id
    )
    _add_comm_doc(
        matching_db, "doc_stmt_b", "2025-03-10", "4321.00", "+++123/4567/89002+++", entity_id
    )
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '4500.00' "
        "WHERE structured_comm = '+++123/4567/89002+++'"
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)

    assert [m for m in result.matches if m.strategy == "structured_comm"] == []
    comm_warnings = [w for w in result.warnings if "Structured comm" in w["text"]]
    assert len(comm_warnings) == 1
    assert "recurring reference" in comm_warnings[0]["text"]
    assert "3 open documents" in comm_warnings[0]["text"]
    # No arbitrary pièce is blamed for the mismatch.
    assert "document_id" not in comm_warnings[0]


def test_recurring_structured_comm_ties_are_ambiguous_not_arbitrary(matching_db):
    """Two same-amount documents behind one reference is a question, not a pick."""
    entity_id = matching_db.execute(
        "SELECT entity_id FROM documents WHERE id = 'doc_client_002'"
    ).fetchone()[0]
    _add_comm_doc(
        matching_db, "doc_stmt_a", "2025-02-10", "5000.00", "+++123/4567/89002+++", entity_id
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)

    assert [m for m in result.matches if m.strategy == "structured_comm"] == []
    tied = [a for a in result.ambiguous if a.bank_tx_id == 2]
    assert len(tied) == 1
    assert set(tied[0].document_ids) == {"doc_client_002", "doc_stmt_a"}


def test_recurring_structured_comm_does_not_match_from_free_comm(matching_db):
    """Digits of a shared reference in free text point at a correspondence.

    The single-document case still matches — that is strategy 1's pass 2.
    """
    entity_id = matching_db.execute(
        "SELECT entity_id FROM documents WHERE id = 'doc_client_002'"
    ).fetchone()[0]
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-02-20",
            "2025-02-20",
            "5000.00",
            "Client ABC",
            None,
            "Betaling 123456789002",
            "REF900",
            "batch1",
            "550",
            entity_id,
        ),
    )
    matching_db.commit()

    # One document holds the reference → the free-text pass matches it.
    result = _run_production_match(matching_db, dry_run=True)
    assert any(
        m.strategy == "structured_comm" and m.document_id == "doc_client_002"
        for m in result.matches
    )

    # A second document carrying the same reference makes it non-identifying.
    _add_comm_doc(
        matching_db, "doc_stmt_a", "2025-02-10", "5000.00", "+++123/4567/89002+++", entity_id
    )
    matching_db.commit()

    result2 = _run_production_match(matching_db, dry_run=True)
    assert [m for m in result2.matches if m.strategy == "structured_comm"] == []


# --- manual_match ---


def test_manual_match(matching_db):
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    # TX#1 (Acme entity) ↔ doc_acme_001 (Acme entity)
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")

    alloc = matching_db.execute(
        "SELECT allocated_amount FROM allocations WHERE document_id = 'doc_acme_001'"
    ).fetchone()
    assert alloc is not None
    assert Decimal(alloc["allocated_amount"]) == Decimal("121.00")


def test_manual_match_auto_amount(matching_db):
    """Amount is auto-computed as min(remaining_bank, remaining_doc)."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    allocated, _ = manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    assert allocated == Decimal("121.00")

    alloc = matching_db.execute(
        "SELECT allocated_amount FROM allocations WHERE document_id = 'doc_acme_001'"
    ).fetchone()
    assert Decimal(alloc["allocated_amount"]) == Decimal("121.00")


def test_manual_match_tx_not_found(matching_db):
    with pytest.raises(ValidationError, match="not found"):
        manual_match(matching_db, 9999, "doc_acme_001")


def test_manual_match_doc_not_found(matching_db):
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    with pytest.raises(ValidationError, match="not found"):
        manual_match(matching_db, txns[0]["id"], "nonexistent_doc")


def test_manual_match_duplicate_raises(matching_db):
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    with pytest.raises(ValidationError, match="No remaining amount"):
        manual_match(matching_db, txns[0]["id"], "doc_acme_001")


def test_manual_match_multiple_docs_to_one_bank_tx(matching_db):
    """A bank TX can link to multiple documents (batch payment)."""
    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    # TX#1 is -121.00 for Acme. Add a second smaller doc for the same entity.
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_002",
            "hash_acme2",
            "purchase_invoice",
            "Acme SPRL",
            "INV-002",
            "2025-01-12",
            "50.00",
            "10.50",
            "60.50",
            "inv002.pdf",
            acme_entity_id,
        ),
    )
    # Make the bank TX large enough for both docs
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-181.50' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    alloc1, _ = manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    assert alloc1 == Decimal("121.00")
    alloc2, _ = manual_match(matching_db, txns[0]["id"], "doc_acme_002")
    assert alloc2 == Decimal("60.50")

    allocs = matching_db.execute(
        "SELECT document_id, allocated_amount FROM allocations "
        "WHERE bank_transaction_id = ? ORDER BY document_id",
        (txns[0]["id"],),
    ).fetchall()
    assert len(allocs) == 2


def test_manual_match_one_doc_to_multiple_bank_txs(matching_db):
    """A document can span multiple bank TXs (installment payments)."""
    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    # Add a second smaller bank TX for the same entity
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-25",
            "2025-01-25",
            "-60.50",
            "Acme SPRL",
            "REF_ACME2",
            "batch1",
            "550",
            acme_entity_id,
        ),
    )
    # Make the document large enough for both bank TXs
    matching_db.execute(
        "UPDATE documents SET amount_excl_vat = '150.00', vat_amount = '31.50', "
        "amount_incl_vat = '181.50' WHERE id = 'doc_acme_001'"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme2_tx = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_ACME2'"
    ).fetchone()["id"]

    alloc1, _ = manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    assert alloc1 == Decimal("121.00")
    alloc2, _ = manual_match(matching_db, acme2_tx, "doc_acme_001")
    assert alloc2 == Decimal("60.50")

    allocs = matching_db.execute(
        "SELECT bank_transaction_id, allocated_amount FROM allocations "
        "WHERE document_id = 'doc_acme_001' ORDER BY bank_transaction_id"
    ).fetchall()
    assert len(allocs) == 2


def test_manual_match_ceiling_bank_tx(matching_db):
    """Cannot allocate more than the bank TX amount across all documents."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    # TX#1 is -121.00, doc is 121.00 — exact match exhausts the bank TX
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")

    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_002",
            "hash_acme2",
            "purchase_invoice",
            "Acme SPRL",
            "INV-002",
            "2025-01-12",
            "10.00",
            "2.10",
            "12.10",
            "inv002.pdf",
            acme_entity_id,
        ),
    )
    matching_db.commit()
    with pytest.raises(ValidationError, match="No remaining amount"):
        manual_match(matching_db, txns[0]["id"], "doc_acme_002")


def test_manual_match_ceiling_document(matching_db):
    """Cannot allocate more than the document amount across all bank TXs."""
    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    # TX#1 is -121.00, doc is 121.00 — exact match exhausts the document
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")

    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-25",
            "2025-01-25",
            "-50.00",
            "Acme SPRL",
            "REF_ACME2",
            "batch1",
            "550",
            acme_entity_id,
        ),
    )
    matching_db.commit()
    acme2_tx = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_ACME2'"
    ).fetchone()["id"]
    with pytest.raises(ValidationError, match="No remaining amount"):
        manual_match(matching_db, acme2_tx, "doc_acme_001")


def test_manual_match_links_to_existing_journal_entry(matching_db):
    """When bank TX is already booked, new allocation links to existing entry."""
    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_002",
            "hash_acme2",
            "purchase_invoice",
            "Acme SPRL",
            "INV-002",
            "2025-01-12",
            "50.00",
            "10.50",
            "60.50",
            "inv002.pdf",
            acme_entity_id,
        ),
    )
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-181.50' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(matching_db, txns[0]["id"], "6110")

    manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    manual_match(matching_db, txns[0]["id"], "doc_acme_002")

    # Both allocations should reference the same journal entry
    allocs = matching_db.execute(
        "SELECT journal_entry_id FROM allocations WHERE bank_transaction_id = ?",
        (txns[0]["id"],),
    ).fetchall()
    assert all(a["journal_entry_id"] == entry_id for a in allocs)


# --- match_report ---


def test_match_report_initial(matching_db):
    stats = match_report(matching_db)
    assert stats.bank_unmatched == 3
    assert stats.doc_unmatched == 2


def test_match_report_after_matching(matching_db):
    _run_production_match(matching_db)
    stats = match_report(matching_db)
    # structured_comm matches doc_client_002→TX#2;
    # entity_amount matches doc_acme_001→TX#1 (both have entity_id set).
    assert stats.bank_booked == 0
    assert stats.bank_unmatched == 3
    assert stats.doc_matched == 2
    assert stats.doc_unmatched == 0


# --- book_bank_transaction ---


def test_book_bank_transaction_simple(matching_db):
    """Book a payment without VAT."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(
        matching_db,
        txns[2]["id"],
        "6110",
    )
    entry = get_journal_entry(matching_db, entry_id)
    assert entry.journal_code == "ACH"
    assert len(entry.lines) == 2
    assert entry.bank_transaction_id == txns[2]["id"]

    total_d = sum(line.debit for line in entry.lines)
    total_c = sum(line.credit for line in entry.lines)
    assert total_d == total_c == Decimal("50.00")


def test_book_bank_transaction_with_document(matching_db):
    """Book a purchase with linked document — 2-line gross entry, no VAT split."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(
        matching_db,
        txns[0]["id"],
        "6110",
        document_id="doc_acme_001",
    )
    entry = get_journal_entry(matching_db, entry_id)
    assert len(entry.lines) == 2

    expense_line = [line for line in entry.lines if line.account_code == "6110"][0]
    bank_line = [line for line in entry.lines if line.account_code == "550"][0]
    assert expense_line.debit == Decimal("121.00")
    assert bank_line.credit == Decimal("121.00")


def test_book_bank_transaction_income_with_document(matching_db):
    """Book income with linked document — 2-line gross entry, no VAT split."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    manual_match(matching_db, txns[1]["id"], "doc_client_002")

    entry_id = book_bank_transaction(
        matching_db,
        txns[1]["id"],
        "700",
        document_id="doc_client_002",
    )
    entry = get_journal_entry(matching_db, entry_id)
    assert len(entry.lines) == 2

    bank_line = [line for line in entry.lines if line.account_code == "550"][0]
    income_line = [line for line in entry.lines if line.account_code == "700"][0]
    assert bank_line.debit == Decimal("5000.00")
    assert income_line.credit == Decimal("5000.00")


def test_book_bank_transaction_creates_allocation(matching_db):
    """Booking with a document_id creates an allocation."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    book_bank_transaction(
        matching_db,
        txns[0]["id"],
        "6110",
        document_id="doc_acme_001",
    )

    alloc = matching_db.execute(
        "SELECT allocated_amount FROM allocations WHERE document_id = 'doc_acme_001'"
    ).fetchone()
    assert alloc is not None


def test_book_bank_transaction_propagates_currency(matching_db):
    """Non-EUR bank TX should set original_currency on journal lines."""
    add_account(matching_db, "5503", "Banque USD", "asset")
    matching_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE456', 'USD', '5503')"
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE456",
            "2025-03-01",
            "2025-03-01",
            "-500.00",
            "USD",
            "US Vendor",
            "REF_USD_1",
            "batch_usd",
            "5503",
        ),
    )
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_USD_1'"
    ).fetchone()["id"]
    matching_db.commit()

    entry_id = book_bank_transaction(matching_db, tx_id, "6110")
    entry = get_journal_entry(matching_db, entry_id)

    for line in entry.lines:
        assert line.original_currency == "USD"
        if line.account_code == "6110" or line.account_code == "5503":
            assert line.original_amount == Decimal("500.00")


def test_book_bank_transaction_eur_no_original_currency(matching_db):
    """EUR bank TX should leave original_currency as None."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(matching_db, txns[2]["id"], "6110")
    entry = get_journal_entry(matching_db, entry_id)

    for line in entry.lines:
        assert line.original_currency is None
        assert line.original_amount is None


def test_book_bank_transaction_not_found(matching_db):
    with pytest.raises(ValidationError, match="not found"):
        book_bank_transaction(matching_db, 9999, "6110")


# --- recalculate_vat_entries ---


def test_recalculate_with_document(matching_db):
    """Recalculate removes legacy VAT split, rebooks as 2-line gross entry."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    manual_match(matching_db, tx_id, "doc_acme_001")

    bad_entry_id = create_journal_entry(
        matching_db,
        date="2025-01-15",
        journal_code="FIN",
        description="Bank: Acme SPRL",
        lines=[
            JournalEntryLine("6110", Decimal("5.50"), Decimal("0"), "Acme SPRL"),
            JournalEntryLine("411", Decimal("115.50"), Decimal("0"), "TVA déductible"),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00"), "Acme SPRL"),
        ],
        bank_transaction_id=tx_id,
    )

    results = recalculate_vat_entries(matching_db, username="tester")
    assert len(results) == 1
    assert results[0].old_entry_id == bad_entry_id
    assert results[0].had_document is True

    new_entry = get_journal_entry(matching_db, results[0].new_entry_id)
    assert len(new_entry.lines) == 2
    expense_line = [line for line in new_entry.lines if line.account_code == "6110"][0]
    assert expense_line.debit == Decimal("121.00")


def test_recalculate_without_document(matching_db):
    """Recalculate: no document → full amount to expense, no VAT split."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[2]["id"]  # -50.00, no document

    # Book with a fake VAT split
    create_journal_entry(
        matching_db,
        date="2025-02-01",
        journal_code="FIN",
        description="Bank: Telenet",
        lines=[
            JournalEntryLine("6110", Decimal("2.27"), Decimal("0"), "Telenet"),
            JournalEntryLine("411", Decimal("47.73"), Decimal("0"), "TVA déductible"),
            JournalEntryLine("550", Decimal("0"), Decimal("50.00"), "Telenet"),
        ],
        bank_transaction_id=tx_id,
    )

    results = recalculate_vat_entries(matching_db, username="tester")
    assert len(results) == 1
    assert results[0].had_document is False

    new_entry = get_journal_entry(matching_db, results[0].new_entry_id)
    assert len(new_entry.lines) == 2  # No VAT line
    expense_line = [line for line in new_entry.lines if line.account_code == "6110"][0]
    assert expense_line.debit == Decimal("50.00")


def test_recalculate_dry_run(matching_db):
    """Dry run counts entries but doesn't modify them."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()

    create_journal_entry(
        matching_db,
        date="2025-02-01",
        journal_code="FIN",
        description="Bank: Telenet",
        lines=[
            JournalEntryLine("6110", Decimal("2.27"), Decimal("0"), "Telenet"),
            JournalEntryLine("411", Decimal("47.73"), Decimal("0"), "TVA déductible"),
            JournalEntryLine("550", Decimal("0"), Decimal("50.00"), "Telenet"),
        ],
        bank_transaction_id=txns[2]["id"],
    )

    results = recalculate_vat_entries(matching_db, dry_run=True, username="tester")
    assert len(results) == 1
    # Dry run doesn't touch the DB: original entry still present
    entry_count = matching_db.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()[
        "cnt"
    ]
    assert entry_count == 1


# --- account 580 guard ---


def test_manual_match_rejects_account_580(matching_db):
    """Cannot link a document to a bank transaction with account 580 (internal transfer)."""
    add_account(matching_db, "580", "Virements internes", "asset")
    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "-500.00",
            "Virement interne",
            "REF_580",
            "batch2",
            "580",
            acme_entity_id,
        ),
    )
    matching_db.commit()

    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_580'"
    ).fetchone()["id"]

    with pytest.raises(ValidationError, match="account 580"):
        manual_match(matching_db, tx_id, "doc_acme_001")


def test_auto_match_skips_account_580(matching_db):
    """Auto-match should not propose candidates for account 580 transactions."""
    add_account(matching_db, "580", "Virements internes", "asset")
    entity = create_entity(matching_db, "Internal")
    add_alias(matching_db, entity.id, "Virement interne", "manual")
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "structured_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "5000.00",
            "Virement interne",
            "+++123/4567/89002+++",
            "REF_580_AUTO",
            "batch2",
            "580",
            entity.id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    tx_580_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_580_AUTO'"
    ).fetchone()["id"]
    assert tx_580_id not in matched_tx_ids


def test_auto_match_skips_tx_booked_to_580(matching_db):
    """Auto-match should skip bank transactions whose journal entry targets 580."""
    add_account(matching_db, "580", "Virements internes", "asset")
    entity = create_entity(matching_db, "SomeEntity")
    add_alias(matching_db, entity.id, "SomeEntity", "manual")

    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "-200.00",
            "SomeEntity",
            "REF_BOOKED580",
            "batch3",
            "550",
            entity.id,
        ),
    )
    matching_db.commit()
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_BOOKED580'"
    ).fetchone()["id"]

    # Book it to account 580 (internal transfer)
    book_bank_transaction(matching_db, tx_id, "580")

    # Create a document that would match by entity + amount
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_580_test",
            "hash_580t",
            "purchase_invoice",
            "SomeEntity",
            "INV-580",
            "2025-03-01",
            "165.29",
            "34.71",
            "200.00",
            "inv580.pdf",
            entity.id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    assert tx_id not in matched_tx_ids


# --- entity_id validation ---


def test_manual_match_rejects_no_entity_on_document(matching_db):
    """Cannot link a document without entity_id to a bank transaction."""
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_no_entity",
            "hash_ne",
            "purchase_invoice",
            "Unknown Supplier",
            "INV-NE",
            "2025-01-10",
            "100.00",
            "21.00",
            "121.00",
            "ne.pdf",
        ),
    )
    matching_db.commit()
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    with pytest.raises(ValidationError, match="no entity"):
        manual_match(matching_db, txns[0]["id"], "doc_no_entity")


def test_manual_match_rejects_no_entity_on_bank_tx(matching_db):
    """Cannot link a document to a bank transaction without entity_id."""
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-03-01", "2025-03-01", "-121.00", "Unknown", "REF_NOENT", "batch2", "550"),
    )
    matching_db.commit()
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF_NOENT'"
    ).fetchone()["id"]
    with pytest.raises(ValidationError, match="no entity"):
        manual_match(matching_db, tx_id, "doc_acme_001")


def test_manual_match_rejects_entity_mismatch(matching_db):
    """Cannot link a document to a bank transaction with a different entity_id."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    # Sale invoice for Acme — sign-compatible with positive TX#2 (Client ABC)
    # but entity mismatch should be caught.
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_sale",
            "hash_as",
            "sale_invoice",
            "Acme SPRL",
            "SALE-A01",
            "2025-01-10",
            "4132.23",
            "867.77",
            "5000.00",
            "s.pdf",
            acme_id,
        ),
    )
    matching_db.commit()
    # TX #2 is +5000 for Client ABC — sign OK for sale_invoice, but wrong entity
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF002'"
    ).fetchone()["id"]
    with pytest.raises(ValidationError, match="Entity mismatch"):
        manual_match(matching_db, tx_id, "doc_acme_sale")


def test_manual_match_allows_intermediary_entity(matching_db):
    """Intermediary entity bypasses entity-identity check on manual match."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    client_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Client ABC'").fetchone()[
        "id"
    ]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_intermed",
            "hash_intermed",
            "sale_invoice",
            "Acme SPRL",
            "SALE-I01",
            "2025-01-10",
            "4132.23",
            "867.77",
            "5000.00",
            "s.pdf",
            acme_id,
        ),
    )
    # TX #2 is +5000 for Client ABC — different entity, should fail
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF002'"
    ).fetchone()["id"]
    with pytest.raises(ValidationError, match="Entity mismatch"):
        manual_match(matching_db, tx_id, "doc_acme_intermed")

    # Mark Client ABC as intermediary — now cross-entity match should succeed
    matching_db.execute("UPDATE entities SET is_intermediary = 1 WHERE id = ?", (client_id,))
    matching_db.commit()
    allocated, _ = manual_match(matching_db, tx_id, "doc_acme_intermed")
    assert allocated == Decimal("5000.00")


def test_book_with_document_rejects_entity_mismatch(matching_db):
    """book_bank_transaction with document_id rejects entity mismatch."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    with pytest.raises(ValidationError, match="Entity mismatch"):
        book_bank_transaction(matching_db, txns[0]["id"], "6110", document_id="doc_client_002")


def test_ambiguous_entity_amount_reported(matching_db):
    """Multiple docs with same entity+amount produce ambiguous results."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[0]

    # doc_acme_001 already exists with amount 121.00 for Acme.
    # Add a second document with the same entity and amount.
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_dup",
            "hash_dup",
            "purchase_invoice",
            "Acme SPRL",
            "INV-DUP",
            "2025-01-12",
            "100.00",
            "21.00",
            "121.00",
            "dup.pdf",
            acme_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)

    # TX #1 (Acme -121.00) should NOT match — ambiguous.
    ea_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    assert len(ea_matches) == 0

    # Should appear in ambiguous list instead.
    assert len(result.ambiguous) == 1
    amb = result.ambiguous[0]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    assert amb.bank_tx_id == txns[0]["id"]
    assert set(amb.document_ids) == {"doc_acme_001", "doc_acme_dup"}
    assert amb.amount == Decimal("121.00")


def test_ambiguous_reverse_multiple_txs_for_one_doc(matching_db):
    """Multiple bank TXs with same entity+amount for one document produce
    reverse-ambiguous results."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[0]

    # Add a second bank TX with the same entity and amount as the existing one.
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-02-10",
            "2025-02-10",
            "-121.00",
            "Acme SPRL",
            "REF_DUP",
            "batch2",
            "550",
            acme_id,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)

    # doc_acme_001 should NOT auto-match — two bank TXs compete for it.
    ea_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    acme_ea = [m for m in ea_matches if m.document_id == "doc_acme_001"]
    assert len(acme_ea) == 0

    # Should appear in ambiguous_reverse instead.
    assert len(result.ambiguous_reverse) == 1
    ar = result.ambiguous_reverse[0]
    assert ar.document_id == "doc_acme_001"
    assert len(ar.bank_tx_ids) == 2
    assert ar.amount == Decimal("121.00")


# --- structured_comm conflict filtering ---


def test_entity_amount_excludes_conflicting_structured_comm(matching_db):
    """Entity+amount match excluded when both sides have different structured comms."""
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
    ).fetchone()[0]

    # Give the bank tx a structured comm
    matching_db.execute(
        "UPDATE bank_transactions SET structured_comm = '+++111/1111/11114+++' WHERE id = ?",
        (tx_id,),
    )
    # Give the matching document a DIFFERENT structured comm
    matching_db.execute(
        "UPDATE documents SET structured_comm = '+++222/2222/22226+++' WHERE id = 'doc_acme_001'",
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    ea_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    assert len(ea_matches) == 0


def test_entity_amount_allows_matching_structured_comm(matching_db):
    """Match proceeds when both sides have the SAME structured comm (different delimiters).

    Strategy 1 normalises structured comms so +++/*** variants match there;
    if not, entity_amount still catches it.  Either strategy is correct.
    """
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
    ).fetchone()[0]

    matching_db.execute(
        "UPDATE bank_transactions SET structured_comm = '+++111/1111/11114+++' WHERE id = ?",
        (tx_id,),
    )
    matching_db.execute(
        "UPDATE documents SET structured_comm = '***111/1111/11114***' WHERE id = 'doc_acme_001'",
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched = [
        m
        for m in result.matches
        if m.document_id == "doc_acme_001" and m.strategy in ("entity_amount", "structured_comm")
    ]
    assert len(matched) == 1


def test_entity_amount_allows_when_only_one_has_structured_comm(matching_db):
    """Match proceeds when only the bank tx (or only the doc) has a structured comm."""
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
    ).fetchone()[0]

    matching_db.execute(
        "UPDATE bank_transactions SET structured_comm = '+++111/1111/11114+++' WHERE id = ?",
        (tx_id,),
    )
    # doc_acme_001 has no structured_comm (NULL from fixture)
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    ea_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    assert len(ea_matches) == 1


def _insert_entity_doc(conn, doc_id, entity_id, doc_date, amount="50.00"):
    """Minimal purchase doc for the given entity/date (window tests)."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'purchase_invoice', 'Telenet NV', ?, ?, '41.32', '8.68', ?, 't.pdf', ?)",
        (doc_id, "hash_" + doc_id, doc_id.upper(), doc_date, amount, entity_id),
    )


def test_entity_amount_rejects_doc_outside_one_year_window(matching_db):
    """Strategy 4 skips a same-entity, same-amount doc dated >365 days from the TX.

    Dense multi-year doc pools (subscriptions, receipts) would
    make cross-year coincidences pass the single-candidate test.
    """
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    # TX REF003: Telenet, 2025-02-01, -50.00 — doc dated ~20 months earlier
    _insert_entity_doc(matching_db, "doc_tel_old", telenet_id, "2023-06-01")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert not [m for m in result.matches if m.document_id == "doc_tel_old"]


def test_entity_amount_window_disambiguates_recurring_amounts(matching_db):
    """An out-of-window doc neither matches nor creates ambiguity: the single
    in-window doc still matches."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    _insert_entity_doc(matching_db, "doc_tel_old2", telenet_id, "2023-06-01")
    _insert_entity_doc(matching_db, "doc_tel_recent", telenet_id, "2025-01-25")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched = [m for m in result.matches if m.document_id in ("doc_tel_old2", "doc_tel_recent")]
    assert [m.document_id for m in matched] == ["doc_tel_recent"]
    assert matched[0].strategy == "entity_amount"


def test_entity_amount_excludes_undated_doc(matching_db):
    """A document whose date is empty cannot be window-verified — never matched by strategy 4.

    (The column is NOT NULL, but an empty string passes the constraint and is
    skipped when MatchContext parses dates.)
    """
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    _insert_entity_doc(matching_db, "doc_tel_undated", telenet_id, "")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert not [m for m in result.matches if m.document_id == "doc_tel_undated"]


def _insert_numbered_doc(conn, doc_id, entity_id, doc_date, document_number, amount="50.00"):
    """Purchase doc with an explicit document_number (invoice-reference tests)."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'purchase_invoice', 'Telenet NV', ?, ?, '41.32', '8.68', ?, 't.pdf', ?)",
        (doc_id, "hash_" + doc_id, document_number, doc_date, amount, entity_id),
    )


def test_entity_amount_declines_contradicting_invoice_reference(matching_db):
    """Strategy 4 declines when the TX free_comm names a *different* invoice.

    The TX carries 'INV00000001', the only amount-matching doc is invoice
    INV00000002 — a different pièce. The named reference is stronger negative
    evidence than the amount coincidence is positive.
    """
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    _insert_numbered_doc(matching_db, "doc_tel_otherref", telenet_id, "2025-01-20", "INV00000002")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ?, free_comm = ? WHERE bank_ref = 'REF003'",
        (telenet_id, "Betaling INV00000001"),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert not [m for m in result.matches if m.document_id == "doc_tel_otherref"]


def test_entity_amount_allows_when_doc_has_no_reference(matching_db):
    """The item-2 gate is conservative: a doc with no parsed reference number is
    still matchable even when the TX names an invoice (no positive contradiction)."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    # document_number empty -> no reference digits to contradict the TX
    _insert_numbered_doc(matching_db, "doc_tel_noref", telenet_id, "2025-01-20", "")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ?, free_comm = ? WHERE bank_ref = 'REF003'",
        (telenet_id, "Invoice 5520417"),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched = [m for m in result.matches if m.document_id == "doc_tel_noref"]
    assert len(matched) == 1
    assert matched[0].strategy == "entity_amount"


def test_entity_amount_allows_when_reference_matches(matching_db):
    """A TX naming the SAME invoice number the doc carries is not a contradiction —
    the pair resolves (via the document-number or entity+amount strategy)."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    _insert_numbered_doc(matching_db, "doc_tel_samref", telenet_id, "2025-01-20", "INV00000002")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ?, free_comm = ? WHERE bank_ref = 'REF003'",
        (telenet_id, "Betaling INV00000002"),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert [m for m in result.matches if m.document_id == "doc_tel_samref"]


def test_entity_amount_warns_on_submitted_vat_period_bleed(matching_db):
    """A proposed doc dated in an already-submitted VAT quarter (≠ the TX's quarter)
    raises a warning but still matches."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    # Doc in 2024-Q4 (within ±365d of the 2025-02-01 TX, which is 2025-Q1).
    _insert_numbered_doc(matching_db, "doc_tel_vat", telenet_id, "2024-11-15", "TEL-Q4-2024")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 4, '2025-01-20', '{}')"
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert [m for m in result.matches if m.document_id == "doc_tel_vat"]
    bleed = [
        w
        for w in result.warnings
        if isinstance(w, dict) and "VAT-period bleed" in w.get("text", "")
    ]
    assert len(bleed) == 1
    assert bleed[0]["document_id"] == "doc_tel_vat"


def test_no_vat_bleed_warning_when_same_quarter(matching_db):
    """No VAT-period-bleed warning when the doc and TX share a quarter (even if filed)."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    # Doc in 2025-Q1, same as the 2025-02-01 TX.
    _insert_numbered_doc(matching_db, "doc_tel_sameq", telenet_id, "2025-01-20", "TEL-Q1-2025")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 1, '2025-04-20', '{}')"
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    bleed = [
        w
        for w in result.warnings
        if isinstance(w, dict) and "VAT-period bleed" in w.get("text", "")
    ]
    assert not bleed


@pytest.mark.parametrize("marker", ["{}", ""])
def test_no_vat_bleed_warning_for_the_not_filed_marker(matching_db, marker):
    """A row with neither a submission date nor grids is the not-filed marker
    (vat.submission_is_filed): its quarter was never filed, so nothing bleeds,
    unlike the dated nil return in the bleed test above."""
    telenet_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Telenet'").fetchone()[0]
    _insert_numbered_doc(matching_db, "doc_tel_vat", telenet_id, "2024-11-15", "TEL-Q4-2024")
    matching_db.execute(
        "UPDATE bank_transactions SET entity_id = ? WHERE bank_ref = 'REF003'",
        (telenet_id,),
    )
    matching_db.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 4, '', ?)",
        (marker,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    assert [m for m in result.matches if m.document_id == "doc_tel_vat"]
    bleed = [
        w
        for w in result.warnings
        if isinstance(w, dict) and "VAT-period bleed" in w.get("text", "")
    ]
    assert not bleed


def test_ambiguous_resolved_by_structured_comm_conflict(matching_db):
    """Two docs match entity+amount but one has conflicting structured comm — resolved to 1."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[0]
    tx_id = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
    ).fetchone()[0]

    # Give the bank tx a structured comm
    matching_db.execute(
        "UPDATE bank_transactions SET structured_comm = '+++111/1111/11114+++' WHERE id = ?",
        (tx_id,),
    )

    # Add a second doc with same entity+amount but different structured comm
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file, entity_id, structured_comm) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_dup",
            "hash_dup",
            "purchase_invoice",
            "Acme SPRL",
            "INV-DUP",
            "2025-01-12",
            "100.00",
            "21.00",
            "121.00",
            "dup.pdf",
            acme_id,
            "+++999/9999/99997+++",
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    # doc_acme_dup excluded by conflicting comm, doc_acme_001 (no comm) still matches
    ea_matches = [m for m in result.matches if m.strategy == "entity_amount"]
    assert len(ea_matches) == 1
    assert ea_matches[0].document_id == "doc_acme_001"
    assert len(result.ambiguous) == 0


# --- multi-allocation: deallocation ---


def test_delete_allocation_keeps_entry_when_others_remain(matching_db):
    """Deleting one allocation keeps the journal entry if other allocations remain."""
    from komptine.matching import delete_allocation

    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_002",
            "hash_acme2",
            "purchase_invoice",
            "Acme SPRL",
            "INV-002",
            "2025-01-12",
            "50.00",
            "10.50",
            "60.50",
            "inv002.pdf",
            acme_entity_id,
        ),
    )
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-181.50' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(matching_db, txns[0]["id"], "6110")
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    manual_match(matching_db, txns[0]["id"], "doc_acme_002")

    # Delete first allocation
    alloc1 = matching_db.execute(
        "SELECT id FROM allocations WHERE document_id = 'doc_acme_001'"
    ).fetchone()
    delete_allocation(matching_db, alloc1["id"], username="tester", reason="wrong match")

    # Journal entry still exists
    entry = matching_db.execute(
        "SELECT id FROM journal_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    assert entry is not None

    # Second allocation still exists
    remaining = matching_db.execute(
        "SELECT COUNT(*) AS cnt FROM allocations WHERE bank_transaction_id = ?",
        (txns[0]["id"],),
    ).fetchone()
    assert remaining["cnt"] == 1


def test_delete_last_allocation_preserves_entry(matching_db):
    """Deleting the last allocation on a bank TX preserves its journal entry."""
    from komptine.matching import delete_allocation

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    entry_id = book_bank_transaction(matching_db, txns[0]["id"], "6110")
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")

    alloc = matching_db.execute(
        "SELECT id FROM allocations WHERE document_id = 'doc_acme_001'"
    ).fetchone()
    delete_allocation(matching_db, alloc["id"], username="tester", reason="wrong match")

    entry = matching_db.execute(
        "SELECT id FROM journal_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    assert entry is not None


# --- multi-allocation: audit ---


def test_allocation_audit_clean(matching_db):
    """No issues when allocations match amounts exactly."""
    from komptine.matching import allocation_audit

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")
    manual_match(matching_db, txns[1]["id"], "doc_client_002")

    audit = allocation_audit(matching_db)
    assert audit["errors"]["bank_over_allocated"] == []
    assert audit["errors"]["doc_over_allocated"] == []
    assert audit["warnings"]["bank_partially_allocated"] == []
    assert audit["warnings"]["doc_partially_allocated"] == []


def test_allocation_audit_partial(matching_db):
    """Partially allocated items show up in warnings."""
    from komptine.matching import allocation_audit

    # Make bank TX larger than document so allocation is partial for the TX
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-200.00' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    manual_match(matching_db, txns[0]["id"], "doc_acme_001")

    audit = allocation_audit(matching_db)
    assert len(audit["warnings"]["bank_partially_allocated"]) == 1
    assert audit["warnings"]["bank_partially_allocated"][0]["id"] == txns[0]["id"]
    assert audit["warnings"]["doc_partially_allocated"] == []


def test_enrich_bank_tx_allocations_exposes_alloc_id(matching_db):
    """The allocations array carries the allocation id.

    An agent needs it to call DELETE /match/allocation/{id} without hitting the
    slow /match/audit endpoint.
    """
    from komptine.api import _enrich_bank_tx_allocations

    tx = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE counterparty_name = 'Acme SPRL'"
    ).fetchone()
    manual_match(matching_db, tx["id"], "doc_acme_001")
    alloc_id = matching_db.execute(
        "SELECT id FROM allocations WHERE bank_transaction_id = ? AND document_id = ?",
        (tx["id"], "doc_acme_001"),
    ).fetchone()["id"]

    tx_dict = dict(
        matching_db.execute("SELECT * FROM bank_transactions WHERE id = ?", (tx["id"],)).fetchone()
    )
    _enrich_bank_tx_allocations(matching_db, [tx_dict])

    assert tx_dict["allocations"] == [
        {"id": alloc_id, "document_id": "doc_acme_001", "allocated_amount": "121.00"}
    ]


def test_allocation_audit_subtracts_offsets(matching_db):
    """A partial allocation whose remainder is explained by an offset is not flagged.

    Exercises the single-query offset aggregation: the offset must
    count for the TX whether it appears on the bank_transaction_id side or the
    offset_transaction_id side.
    """
    from komptine.matching import allocation_audit

    # Acme TX (-121) grown to -200; allocate the 121 doc → 79 remaining.
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-200.00' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.commit()
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]["id"]
    other_tx = txns[1]["id"]
    manual_match(matching_db, acme_tx, "doc_acme_001")

    # Without the offset the Acme TX is partially allocated (79 remaining).
    audit = allocation_audit(matching_db)
    assert any(e["id"] == acme_tx for e in audit["warnings"]["bank_partially_allocated"])

    # Add an offset of 79 with the Acme TX on the offset_transaction_id side to
    # confirm both sides of the aggregation are honoured.
    matching_db.execute(
        "INSERT INTO bank_transaction_offsets "
        "(bank_transaction_id, offset_transaction_id, amount) VALUES (?, ?, ?)",
        (other_tx, acme_tx, "79.00"),
    )
    matching_db.commit()

    audit = allocation_audit(matching_db)
    assert not any(e["id"] == acme_tx for e in audit["warnings"]["bank_partially_allocated"])
    assert not any(e["id"] == acme_tx for e in audit["errors"]["bank_over_allocated"])


# --- auto-match skips partially allocated items ---


def test_auto_match_skips_partially_allocated_tx(matching_db):
    """Partially allocated TX doesn't match doc at full amount."""
    from komptine.matching import _create_allocation

    acme_entity_id = matching_db.execute(
        "SELECT id FROM entities WHERE name = 'Acme SPRL'"
    ).fetchone()["id"]
    # Make bank TX larger than document, create a partial allocation
    matching_db.execute(
        "UPDATE bank_transactions SET amount = '-200.00' WHERE counterparty_name = 'Acme SPRL'"
    )
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_acme_small",
            "hash_small",
            "purchase_invoice",
            "Acme SPRL",
            "INV-SMALL",
            "2025-01-12",
            "20.00",
            "4.20",
            "24.20",
            "small.pdf",
            acme_entity_id,
        ),
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    _create_allocation(matching_db, txns[0]["id"], "doc_acme_small", Decimal("24.20"))
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    assert txns[0]["id"] not in matched_tx_ids


# --- FX document matching ---


def test_manual_match_fx_document_uses_bank_amount(matching_db):
    """FX documents: allocated amount = full bank amount, not document amount."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]  # -121.00 EUR

    # Create a USD document for the same entity (Acme, entity_id from fixture)
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_fx_usd",
            "hfx1",
            "purchase_invoice",
            "Acme SPRL",
            "FX-001",
            "2025-01-15",
            "100",
            "0",
            "100",
            "test.csv",
            "USD",
            acme_id,
        ),
    )
    matching_db.commit()

    amount, _ = manual_match(matching_db, tx_id, "doc_fx_usd")
    # Should use bank amount (121.00 EUR), not doc amount (100 USD)
    assert amount == Decimal("121.00")


def test_manual_match_fx_document_nets_an_offset(matching_db):
    """A refund offset leaves only the net toward an FX invoice — not the gross."""
    txns = matching_db.execute("SELECT id, amount FROM bank_transactions ORDER BY id").fetchall()
    charge_id = txns[0]["id"]  # -121.00 EUR
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    refund_id = matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
        "import_batch, account_code, entity_id) "
        "VALUES ('BE1', '2025-01-20', '2025-01-20', '21.00', 'Acme SPRL', 'REFUND1', "
        "'b1', '550', ?) RETURNING id",
        (acme_id,),
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES ('doc_fx_off', 'hfxoff', 'purchase_invoice', 'Acme SPRL', 'FX-OFF', "
        "'2025-01-15', '100', '0', '100', 'test.csv', 'USD', ?)",
        (acme_id,),
    )
    matching_db.commit()

    create_offset(matching_db, charge_id, refund_id, username="tester")

    amount, _ = manual_match(matching_db, charge_id, "doc_fx_off")
    assert amount == Decimal("100.00")  # 121.00 charged - 21.00 refunded


def test_fx_document_1_to_1_only(matching_db):
    """FX documents reject a second allocation."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_fx_gbp",
            "hfx2",
            "purchase_invoice",
            "Acme SPRL",
            "FX-002",
            "2025-01-15",
            "80",
            "0",
            "80",
            "test.csv",
            "GBP",
            acme_id,
        ),
    )
    # Two bank TXs for Acme
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "-40.00",
            "Acme SPRL",
            "REF-FX1",
            "batch2",
            "550",
            acme_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-02",
            "2025-03-02",
            "-45.00",
            "Acme SPRL",
            "REF-FX2",
            "batch2",
            "550",
            acme_id,
        ),
    )
    matching_db.commit()

    fx_txns = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref IN ('REF-FX1', 'REF-FX2') ORDER BY id"
    ).fetchall()

    manual_match(matching_db, fx_txns[0]["id"], "doc_fx_gbp")

    with pytest.raises(ValidationError, match="already has an allocation"):
        manual_match(matching_db, fx_txns[1]["id"], "doc_fx_gbp")


def test_allocation_audit_skips_fx_documents_without_rate(matching_db):
    """An FX doc is skipped (not flagged) when no year-end rate is available.

    Without a rate a native-vs-EUR comparison would falsely flag it, so the
    audit must skip it rather than compare 200 USD against 121 EUR.
    """
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    tx_id = txns[0]["id"]

    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_fx_audit",
            "hfx3",
            "purchase_invoice",
            "Acme SPRL",
            "FX-003",
            "2025-01-15",
            "200",
            "0",
            "200",
            "test.csv",
            "USD",
            acme_id,
        ),
    )
    matching_db.commit()

    manual_match(matching_db, tx_id, "doc_fx_audit")

    audit = allocation_audit(matching_db)
    # No USD rate seeded -> the FX doc must NOT appear as over/partial.
    fx_doc_ids = {e["id"] for e in audit["errors"]["doc_over_allocated"]}
    fx_doc_ids |= {e["id"] for e in audit["warnings"]["doc_partially_allocated"]}
    assert "doc_fx_audit" not in fx_doc_ids


def test_allocation_audit_flags_fx_under_allocation_with_rate(matching_db):
    """An FX doc grossly under-allocated vs its year-end EUR value is flagged."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    # USD 200 @ 0.85 = EUR 170; 1:1 match to a EUR 100 bank tx -> 41% short.
    matching_db.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('USD', 'EUR', '2025-12-31', '0.85')"
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, bank_ref, "
        "import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-02-01', '2025-02-01', '-100.00', 'Acme SPRL', 'fxref9', "
        "'b', '550', ?)",
        (acme_id,),
    )
    tx_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES (?, 'hfx4', 'purchase_invoice', 'Acme SPRL', 'FX-004', '2025-01-15', "
        "'200', '0', '200', 'test.csv', 'USD', ?)",
        ("doc_fx_under", acme_id),
    )
    matching_db.commit()

    manual_match(matching_db, tx_id, "doc_fx_under")

    audit = allocation_audit(matching_db)
    partial_ids = {e["id"] for e in audit["warnings"]["doc_partially_allocated"]}
    assert "doc_fx_under" in partial_ids


def test_fx_doc_excluded_from_candidates_after_allocation(matching_db):
    """An FX document already allocated should not appear as a match candidate."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    # USD doc: 150 USD
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "currency, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_fx_cand",
            "hfxc",
            "purchase_invoice",
            "Acme SPRL",
            "FX-C1",
            "2025-01-15",
            "150",
            "0",
            "150",
            "test.csv",
            "USD",
            acme_id,
        ),
    )
    # Two EUR bank TXs for Acme with similar amounts
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-16",
            "2025-01-16",
            "-130.00",
            "Acme SPRL",
            "REF-FX-C1",
            "batch2",
            "550",
            acme_id,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-17",
            "2025-01-17",
            "-135.00",
            "Acme SPRL",
            "REF-FX-C2",
            "batch2",
            "550",
            acme_id,
        ),
    )
    matching_db.commit()

    tx1 = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-FX-C1'"
    ).fetchone()["id"]
    tx2 = matching_db.execute(
        "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-FX-C2'"
    ).fetchone()["id"]

    # Allocate doc to tx1 (130 EUR allocated against 150 USD doc)
    manual_match(matching_db, tx1, "doc_fx_cand")

    # Now find candidates: doc_fx_cand must NOT appear for tx2
    candidates, _, _, _ = find_match_candidates(matching_db)
    fx_pairs = [(c.bank_tx_id, c.document_id) for c in candidates]
    assert (tx2, "doc_fx_cand") not in fx_pairs


# --- sign compatibility ---


class TestSignCompatible:
    """Unit tests for _sign_compatible()."""

    def test_purchase_invoice_requires_negative(self):
        assert _sign_compatible(Decimal("-100"), "purchase_invoice") is True
        assert _sign_compatible(Decimal("100"), "purchase_invoice") is False

    def test_sale_invoice_requires_positive(self):
        assert _sign_compatible(Decimal("100"), "sale_invoice") is True
        assert _sign_compatible(Decimal("-100"), "sale_invoice") is False

    def test_credit_note_purchase_reversal_requires_positive(self):
        assert _sign_compatible(Decimal("50"), "credit_note_purchase_reversal") is True
        assert _sign_compatible(Decimal("-50"), "credit_note_purchase_reversal") is False

    def test_credit_note_sale_reversal_requires_negative(self):
        assert _sign_compatible(Decimal("-50"), "credit_note_sale_reversal") is True
        assert _sign_compatible(Decimal("50"), "credit_note_sale_reversal") is False

    def test_neutral_types_accept_any_sign(self):
        for doc_type in ("tax_govt", "receipt", "other"):
            assert _sign_compatible(Decimal("100"), doc_type) is True
            assert _sign_compatible(Decimal("-100"), doc_type) is True


class TestManualMatchSignCheck:
    """manual_match() warns on sign-incompatible pairs but still matches."""

    def test_positive_bank_tx_warns_on_purchase_invoice(self, matching_db):
        """A positive bank entry matching a purchase invoice returns a warning."""
        acme_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Acme SPRL'"
        ).fetchone()["id"]
        # Create a positive bank TX for Acme (refund-like)
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-02-10",
                "2025-02-10",
                "121.00",
                "Acme SPRL",
                "REF-POS-ACME",
                "batch5",
                "550",
                acme_id,
            ),
        )
        matching_db.commit()
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-POS-ACME'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_acme_001")
        assert amount == Decimal("121.00")
        assert warning is not None
        assert "Sign mismatch" in warning
        assert "purchase_invoice" in warning

    def test_negative_bank_tx_warns_on_sale_invoice(self, matching_db):
        """A negative bank entry matching a sale invoice returns a warning."""
        client_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Client ABC'"
        ).fetchone()["id"]
        # Create a negative bank TX for Client ABC
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-02-10",
                "2025-02-10",
                "-5000.00",
                "Client ABC",
                "REF-NEG-CLI",
                "batch5",
                "550",
                client_id,
            ),
        )
        matching_db.commit()
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-NEG-CLI'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_client_002")
        assert amount == Decimal("5000.00")
        assert warning is not None
        assert "Sign mismatch" in warning
        assert "sale_invoice" in warning

    def test_negative_bank_tx_matches_purchase_invoice_no_warning(self, matching_db):
        """A negative bank entry matching a purchase invoice has no warning."""
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_acme_001")
        assert amount == Decimal("121.00")
        assert warning is None

    def test_positive_bank_tx_matches_sale_invoice_no_warning(self, matching_db):
        """A positive bank entry matching a sale invoice has no warning."""
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF002'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_client_002")
        assert amount == Decimal("5000.00")
        assert warning is None

    def test_positive_bank_tx_matches_credit_note_purchase_reversal(self, matching_db):
        """A positive bank entry matches a purchase credit note without warning."""
        acme_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Acme SPRL'"
        ).fetchone()["id"]
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_cn_purch",
                "hash_cnp",
                "credit_note_purchase_reversal",
                "Acme SPRL",
                "CN-001",
                "2025-01-20",
                "100.00",
                "21.00",
                "121.00",
                "cn.pdf",
                acme_id,
            ),
        )
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-01-25",
                "2025-01-25",
                "121.00",
                "Acme SPRL",
                "REF-CN1",
                "batch3",
                "550",
                acme_id,
            ),
        )
        matching_db.commit()
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-CN1'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_cn_purch")
        assert amount == Decimal("121.00")
        assert warning is None

    def test_negative_bank_tx_warns_on_credit_note_purchase_reversal(self, matching_db):
        """A negative bank entry matching a purchase credit note returns a warning."""
        acme_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Acme SPRL'"
        ).fetchone()["id"]
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_cn_purch2",
                "hash_cnp2",
                "credit_note_purchase_reversal",
                "Acme SPRL",
                "CN-002",
                "2025-01-20",
                "100.00",
                "21.00",
                "121.00",
                "cn2.pdf",
                acme_id,
            ),
        )
        matching_db.commit()
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
        ).fetchone()["id"]
        amount, warning = manual_match(matching_db, tx_id, "doc_cn_purch2")
        assert amount == Decimal("121.00")
        assert warning is not None
        assert "Sign mismatch" in warning


class TestAutoMatchSignWarnings:
    """Auto-match still matches sign-incompatible pairs but flags warnings."""

    def test_structured_comm_warns_on_sign_mismatch(self, matching_db):
        """Structured comm match with wrong sign produces a warning."""
        client_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Client ABC'"
        ).fetchone()["id"]
        # Create a purchase_invoice for Client ABC with the same structured_comm
        # as the positive +5000 TX — same entity, wrong document_type for the sign
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, structured_comm, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_sc_wrong",
                "hash_scw",
                "purchase_invoice",
                "Client ABC",
                "SC-001",
                "2025-01-10",
                "4132.23",
                "867.77",
                "5000.00",
                "sc.pdf",
                "+++123/4567/89002+++",
                client_id,
            ),
        )
        # Remove the sale_invoice that also has this structured_comm
        matching_db.execute(
            "UPDATE documents SET structured_comm = NULL WHERE id = 'doc_client_002'"
        )
        matching_db.commit()
        result = _run_production_match(matching_db)
        comm_matches = [m for m in result.matches if m.document_id == "doc_sc_wrong"]
        assert len(comm_matches) == 1
        sign_warnings = [w for w in result.warnings if "Sign mismatch" in w["text"]]
        assert any("doc_sc_wrong" in w["text"] for w in sign_warnings)

    def test_entity_amount_rejects_sign_mismatch(self, matching_db):
        """Entity+amount match with wrong sign is excluded, not just warned."""
        client_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Client ABC'"
        ).fetchone()["id"]
        matching_db.execute("UPDATE documents SET structured_comm = NULL")
        matching_db.execute("UPDATE bank_transactions SET structured_comm = NULL")
        # Remove the sale_invoice so only the wrong-sign doc remains for this entity+amount
        matching_db.execute("DELETE FROM documents WHERE id = 'doc_client_002'")
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "doc_wrong_sign",
                "hash_ws",
                "purchase_invoice",
                "Client ABC",
                "WS-001",
                "2025-01-15",
                "4132.23",
                "867.77",
                "5000.00",
                "ws.pdf",
                client_id,
            ),
        )
        matching_db.commit()
        result = _run_production_match(matching_db)
        ea_matches = [m for m in result.matches if m.document_id == "doc_wrong_sign"]
        assert len(ea_matches) == 0

    def test_no_sign_warning_for_compatible_match(self, matching_db):
        """Compatible matches produce no sign warnings."""
        result = _run_production_match(matching_db)
        sign_warnings = [w for w in result.warnings if "Sign mismatch" in w["text"]]
        assert len(sign_warnings) == 0


class TestAllocationAuditSignMismatch:
    """allocation_audit() reports sign mismatches in existing allocations."""

    def test_sign_mismatch_in_audit(self, matching_db):
        """A sign-incompatible allocation shows up in audit errors."""
        acme_id = matching_db.execute(
            "SELECT id FROM entities WHERE name = 'Acme SPRL'"
        ).fetchone()["id"]
        # Create a positive bank TX for Acme (same entity as doc_acme_001)
        matching_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "BE123",
                "2025-02-15",
                "2025-02-15",
                "121.00",
                "Acme SPRL",
                "REF-POS-AUD",
                "batch6",
                "550",
                acme_id,
            ),
        )
        matching_db.commit()
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF-POS-AUD'"
        ).fetchone()["id"]
        manual_match(matching_db, tx_id, "doc_acme_001")

        audit = allocation_audit(matching_db)
        mismatches = audit["errors"]["sign_mismatches"]
        assert len(mismatches) >= 1
        assert any(m["doc_id"] == "doc_acme_001" for m in mismatches)

    def test_no_sign_mismatch_for_compatible_allocation(self, matching_db):
        """A sign-compatible allocation doesn't appear in sign_mismatches."""
        # Match negative TX#1 (-121) to purchase_invoice doc_acme_001
        tx_id = matching_db.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = 'REF001'"
        ).fetchone()["id"]
        manual_match(matching_db, tx_id, "doc_acme_001")

        audit = allocation_audit(matching_db)
        mismatches = audit["errors"]["sign_mismatches"]
        assert len(mismatches) == 0


# --- Strategy 5: amount + date ---


def _amount_date_fixture(db_conn):
    """Set up entities, bank TX, and document with different entities for amount+date matching."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha SA', 'supplier')")
    alpha_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha SPRL', 'supplier')")
    alpha_sprl_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-15",
            "2025-03-15",
            "-200.00",
            "Alpha SA",
            "REF-AD1",
            "batch1",
            "550",
            alpha_id,
        ),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_alpha_001",
            "hash_ad1",
            "purchase_invoice",
            "Alpha SPRL",
            "INV-AD1",
            "2025-03-10",
            "165.29",
            "34.71",
            "200.00",
            "inv_ad1.pdf",
            alpha_sprl_id,
        ),
    )
    db_conn.commit()
    return tx_id, alpha_id, alpha_sprl_id


def test_amount_date_different_entities_not_matched(db_conn):
    """Strategy 5: a cross-entity amount+date pair is a warning, not a candidate."""
    tx_id, _alpha_id, _alpha_sprl_id = _amount_date_fixture(db_conn)
    result = _run_production_match(db_conn, dry_run=True)
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert ad_matches == []
    skip_warnings = [
        w
        for w in result.warnings
        if isinstance(w, dict)
        and w.get("bank_tx_id") == tx_id
        and w.get("document_id") == "doc_alpha_001"
    ]
    assert len(skip_warnings) == 1
    assert "different entities" in skip_warnings[0]["text"]


def test_amount_date_apply_does_not_merge_entities(db_conn):
    """Applying auto-match never fuses two different entities or allocates across them."""
    tx_id, alpha_id, alpha_sprl_id = _amount_date_fixture(db_conn)
    _run_production_match(db_conn, dry_run=False)

    # Both entities survive untouched
    for eid in (alpha_id, alpha_sprl_id):
        assert db_conn.execute("SELECT id FROM entities WHERE id = ?", (eid,)).fetchone()

    # Bank TX keeps its own entity; no allocation was created
    tx_entity = db_conn.execute(
        "SELECT entity_id FROM bank_transactions WHERE id = ?", (tx_id,)
    ).fetchone()["entity_id"]
    assert tx_entity == alpha_id
    alloc = db_conn.execute(
        "SELECT * FROM allocations WHERE bank_transaction_id = ?", (tx_id,)
    ).fetchone()
    assert alloc is None


def test_amount_date_intermediary_matches_without_merge(db_conn):
    """Strategy 5: an intermediary TX entity matches cross-entity; nothing is merged."""
    tx_id, alpha_id, alpha_sprl_id = _amount_date_fixture(db_conn)
    db_conn.execute("UPDATE entities SET is_intermediary = 1 WHERE id = ?", (alpha_id,))
    db_conn.commit()

    result = _run_production_match(db_conn, dry_run=False)
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert len(ad_matches) == 1
    assert ad_matches[0].bank_tx_id == tx_id
    assert ad_matches[0].document_id == "doc_alpha_001"
    assert ad_matches[0].entity_merge is None

    alloc = db_conn.execute(
        "SELECT * FROM allocations WHERE bank_transaction_id = ? AND document_id = ?",
        (tx_id, "doc_alpha_001"),
    ).fetchone()
    assert alloc is not None

    # Both entities survive; each side keeps its own
    for eid in (alpha_id, alpha_sprl_id):
        assert db_conn.execute("SELECT id FROM entities WHERE id = ?", (eid,)).fetchone()
    tx_entity = db_conn.execute(
        "SELECT entity_id FROM bank_transactions WHERE id = ?", (tx_id,)
    ).fetchone()["entity_id"]
    assert tx_entity == alpha_id


def test_amount_date_dry_run_no_merge(db_conn):
    """Dry run should NOT merge entities."""
    _, _, alpha_sprl_id = _amount_date_fixture(db_conn)
    _run_production_match(db_conn, dry_run=True)

    source = db_conn.execute("SELECT id FROM entities WHERE id = ?", (alpha_sprl_id,)).fetchone()
    assert source is not None


def test_amount_date_one_side_no_entity(db_conn):
    """The CLI proposes but refuses a match when the document lacks an entity."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta NV', 'supplier')")
    beta_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-01",
            "2025-04-01",
            "-75.00",
            "Beta NV",
            "REF-B1",
            "batch1",
            "550",
            beta_id,
        ),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_beta_001",
            "hash_b1",
            "purchase_invoice",
            "Beta NV",
            "INV-B1",
            "2025-03-20",
            "62.00",
            "13.00",
            "75.00",
            "inv_b1.pdf",
            None,
        ),
    )
    db_conn.commit()

    result = _run_production_match(db_conn, dry_run=True)
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert len(ad_matches) == 1
    assert ad_matches[0].entity_merge is None  # a missing party, not a merge proposal

    result2 = _run_production_match(db_conn, dry_run=False)
    assert [m for m in result2.matches if m.strategy == "amount_date"] == []
    assert [(c.document_id, reason) for c, reason in result2.skipped] == [
        ("doc_beta_001", "Document doc_beta_001 has no entity; assign an entity before matching")
    ]
    assert db_conn.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 0
    doc_entity = db_conn.execute(
        "SELECT entity_id FROM documents WHERE id = 'doc_beta_001'"
    ).fetchone()["entity_id"]
    assert doc_entity is None


def test_amount_date_neither_entity_no_match(db_conn):
    """Strategy 5: both sides have no entity — no match."""
    from komptine.accounts import add_account
    from komptine.matching import _build_match_context, _match_by_amount_date

    add_account(db_conn, "550", "Banque", "asset")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-05-01", "2025-05-01", "-30.00", None, "REF-N1", "batch1", "550", None),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_none_001",
            "hash_n1",
            "purchase_invoice",
            "Unknown",
            "INV-N1",
            "2025-05-01",
            "24.79",
            "5.21",
            "30.00",
            "inv_n1.pdf",
            None,
        ),
    )
    db_conn.commit()

    ctx = _build_match_context(db_conn)
    matches, _, _, _ = _match_by_amount_date(ctx)
    assert len(matches) == 0


def test_amount_date_too_far(db_conn):
    """Strategy 5: amount matches but date > 62 days apart — no match."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Far SA', 'supplier')")
    eid = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Far SPRL', 'supplier')")
    eid2 = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-06-01", "2025-06-01", "-100.00", "Far SA", "REF-F1", "batch1", "550", eid),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_far_001",
            "hash_f1",
            "purchase_invoice",
            "Far SPRL",
            "INV-F1",
            "2025-03-01",
            "82.64",
            "17.36",
            "100.00",
            "inv_f1.pdf",
            eid2,
        ),
    )
    db_conn.commit()

    result = _run_production_match(db_conn, dry_run=True)
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert len(ad_matches) == 0


def test_amount_date_ambiguous(db_conn):
    """Strategy 5: two docs match same amount+date → reported as ambiguous."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Gamma SA', 'supplier')")
    gamma_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Gamma-A', 'supplier')")
    ga_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Gamma-B', 'supplier')")
    gb_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-15",
            "2025-04-15",
            "-50.00",
            "Gamma SA",
            "REF-G1",
            "batch1",
            "550",
            gamma_id,
        ),
    )
    for suffix, eid in [("A", ga_id), ("B", gb_id)]:
        db_conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"doc_gamma_{suffix}",
                f"hash_g{suffix}",
                "purchase_invoice",
                f"Gamma-{suffix}",
                f"INV-G{suffix}",
                "2025-04-10",
                "41.32",
                "8.68",
                "50.00",
                f"inv_g{suffix}.pdf",
                eid,
            ),
        )
    db_conn.commit()

    result = _run_production_match(db_conn, dry_run=True)
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert len(ad_matches) == 0
    assert len(result.ambiguous) > 0


def test_amount_date_same_entity_resolved_by_date(db_conn):
    """Strategy 5 can resolve strategy 4 ambiguity using the date filter."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Delta NV', 'supplier')")
    delta_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Two bank TXs, same entity, same amount, different dates
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-01-15",
            "2025-01-15",
            "-80.00",
            "Delta NV",
            "REF-D1",
            "batch1",
            "550",
            delta_id,
        ),
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-06-15",
            "2025-06-15",
            "-80.00",
            "Delta NV",
            "REF-D2",
            "batch1",
            "550",
            delta_id,
        ),
    )
    # Two docs, same entity, same amount, different dates
    for suffix, doc_date in [("jan", "2025-01-10"), ("jun", "2025-06-10")]:
        db_conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"doc_delta_{suffix}",
                f"hash_d{suffix}",
                "purchase_invoice",
                "Delta NV",
                f"INV-D{suffix}",
                doc_date,
                "66.12",
                "13.88",
                "80.00",
                f"inv_d{suffix}.pdf",
                delta_id,
            ),
        )
    db_conn.commit()

    result = _run_production_match(db_conn, dry_run=True)
    # Strategy 4 would be ambiguous (2 TXs, 2 docs, same entity+amount)
    # Strategy 5 resolves via date proximity
    ad_matches = [m for m in result.matches if m.strategy == "amount_date"]
    assert len(ad_matches) == 2
    match_pairs = {(m.bank_tx_id, m.document_id) for m in ad_matches}
    tx1 = db_conn.execute("SELECT id FROM bank_transactions WHERE bank_ref = 'REF-D1'").fetchone()[
        "id"
    ]
    tx2 = db_conn.execute("SELECT id FROM bank_transactions WHERE bank_ref = 'REF-D2'").fetchone()[
        "id"
    ]
    assert (tx1, "doc_delta_jan") in match_pairs
    assert (tx2, "doc_delta_jun") in match_pairs


# ---------------------------------------------------------------------------
# attribution_audit
# ---------------------------------------------------------------------------


def test_attribution_audit_entity_locks(matching_db):
    """entity_locks section counts locked/unlocked booked transactions."""
    from komptine.matching import add_rule

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    add_rule(matching_db, entity_id=acme_id, account_code="6110")

    book_bank_transaction(matching_db, txns[0]["id"], "6110")
    matching_db.commit()

    result = attribution_audit(matching_db)
    locks = {ln["entity_id"]: ln for ln in result["entity_locks"]}
    assert acme_id in locks
    assert locks[acme_id]["unlocked"] == 1
    assert locks[acme_id]["locked"] == 0

    matching_db.execute(
        "UPDATE bank_transactions SET account_locked = 1 WHERE id = ?",
        (txns[0]["id"],),
    )
    matching_db.commit()

    result = attribution_audit(matching_db)
    locks = {ln["entity_id"]: ln for ln in result["entity_locks"]}
    assert locks[acme_id]["locked"] == 1
    assert locks[acme_id]["unlocked"] == 0


def test_attribution_audit_unbooked_in_split_entities(matching_db):
    """Entities with booked + unbooked transactions appear in split_entities."""
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]

    # Add a second unbooked tx for Acme
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-01",
            "2025-03-01",
            "-30.00",
            "Acme SPRL",
            "REF_EXTRA",
            "batch1",
            "550",
            acme_id,
        ),
    )

    # Book one tx to one account
    book_bank_transaction(matching_db, txns[0]["id"], "6110")

    # Book the telenet tx to a different account to avoid unrelated noise
    book_bank_transaction(matching_db, txns[2]["id"], "6110")
    matching_db.commit()

    result = attribution_audit(matching_db)
    acme_splits = [s for s in result["split_entities"] if s["entity_id"] == acme_id]
    assert len(acme_splits) == 1
    entry = acme_splits[0]
    assert len(entry["accounts"]) == 1
    assert "unbooked" in entry
    assert entry["unbooked"]["tx_count"] == 1


def test_attribution_audit_discrepancy(matching_db):
    """Entities booked to an account that doesn't match their rule show up as discrepancies."""
    from komptine.matching import add_rule

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]

    add_rule(matching_db, entity_id=acme_id, account_code="700")
    book_bank_transaction(matching_db, txns[0]["id"], "6110")
    matching_db.commit()

    result = attribution_audit(matching_db)
    acme_disc = [d for d in result["discrepancies"] if d["entity_id"] == acme_id]
    assert len(acme_disc) == 1
    assert acme_disc[0]["has_rule_mismatch"] is True


# ── Offset tests ────────────────────────────────────────────────────────


@pytest.fixture
def offset_db(db_conn):
    """DB with an entity, two opposite-sign bank TXs, for offset tests."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Test Co', 'supplier')"
    )

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (1, 'BE123', '2025-01-15', '2025-01-15', '-300', 'Test Co', "
        "'R1', 'b1', '550', 1)"
    )
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (2, 'BE123', '2025-01-20', '2025-01-20', '300', 'Test Co', "
        "'R2', 'b1', '550', 1)"
    )
    db_conn.commit()
    return db_conn


def test_create_offset_basic(offset_db):
    from komptine.matching import create_offset, get_offsets_for_tx

    result = create_offset(offset_db, 1, 2, note="deposit refund", username="test")
    assert result["amount"] == "300"
    assert result["note"] == "deposit refund"

    offsets = get_offsets_for_tx(offset_db, 1)
    assert len(offsets) == 1
    assert offsets[0]["amount"] == "300"

    offsets2 = get_offsets_for_tx(offset_db, 2)
    assert len(offsets2) == 1


def test_create_offset_same_sign_rejected(offset_db):
    offset_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (3, 'BE123', '2025-01-25', '2025-01-25', '-200', 'Test Co', "
        "'R3', 'b1', '550', 1)"
    )
    offset_db.commit()

    from komptine.matching import create_offset

    with pytest.raises(ValidationError, match="opposite signs"):
        create_offset(offset_db, 1, 3, username="test")


def test_create_offset_different_entity_rejected(offset_db):
    offset_db.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (2, 'Other Co', 'supplier')"
    )
    offset_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (4, 'BE123', '2025-01-25', '2025-01-25', '100', 'Other Co', "
        "'R4', 'b1', '550', 2)"
    )
    offset_db.commit()

    from komptine.matching import create_offset

    with pytest.raises(ValidationError, match="different entities"):
        create_offset(offset_db, 1, 4, username="test")


def test_create_offset_duplicate_rejected(offset_db):
    from komptine.matching import create_offset

    create_offset(offset_db, 1, 2, username="test")
    with pytest.raises(ValidationError):
        create_offset(offset_db, 1, 2, username="test")


def test_delete_offset(offset_db):
    from komptine.matching import create_offset, delete_offset, get_offsets_for_tx

    create_offset(offset_db, 1, 2, username="test")
    offsets = get_offsets_for_tx(offset_db, 1)
    assert len(offsets) == 1

    delete_offset(offset_db, offsets[0]["id"], username="test")
    assert get_offsets_for_tx(offset_db, 1) == []


def test_create_offset_writes_audit_trail_on_both_txs(offset_db):
    from komptine.audit import get_audit_log
    from komptine.matching import create_offset

    create_offset(offset_db, 1, 2, note="deposit refund", username="alice")

    for tx_id, other_id in ((1, 2), (2, 1)):
        trail = get_audit_log(offset_db, "bank_transaction", tx_id)
        entries = [e for e in trail if e["action"] == "offset_create"]
        assert len(entries) == 1
        assert entries[0]["username"] == "alice"
        changes = entries[0]["changes"]
        assert changes["offset"]["old"] is None
        new = changes["offset"]["new"]
        assert new["amount"] == "300"
        assert new["note"] == "deposit refund"
        assert new["other_transaction_id"] == other_id
        assert {new["bank_transaction_id"], new["offset_transaction_id"]} == {1, 2}


def test_delete_offset_snapshots_deleted_row_in_audit_trail(offset_db):
    from komptine.audit import get_audit_log
    from komptine.matching import create_offset, delete_offset, get_offsets_for_tx

    create_offset(offset_db, 1, 2, note="deposit refund", username="alice")
    offset_id = get_offsets_for_tx(offset_db, 1)[0]["id"]

    delete_offset(offset_db, offset_id, username="bob")

    for tx_id, other_id in ((1, 2), (2, 1)):
        trail = get_audit_log(offset_db, "bank_transaction", tx_id)
        entries = [e for e in trail if e["action"] == "offset_delete"]
        assert len(entries) == 1
        assert entries[0]["username"] == "bob"
        changes = entries[0]["changes"]
        assert changes["offset"]["new"] is None
        old = changes["offset"]["old"]
        assert old["offset_id"] == offset_id
        assert old["amount"] == "300"
        assert old["note"] == "deposit refund"
        assert old["other_transaction_id"] == other_id
        assert "created_at" in old


def test_count_live_duplicate_documents(offset_db):
    """Pool-visible composite twins count; marked copies and loose same-number
    families (client/policy numbers on distinct docs) don't."""
    from komptine.matching import count_live_duplicate_documents

    def add_doc(doc_id, composite, number, date, duplicate_of=None):
        offset_db.execute(
            "INSERT INTO documents (id, composite_hash, document_type, "
            "supplier_or_customer, document_number, document_date, "
            "amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
            "entity_id, duplicate_of) "
            "VALUES (?, ?, 'purchase_invoice', 'Test Co', ?, ?, "
            "'100.00', '0.00', '100.00', 'test.pdf', 1, ?)",
            (doc_id, composite, number, date, duplicate_of),
        )

    assert count_live_duplicate_documents(offset_db) == (0, 0)

    # Same pièce imported twice → same composite → counted
    add_doc("d" * 32, "same-composite", "INV-1", "2025-01-10")
    add_doc("e" * 32, "same-composite", "INV-1", "2025-01-10")
    # Same document_number (policy/client ref) on different dates → distinct
    # composites → NOT counted
    add_doc("f" * 32, "other-1", "POLICY-9", "2025-02-01")
    add_doc("a" * 32, "other-2", "POLICY-9", "2025-03-01")
    offset_db.commit()
    assert count_live_duplicate_documents(offset_db) == (1, 1)

    # Marking one twin removes it from the pool → no longer counted
    offset_db.execute("UPDATE documents SET duplicate_of = ? WHERE id = ?", ("d" * 32, "e" * 32))
    offset_db.commit()
    assert count_live_duplicate_documents(offset_db) == (0, 0)


def test_create_offset_rejects_diverging_booked_accounts(offset_db):
    """Both sides booked to different non-55 accounts → offset refused."""
    from komptine.accounts import add_account
    from komptine.matching import book_bank_transaction, create_offset

    add_account(offset_db, "7000", "Ventes", "income")
    book_bank_transaction(offset_db, 1, "6110")
    book_bank_transaction(offset_db, 2, "7000")

    with pytest.raises(ValidationError, match="different accounts"):
        create_offset(offset_db, 1, 2, username="test")


def test_create_offset_same_account_booked_ok(offset_db):
    """Both sides booked to the same account → offset allowed."""
    from komptine.matching import book_bank_transaction, create_offset

    book_bank_transaction(offset_db, 1, "6110")
    book_bank_transaction(offset_db, 2, "6110")

    result = create_offset(offset_db, 1, 2, username="test")
    assert result["amount"] == "300"


def test_create_offset_one_side_unbooked_ok(offset_db):
    """Account symmetry is only checkable when both sides are booked."""
    from komptine.matching import book_bank_transaction, create_offset

    book_bank_transaction(offset_db, 1, "6110")

    result = create_offset(offset_db, 1, 2, username="test")
    assert result["amount"] == "300"


def test_create_offset_rejects_implied_vat_target(offset_db):
    """Offsetting a tx that carries an implied-VAT link is refused."""
    from komptine.matching import create_offset

    offset_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (5, 'BE123', '2025-01-05', '2025-01-05', '-300', 'Test Co', "
        "'R5', 'b1', '550', 1)"
    )
    offset_db.execute(
        "INSERT INTO bank_transaction_implied_vat "
        "(bank_transaction_id, source_bank_transaction_id) VALUES (1, 5)"
    )
    offset_db.commit()

    with pytest.raises(ValidationError, match="implied-VAT"):
        create_offset(offset_db, 1, 2, username="test")
    # Symmetric: the implied target may be passed as either argument
    with pytest.raises(ValidationError, match="implied-VAT"):
        create_offset(offset_db, 2, 1, username="test")


def test_offset_reduces_remaining_bank_amount(offset_db):
    from komptine.matching import _remaining_bank_amount, create_offset

    assert _remaining_bank_amount(offset_db, 1, Decimal("300")) == Decimal("300")

    create_offset(offset_db, 1, 2, username="test")

    assert _remaining_bank_amount(offset_db, 1, Decimal("300")) == Decimal("0")
    assert _remaining_bank_amount(offset_db, 2, Decimal("300")) == Decimal("0")


def test_offset_partial_amount(offset_db):
    """When one side is larger, offset amount = min(remaining on each side)."""
    offset_db.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (5, 'BE123', '2025-02-01', '2025-02-01', '100', 'Test Co', "
        "'R5', 'b1', '550', 1)"
    )
    offset_db.commit()

    from komptine.matching import _remaining_bank_amount, create_offset

    result = create_offset(offset_db, 1, 5, username="test")
    assert result["amount"] == "100"

    assert _remaining_bank_amount(offset_db, 1, Decimal("300")) == Decimal("200")
    assert _remaining_bank_amount(offset_db, 5, Decimal("100")) == Decimal("0")


def test_offset_self_rejected(offset_db):
    from komptine.matching import create_offset

    with pytest.raises(ValidationError, match="against itself"):
        create_offset(offset_db, 1, 1, username="test")


# --- Dry-run filtering by remaining amount ---


def test_dry_run_excludes_fully_allocated_tx(matching_db):
    """Dry run must not return candidates for TXs that are fully allocated."""
    from komptine.matching import _create_allocation

    txns = matching_db.execute("SELECT id, amount FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR, Acme SPRL

    # Allocate the TX fully (exact match amount)
    _create_allocation(matching_db, acme_tx["id"], "doc_acme_001", Decimal("121.00"))
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    assert acme_tx["id"] not in matched_tx_ids


def test_dry_run_excludes_fully_allocated_doc(matching_db):
    """Dry run must not return candidates for documents with no remaining amount."""
    from komptine.matching import _create_allocation

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR
    _create_allocation(matching_db, acme_tx["id"], "doc_acme_001", Decimal("121.00"))
    matching_db.commit()

    # Add a second TX for same entity with same amount — should not match the
    # already-consumed document.
    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-01-16', '2025-01-16', '-121.00', 'Acme SPRL', "
        "'REF_DUP', 'batch2', '550', ?)",
        (acme_eid,),
    )
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_doc_ids = {m.document_id for m in result.matches}
    assert "doc_acme_001" not in matched_doc_ids


def test_dry_run_excludes_tx_consumed_by_alloc_plus_offset(matching_db):
    """TX fully consumed by allocations + offsets must not appear in dry run."""
    from komptine.matching import _create_allocation, create_offset

    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR

    # Allocate 60 of 121
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_part', 'hp', 'purchase_invoice', 'Acme SPRL', 'P-01', "
        "'2025-01-12', '49.59', '10.41', '60.00', 'p.pdf', ?)",
        (acme_eid,),
    )
    matching_db.commit()
    _create_allocation(matching_db, acme_tx["id"], "doc_part", Decimal("60.00"))
    matching_db.commit()

    # Offset the remaining 61 against a positive TX
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', '2025-01-17', '2025-01-17', '61.00', 'Acme SPRL', "
        "'REF_OFF', 'batch2', '550', ?)",
        (acme_eid,),
    )
    matching_db.commit()
    off_tx_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_offset(matching_db, acme_tx["id"], off_tx_id, username="test")
    matching_db.commit()

    result = _run_production_match(matching_db, dry_run=True)
    matched_tx_ids = {m.bank_tx_id for m in result.matches}
    assert acme_tx["id"] not in matched_tx_ids


def test_dry_run_caps_candidate_amount_to_remaining(matching_db):
    """Post-filter caps proposed amount at min(remaining_bank, remaining_doc)."""
    from komptine.matching import _create_allocation, find_match_candidates

    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR

    # Partially allocate 50 of the 121 TX against a small doc
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_50', 'h50', 'purchase_invoice', 'Acme SPRL', 'INV-50', "
        "'2025-01-12', '41.32', '8.68', '50.00', '50.pdf', ?)",
        (acme_eid,),
    )
    matching_db.commit()
    _create_allocation(matching_db, acme_tx["id"], "doc_50", Decimal("50.00"))
    matching_db.commit()

    # doc_acme_001 (121.00) matches the TX's full amount via entity_amount
    # strategy, but the TX only has 71.00 remaining. The post-filter should
    # cap the candidate amount to 71.00 instead of rejecting it.
    candidates, _, _, _ = find_match_candidates(matching_db)
    acme_candidates = [c for c in candidates if c.bank_tx_id == acme_tx["id"]]
    assert len(acme_candidates) == 1
    assert acme_candidates[0].document_id == "doc_acme_001"
    assert acme_candidates[0].amount == Decimal("71.00")


def test_capacity_filter_proposes_replacement_when_near_fully_allocated(matching_db):
    """When remaining < 10% but doc has full capacity, propose as replacement."""
    from komptine.matching import _create_allocation, find_match_candidates

    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR

    # Allocate 118 of 121 — only 3.00 remaining (2.5%, well under 10%)
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_118', 'h118', 'purchase_invoice', 'Acme SPRL', 'INV-118', "
        "'2025-01-12', '97.52', '20.48', '118.00', '118.pdf', ?)",
        (acme_eid,),
    )
    matching_db.commit()
    _create_allocation(matching_db, acme_tx["id"], "doc_118", Decimal("118.00"))
    matching_db.commit()

    # doc_acme_001 (121.00) matches the TX's full amount but only 3.00 remains.
    # Should be proposed as replacement (unlink old allocation, link new doc).
    candidates, _, _, _ = find_match_candidates(matching_db)
    acme_candidates = [c for c in candidates if c.bank_tx_id == acme_tx["id"]]
    assert len(acme_candidates) == 1
    assert acme_candidates[0].match_type == "replacement"
    assert acme_candidates[0].amount == Decimal("121.00")
    assert acme_candidates[0].document_id == "doc_acme_001"


def test_complement_matching_by_remaining_amount(matching_db):
    """When a TX is partially allocated, a doc matching the remainder is a complement."""
    from komptine.matching import _create_allocation, find_match_candidates

    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR

    # Allocate 80 of 121 — 41.00 remaining
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_80', 'h80', 'purchase_invoice', 'Acme SPRL', 'INV-80', "
        "'2025-01-12', '66.12', '13.88', '80.00', '80.pdf', ?)",
        (acme_eid,),
    )
    # Also allocate doc_acme_001 (121.00 fixture doc) elsewhere so it's not
    # available for the main pass — forces complement discovery.
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', 'EUR', '2025-01-20', '2025-01-20', '-121.00', 'ACME', "
        "'REF-OTHER', 'batch1', '550', ?)",
        (acme_eid,),
    )
    other_tx = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.commit()
    _create_allocation(matching_db, other_tx, "doc_acme_001", Decimal("121.00"))
    _create_allocation(matching_db, acme_tx["id"], "doc_80", Decimal("80.00"))
    matching_db.commit()

    # Add a doc whose amount matches the remaining 41.00
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_41', 'h41', 'purchase_invoice', 'Acme SPRL', 'INV-41', "
        "'2025-01-12', '33.88', '7.12', '41.00', '41.pdf', ?)",
        (acme_eid,),
    )
    matching_db.commit()

    candidates, _, _, _ = find_match_candidates(matching_db)
    complement = [
        c for c in candidates if c.bank_tx_id == acme_tx["id"] and c.match_type == "complement"
    ]
    assert len(complement) == 1
    assert complement[0].document_id == "doc_41"
    assert complement[0].amount == Decimal("41.00")
    assert complement[0].strategy == "entity_amount"


def test_capacity_filter_drops_when_both_sides_consumed(matching_db):
    """When both bank TX and doc are partially consumed, no match is proposed."""
    from komptine.matching import _create_allocation, find_match_candidates

    acme_eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]
    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    acme_tx = txns[0]  # -121.00 EUR

    # Allocate 118 of 121 bank TX — only 3.00 remaining
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('doc_118', 'h118', 'purchase_invoice', 'Acme SPRL', 'INV-118', "
        "'2025-01-12', '97.52', '20.48', '118.00', '118.pdf', ?)",
        (acme_eid,),
    )
    matching_db.commit()
    _create_allocation(matching_db, acme_tx["id"], "doc_118", Decimal("118.00"))

    # Also partially allocate doc_acme_001 (121.00) — only 3.00 remaining on doc too
    # Create another TX to consume most of doc_acme_001
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', 'EUR', '2025-01-15', '2025-01-15', '-118.00', 'ACME', "
        "'REF-EXTRA', 'batch1', '550', ?)",
        (acme_eid,),
    )
    extra_tx = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.commit()
    _create_allocation(matching_db, extra_tx, "doc_acme_001", Decimal("118.00"))
    matching_db.commit()

    # Now: bank TX has 3.00 remaining, doc has 3.00 remaining.
    # Full amount match (121) can't be a replacement because doc only has 3.00 left.
    candidates, _, _, _ = find_match_candidates(matching_db)
    acme_candidates = [
        c for c in candidates if c.bank_tx_id == acme_tx["id"] and c.document_id == "doc_acme_001"
    ]
    assert len(acme_candidates) == 0


# ── unmatched_by_entity closed/filed-year exclusion ──────────────────────


def _unmatched_ids(groups):
    """Flatten unmatched_by_entity output into (doc_ids, tx_ids) sets."""
    doc_ids = {d["id"] for g in groups for d in g["documents"]}
    tx_ids = {t["id"] for g in groups for t in g["bank_transactions"]}
    return doc_ids, tx_ids


def test_unmatched_by_entity_lists_open_year_items(matching_db):
    """Baseline: with no closed/filed years, 2025 items are surfaced."""
    from komptine.matching import unmatched_by_entity

    doc_ids, tx_ids = _unmatched_ids(unmatched_by_entity(matching_db))
    # The fixture's Acme invoice + Acme/Telenet undocumented txs are unmatched.
    assert "doc_acme_001" in doc_ids
    assert len(tx_ids) > 0


def test_unmatched_by_entity_excludes_closed_year(matching_db):
    """Documents/txs dated in a closed year (current snapshot) are hidden."""
    from komptine.matching import unmatched_by_entity

    matching_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, balance_sheet_json, pnl_json, trial_balance_json, "
        "vat_snapshots_json) "
        "VALUES (2025, '2026-01-01', '{}', '{}', '{}', '{}')"
    )
    matching_db.commit()

    doc_ids, tx_ids = _unmatched_ids(unmatched_by_entity(matching_db))
    assert doc_ids == set()
    assert tx_ids == set()


def test_unmatched_by_entity_excludes_bnb_filed_year(matching_db):
    """Documents/txs dated in a BNB-filed year are hidden."""
    from komptine.matching import unmatched_by_entity

    matching_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-06-01', 'tester')"
    )
    matching_db.commit()

    doc_ids, tx_ids = _unmatched_ids(unmatched_by_entity(matching_db))
    assert doc_ids == set()
    assert tx_ids == set()


def test_unmatched_by_entity_superseded_snapshot_does_not_exclude(matching_db):
    """A reopened year (snapshot superseded) is open again — items reappear."""
    from komptine.matching import unmatched_by_entity

    matching_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, balance_sheet_json, pnl_json, trial_balance_json, "
        "vat_snapshots_json, superseded_at) "
        "VALUES (2025, '2026-01-01', '{}', '{}', '{}', '{}', '2026-02-01')"
    )
    matching_db.commit()

    doc_ids, _ = _unmatched_ids(unmatched_by_entity(matching_db))
    assert "doc_acme_001" in doc_ids


def test_matchable_entities_excludes_closed_year(matching_db):
    """matchable_entities drops entities whose only items sit in a closed year."""
    from komptine.matching import matchable_entities

    # Baseline: Acme has an unmatched 2025 tx (-121) and doc (121).
    names = {e["name"] for e in matchable_entities(matching_db)}
    assert "Acme SPRL" in names

    # Close 2025 → Acme's only unmatched items are now in a blocked year.
    matching_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, balance_sheet_json, pnl_json, trial_balance_json, "
        "vat_snapshots_json) "
        "VALUES (2025, '2026-01-01', '{}', '{}', '{}', '{}')"
    )
    matching_db.commit()
    assert matchable_entities(matching_db) == []


def test_matchable_entities_excludes_bnb_filed_year(matching_db):
    """matchable_entities drops entities whose only items sit in a BNB-filed year."""
    from komptine.matching import matchable_entities

    matching_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-06-01', 'tester')"
    )
    matching_db.commit()
    assert matchable_entities(matching_db) == []


def test_progressive_excludes_ambiguous_in_closed_year(matching_db):
    """Ambiguous matches (not just candidates) in a closed year are pruned.

    One bank tx matching two same-amount docs yields an AmbiguousMatch. It
    surfaces while the year is open, then disappears once the year is closed —
    the "Match all years" run must never offer a blocked-year item.
    """
    from komptine.matching import find_match_candidates_progressive

    eid = matching_db.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('AmbigCo', 'supplier') RETURNING id"
    ).fetchone()["id"]
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', 'EUR', '2025-03-10', '2025-03-10', '-200.00', 'AmbigCo', "
        "'REF-AMB', 'batch1', '550', ?)",
        (eid,),
    )
    for n in (1, 2):
        matching_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, document_number, "
            "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
            f"VALUES ('doc_amb_{n}', 'hamb{n}', 'purchase_invoice', 'AmbigCo', 'AMB-{n}', "
            "'2025-03-08', '165.29', '34.71', '200.00', 'amb.pdf', ?)",
            (eid,),
        )
    matching_db.commit()

    def _ambig_count():
        results = list(find_match_candidates_progressive(matching_db))
        results[3] = results.pop()
        return sum(
            1
            for sr in results
            for a in sr.ambiguous
            if a.bank_tx_id
            in {
                r["id"]
                for r in matching_db.execute(
                    "SELECT id FROM bank_transactions WHERE entity_id = ?", (eid,)
                ).fetchall()
            }
        )

    # Open year: the tx matching two docs is ambiguous.
    assert _ambig_count() == 1

    # Close 2025 → the ambiguous entry must be pruned.
    matching_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, balance_sheet_json, pnl_json, trial_balance_json, "
        "vat_snapshots_json) "
        "VALUES (2025, '2026-01-01', '{}', '{}', '{}', '{}')"
    )
    matching_db.commit()
    assert _ambig_count() == 0


def test_filter_blocked_year_results_prunes_stream_style_result(matching_db):
    """The shared filter (applied by the progressive engine) drops
    closed-year candidates and ambiguous entries from a hand-built result."""
    from komptine.matching import (
        AmbiguousMatch,
        MatchCandidate,
        StrategyResult,
        _build_match_context,
        filter_blocked_year_results,
    )

    eid = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()["id"]
    tx = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchone()["id"]
    matching_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, balance_sheet_json, pnl_json, trial_balance_json, "
        "vat_snapshots_json) "
        "VALUES (2025, '2026-01-01', '{}', '{}', '{}', '{}')"
    )
    matching_db.commit()
    _ = eid

    ctx = _build_match_context(matching_db)
    sr = StrategyResult(
        strategy="entity_amount",
        candidates=[
            MatchCandidate(
                bank_tx_id=tx,
                document_id="doc_acme_001",
                amount=Decimal("121"),
                strategy="entity_amount",
            )
        ],
        ambiguous=[
            AmbiguousMatch(bank_tx_id=tx, document_ids=["doc_acme_001"], amount=Decimal("121"))
        ],
        ambiguous_reverse=[],
        warnings=[],
    )
    filter_blocked_year_results(ctx, [sr])
    # tx is 2025 (closed) → candidate and ambiguous both pruned, warning emitted.
    assert sr.candidates == []
    assert sr.ambiguous == []
    assert any("closed fiscal year" in w["text"] for w in sr.warnings)


def test_match_run_reads_year_locks_and_vat_periods_once(matching_db):
    """One run reads closed years, filed years and filed VAT periods once, not per strategy."""
    statements: list[str] = []
    matching_db.set_trace_callback(statements.append)
    find_match_candidates(matching_db)
    matching_db.set_trace_callback(None)
    for table in ("year_snapshots", "annual_filings", "vat_submissions"):
        assert sum(f"FROM {table}" in s for s in statements) == 1, table


def test_check_unmapped_documents_excludes_closed_year(matching_db):
    """_check_unmapped_documents (feeds the stream's doc_warnings) skips
    closed/filed-year documents."""
    from komptine.matching import _check_unmapped_documents

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('doc_unmapped', 'hunm', 'purchase_invoice', 'NoEntity Co', 'U-1', "
        "'2025-06-01', '82.64', '17.36', '100.00', 'u.pdf')"
    )
    matching_db.commit()
    assert any(w["document_id"] == "doc_unmapped" for w in _check_unmapped_documents(matching_db))

    matching_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2026-06-01', 'tester')"
    )
    matching_db.commit()
    assert _check_unmapped_documents(matching_db) == []


# ── Cross-currency matching ──────────────────────────────────────────────


@pytest.fixture
def fx_db(db_conn):
    """DB with EUR bank account, USD exchange rate, and an entity for cross-currency tests."""
    from komptine.accounts import add_account

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('SaaSCo', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    # USD→EUR year-end rate for 2025: 1 USD = 0.85 EUR (approx)
    db_conn.execute(
        "INSERT INTO exchange_rates "
        "(from_currency, to_currency, rate_date, rate) "
        "VALUES ('USD', 'EUR', '2025-12-31', '0.85')"
    )
    db_conn.commit()
    return db_conn, entity_id


def test_cross_currency_amount_ok_same_currency(db_conn):
    """Same currency uses 0.01 tolerance, no FX lookup needed."""
    from komptine.matching import _build_match_context

    ctx = _build_match_context(db_conn)
    assert ctx.cross_currency_amount_ok(Decimal("100.00"), "EUR", Decimal("100.00"), "EUR", 2025)
    assert ctx.cross_currency_amount_ok(Decimal("100.00"), "EUR", Decimal("100.009"), "EUR", 2025)
    assert not ctx.cross_currency_amount_ok(
        Decimal("100.00"), "EUR", Decimal("100.02"), "EUR", 2025
    )


def test_cross_currency_amount_ok_within_range(fx_db):
    """EUR bank TX vs USD doc within ratio tolerance matches."""
    from komptine.matching import _build_match_context

    conn, _ = fx_db
    ctx = _build_match_context(conn)
    # Bank: 85 EUR, Doc: 100 USD → 100*0.85 = 85 EUR → ratio=1.0 ✓
    assert ctx.cross_currency_amount_ok(Decimal("85.00"), "EUR", Decimal("100.00"), "USD", 2025)
    # Bank: 75 EUR, Doc: 100 USD → 100*0.85 = 85 EUR → ratio=75/85≈0.88 ✓
    assert ctx.cross_currency_amount_ok(Decimal("75.00"), "EUR", Decimal("100.00"), "USD", 2025)


def test_cross_currency_amount_ok_outside_range(fx_db):
    """EUR bank TX vs USD doc outside ratio tolerance rejected."""
    from komptine.matching import _build_match_context

    conn, _ = fx_db
    ctx = _build_match_context(conn)
    # Bank: 20 EUR, Doc: 100 USD → 100*0.85 = 85 EUR → ratio=20/85≈0.24 ✗
    assert not ctx.cross_currency_amount_ok(Decimal("20.00"), "EUR", Decimal("100.00"), "USD", 2025)
    # Bank: 200 EUR, Doc: 100 USD → 100*0.85 = 85 EUR → ratio=200/85≈2.35 ✗
    assert not ctx.cross_currency_amount_ok(
        Decimal("200.00"), "EUR", Decimal("100.00"), "USD", 2025
    )
    # Bank: 50 EUR, Doc: 100 USD → 100*0.85 = 85 EUR → ratio=50/85≈0.59 ✗
    assert not ctx.cross_currency_amount_ok(Decimal("50.00"), "EUR", Decimal("100.00"), "USD", 2025)


def test_cross_currency_amount_ok_no_rate(db_conn):
    """Missing exchange rate → no match (graceful)."""
    from komptine.matching import _build_match_context

    ctx = _build_match_context(db_conn)
    assert not ctx.cross_currency_amount_ok(Decimal("85.00"), "EUR", Decimal("100.00"), "GBP", 2025)


def test_cross_currency_amount_ok_both_foreign(fx_db):
    """Two non-EUR currencies → no match (only EUR↔foreign supported)."""
    from komptine.matching import _build_match_context

    conn, _ = fx_db
    ctx = _build_match_context(conn)
    assert not ctx.cross_currency_amount_ok(
        Decimal("100.00"), "USD", Decimal("100.00"), "GBP", 2025
    )


def test_entity_amount_cross_currency_match(fx_db):
    """Strategy 4 matches EUR bank TX to USD document via cross-currency rule."""
    from komptine.matching import _build_match_context, _match_by_entity_amount

    conn, eid = fx_db
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-15",
            "2025-03-15",
            "-85.00",
            "EUR",
            "SaaSCo",
            "REF-FX1",
            "batch1",
            "550",
            eid,
        ),
    )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_usd_001",
            "hash_usd1",
            "purchase_invoice",
            "SaaSCo",
            "INV-USD-001",
            "2025-03-10",
            "82.64",
            "17.36",
            "100.00",
            "USD",
            "inv_usd.pdf",
            eid,
        ),
    )
    conn.commit()

    ctx = _build_match_context(conn)
    matches, amb, _ = _match_by_entity_amount(ctx)
    assert len(matches) == 1
    assert matches[0].document_id == "doc_usd_001"
    assert matches[0].amount == Decimal("85.00")
    assert len(amb) == 0


def test_entity_amount_cross_currency_no_match_ratio_too_high(fx_db):
    """Strategy 4 rejects cross-currency when ratio exceeds 2x."""
    from komptine.matching import _build_match_context, _match_by_entity_amount

    conn, eid = fx_db
    # Bank: 200 EUR, Doc: 100 USD → ratio ≈ 2.35 → outside range
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-15",
            "2025-03-15",
            "-200.00",
            "EUR",
            "SaaSCo",
            "REF-FX2",
            "batch1",
            "550",
            eid,
        ),
    )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_usd_002",
            "hash_usd2",
            "purchase_invoice",
            "SaaSCo",
            "INV-USD-002",
            "2025-03-10",
            "82.64",
            "17.36",
            "100.00",
            "USD",
            "inv_usd2.pdf",
            eid,
        ),
    )
    conn.commit()

    ctx = _build_match_context(conn)
    matches, _, _ = _match_by_entity_amount(ctx)
    assert len(matches) == 0


def test_amount_date_rejects_cross_currency(fx_db):
    """Strategy 5 is same-currency only; cross-currency requires strategy 4."""
    from komptine.matching import _build_match_context, _match_by_amount_date

    conn, eid = fx_db
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-06-01",
            "2025-06-01",
            "-85.00",
            "EUR",
            "SaaSCo",
            "REF-FX3",
            "batch1",
            "550",
            eid,
        ),
    )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_usd_003",
            "hash_usd3",
            "purchase_invoice",
            "SaaSCo",
            "INV-USD-003",
            "2025-05-20",
            "82.64",
            "17.36",
            "100.00",
            "USD",
            "inv_usd3.pdf",
            eid,
        ),
    )
    conn.commit()

    ctx = _build_match_context(conn)
    matches, _, _, _ = _match_by_amount_date(ctx)
    assert len(matches) == 0


def test_document_number_cross_currency_match(fx_db):
    """Strategy 3 matches EUR bank TX to USD document by doc number cross-currency."""
    from komptine.matching import _build_match_context, _match_by_document_number

    conn, eid = fx_db
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, free_comm, bank_ref, import_batch, "
        "account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-10",
            "2025-04-10",
            "-85.00",
            "EUR",
            "SaaSCo",
            "Payment for INV-USD-004",
            "REF-FX4",
            "batch1",
            "550",
            eid,
        ),
    )
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_usd_004",
            "hash_usd4",
            "purchase_invoice",
            "SaaSCo",
            "INV-USD-004",
            "2025-04-05",
            "82.64",
            "17.36",
            "100.00",
            "USD",
            "inv_usd4.pdf",
            eid,
        ),
    )
    conn.commit()

    ctx = _build_match_context(conn)
    matches = _match_by_document_number(ctx)
    assert len(matches) == 1
    assert matches[0].document_id == "doc_usd_004"
    assert matches[0].amount == Decimal("85.00")


# ── Matchable entities & entity-filtered matching ────────────────────


def test_matchable_entities(matching_db):
    """matchable_entities returns only entities with both unmatched TXs and docs."""
    from komptine.matching import matchable_entities

    entities = matchable_entities(matching_db)
    names = {e["name"] for e in entities}
    assert "Acme SPRL" in names
    assert "Client ABC" in names


def test_matchable_entities_excludes_fully_allocated(matching_db):
    """Entity disappears from matchable list once all its items are allocated."""
    from komptine.matching import _create_allocation, matchable_entities

    tx_row = matching_db.execute(
        "SELECT bt.id, bt.amount FROM bank_transactions bt "
        "JOIN entities e ON e.id = bt.entity_id "
        "WHERE e.name = 'Telenet'"
    ).fetchone()
    doc_row = matching_db.execute(
        "SELECT d.id FROM documents d "
        "JOIN entities e ON e.id = d.entity_id "
        "WHERE e.name = 'Telenet'"
    ).fetchone()
    if tx_row and doc_row:
        _create_allocation(
            matching_db,
            tx_row["id"],
            doc_row["id"],
            abs(Decimal(tx_row["amount"])),
        )
        matching_db.commit()

    entities = matchable_entities(matching_db)
    names = {e["name"] for e in entities}
    assert "Telenet" not in names


def test_auto_match_entity_filter(matching_db):
    """auto_match with entity_id only returns matches for that entity."""
    acme_id = matching_db.execute("SELECT id FROM entities WHERE name = 'Acme SPRL'").fetchone()[
        "id"
    ]

    result = _run_production_match(
        matching_db,
        dry_run=True,
        entity_id=acme_id,
    )
    for m in result.matches:
        tx_entity = matching_db.execute(
            "SELECT entity_id FROM bank_transactions WHERE id = ?",
            (m.bank_tx_id,),
        ).fetchone()["entity_id"]
        doc_entity = matching_db.execute(
            "SELECT entity_id FROM documents WHERE id = ?",
            (m.document_id,),
        ).fetchone()["entity_id"]
        assert tx_entity == acme_id or doc_entity == acme_id


# ---------------------------------------------------------------------------
# Allocation clears implied VAT
# ---------------------------------------------------------------------------


def test_allocation_clears_implied_vat(matching_db):
    """Creating an allocation on a TX with an implied VAT link clears the link."""
    from komptine.implied_vat import get_implied_vat, set_implied_vat

    matching_db.execute("INSERT INTO entities (name) VALUES ('RecurCo')")
    eid = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Source TX (documented)
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-01-10", "2025-01-10", "-50.00", "RecurCo", "SRC01", "batch_iv", "550", eid),
    )
    source_tx_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    # Source document
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_src_iv",
            "hash_src_iv",
            "purchase_invoice",
            "RecurCo",
            "SRC-001",
            "2025-01-08",
            "41.32",
            "8.68",
            "50.00",
            "src.pdf",
            eid,
        ),
    )
    matching_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (source_tx_id, "doc_src_iv", "50.00"),
    )

    # Target TX (undocumented, same entity + amount)
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-02-10", "2025-02-10", "-50.00", "RecurCo", "TGT01", "batch_iv", "550", eid),
    )
    target_tx_id = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]
    matching_db.commit()

    # Set implied VAT link
    set_implied_vat(matching_db, target_tx_id, source_tx_id)
    matching_db.commit()
    assert get_implied_vat(matching_db, target_tx_id) == source_tx_id

    # Now create a real document and match it to the target TX
    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_tgt_iv",
            "hash_tgt_iv",
            "purchase_invoice",
            "RecurCo",
            "TGT-001",
            "2025-02-08",
            "41.32",
            "8.68",
            "50.00",
            "tgt.pdf",
            eid,
        ),
    )
    matching_db.commit()

    manual_match(matching_db, target_tx_id, "doc_tgt_iv")

    # Implied VAT link should be cleared
    assert get_implied_vat(matching_db, target_tx_id) is None


# ---------------------------------------------------------------------------
# Case-insensitive matching on payment_reference and document_number
# ---------------------------------------------------------------------------


def test_payment_reference_case_insensitive(matching_db):
    """Strategy 2: payment reference match should be case-insensitive."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('CaseCo')")
    eid = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, payment_reference) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_case_pr",
            "hash_case_pr",
            "purchase_invoice",
            "CaseCo",
            "CC-001",
            "2025-03-01",
            "82.64",
            "17.36",
            "100.00",
            "cc.pdf",
            eid,
            "INV-2025-ABC",
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-03-05",
            "2025-03-05",
            "-100.00",
            "CaseCo",
            "paiement inv-2025-abc",
            "REF_CI1",
            "batch_ci",
            "550",
            eid,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    pr_matches = [m for m in result.matches if m.strategy == "payment_reference"]
    assert len(pr_matches) == 1
    assert pr_matches[0].document_id == "doc_case_pr"


def test_document_number_case_insensitive(matching_db):
    """Strategy 3: document number match should be case-insensitive."""
    matching_db.execute("INSERT INTO entities (name) VALUES ('CaseDoc')")
    eid = matching_db.execute("SELECT last_insert_rowid()").fetchone()[0]

    matching_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_case_dn",
            "hash_case_dn",
            "purchase_invoice",
            "CaseDoc",
            "FACTURE-2025-XYZ",
            "2025-04-01",
            "165.29",
            "34.71",
            "200.00",
            "cd.pdf",
            eid,
        ),
    )
    matching_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "free_comm, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2025-04-05",
            "2025-04-05",
            "-200.00",
            "CaseDoc",
            "virement facture-2025-xyz ref client",
            "REF_CI2",
            "batch_ci",
            "550",
            eid,
        ),
    )
    matching_db.commit()

    result = _run_production_match(matching_db)
    dn_matches = [m for m in result.matches if m.strategy == "document_number"]
    assert len(dn_matches) == 1
    assert dn_matches[0].document_id == "doc_case_dn"


def test_create_allocation_blocked_in_closed_year(matching_db):
    """Allocations cannot be created for bank transactions in a closed fiscal year."""
    from komptine.exceptions import YearClosedError
    from komptine.matching import _create_allocation

    matching_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2025, '2026-01-01T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    with pytest.raises(YearClosedError):
        _create_allocation(matching_db, txns[0]["id"], "doc_acme_001", Decimal("121.00"))


def test_manual_match_blocked_in_closed_year(matching_db):
    """Manual matching is blocked for bank transactions in a closed fiscal year."""
    from komptine.exceptions import YearClosedError

    matching_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2025, '2026-01-01T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    matching_db.commit()

    txns = matching_db.execute("SELECT id FROM bank_transactions ORDER BY id").fetchall()
    with pytest.raises(YearClosedError):
        manual_match(matching_db, txns[0]["id"], "doc_acme_001")


def test_auto_match_skips_closed_year_candidates(matching_db):
    """Auto-match never proposes a candidate whose bank TX is in a closed
    fiscal year, and reports each skip as a warning instead of erroring at
    apply time."""
    matching_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2025, '2026-01-01T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    matching_db.commit()

    # Dry-run: no closed-year candidates surface, and warnings explain why.
    candidates, _amb, _amb_rev, warnings = find_match_candidates(matching_db, year=2025)
    assert candidates == []
    closed_warnings = [
        w
        for w in warnings
        if isinstance(w, dict) and "closed fiscal year 2025" in w.get("text", "")
    ]
    assert closed_warnings

    # Applying allocates nothing, and the writer has nothing to refuse.
    result = _run_production_match(matching_db, dry_run=False, year=2025)
    assert result.matches == []
    assert result.skipped == []
    alloc = matching_db.execute("SELECT COUNT(*) AS n FROM allocations").fetchone()
    assert alloc["n"] == 0


# ---------------------------------------------------------------------------
# BNB-filed-year guard (cross-year allocations into a filed year)
# ---------------------------------------------------------------------------


def _mark_bnb_filed(conn, year):
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (?, '2025-07-31T00:00:00', 'test')",
        (year,),
    )
    conn.commit()


def _insert_filed_year_pair(conn, doc_date="2024-11-15"):
    """A 2026 payment TX + a document dated in 2024, same entity.

    The shape guarded: an invoice dated in a (potentially BNB-filed) prior
    year, paid by a bank transaction in an open year.
    """
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Iota Consulting', 'supplier')")
    eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "BE123",
            "2026-01-12",
            "2026-01-12",
            "-363.00",
            "Iota Consulting",
            "REF_IOTA",
            "batch_iota",
            "550",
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
            "doc_iota_2024",
            "hash_iota",
            "purchase_invoice",
            "Iota Consulting",
            "F2024-101",
            doc_date,
            "300.00",
            "63.00",
            "363.00",
            "iota.pdf",
            eid,
        ),
    )
    conn.commit()
    return tx_id


def test_manual_match_blocked_when_doc_year_bnb_filed(matching_db):
    """A document dated in a BNB-filed year cannot be allocated to a TX in another year."""
    tx_id = _insert_filed_year_pair(matching_db)
    _mark_bnb_filed(matching_db, 2024)

    with pytest.raises(ValidationError) as exc_info:
        manual_match(matching_db, tx_id, "doc_iota_2024")
    msg = str(exc_info.value)
    assert "2024-11-15" in msg
    assert "BNB-filed year 2024" in msg

    alloc = matching_db.execute(
        "SELECT COUNT(*) AS n FROM allocations WHERE document_id = 'doc_iota_2024'"
    ).fetchone()
    assert alloc["n"] == 0


def test_manual_match_filed_year_override(matching_db):
    """allow_filed_year=True permits a deliberate correction into a filed year, audited."""
    import json

    tx_id = _insert_filed_year_pair(matching_db)
    _mark_bnb_filed(matching_db, 2024)

    allocated, _ = manual_match(
        matching_db,
        tx_id,
        "doc_iota_2024",
        allow_filed_year=True,
        username="marie",
        reason="Facture 2024 payée en 2026, correction voulue",
    )
    assert allocated == Decimal("363.00")
    rows = matching_db.execute(
        "SELECT username, entity_id, changes FROM audit_log "
        "WHERE action = 'filed_year_override' AND entity_type = 'bank_transaction'"
    ).fetchall()
    assert [(r["username"], r["entity_id"]) for r in rows] == [("marie", str(tx_id))]
    changes = json.loads(rows[0]["changes"])
    assert changes["document_id"] == {"old": None, "new": "doc_iota_2024"}
    assert changes["reason"] == "Facture 2024 payée en 2026, correction voulue"


@pytest.mark.parametrize(
    "who, why", [(None, "Correction"), ("marie", None), ("  ", "Correction"), ("marie", "  ")]
)
def test_manual_match_filed_year_override_needs_who_and_why(matching_db, who, why):
    """The override changes a filed year's published figures: it is a decision."""
    tx_id = _insert_filed_year_pair(matching_db)
    _mark_bnb_filed(matching_db, 2024)

    with pytest.raises(ValidationError):
        manual_match(
            matching_db,
            tx_id,
            "doc_iota_2024",
            allow_filed_year=True,
            username=who,
            reason=why,
        )
    assert matching_db.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 0


def test_cli_manual_match_filed_year_override_needs_who_and_why(tmp_path, monkeypatch):
    import sqlite3

    from click.testing import CliRunner

    from komptine.cli import main
    from komptine.db import init_db

    db_file = tmp_path / "cli.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = connect()
    init_db(seed)
    add_account(seed, "550", "Banque", "asset")
    seed.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    tx_id = _insert_filed_year_pair(seed)
    _mark_bnb_filed(seed, 2024)
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", connect)

    base = ["match", "manual", str(tx_id), "doc_iota_2024", "--allow-filed-year"]
    for extra, missing in (([], "username"), (["--username", "marie"], "reason")):
        refused = CliRunner().invoke(main, [*base, *extra])
        assert refused.exit_code != 0
        assert missing in refused.output
    done = CliRunner().invoke(main, [*base, "--username", "marie", "--reason", "Correction"])
    assert done.exit_code == 0, done.output
    check = connect()
    assert check.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1
    assert [
        r["username"]
        for r in check.execute(
            "SELECT username FROM audit_log WHERE action = 'filed_year_override'"
        )
    ] == ["marie"]
    check.close()


def test_cli_manual_match_reopens_a_closed_year(tmp_path, monkeypatch):
    import sqlite3

    from click.testing import CliRunner

    from komptine.cli import main
    from komptine.db import init_db

    db_file = tmp_path / "cli.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = connect()
    init_db(seed)
    add_account(seed, "550", "Banque", "asset")
    seed.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )
    tx_id = _insert_filed_year_pair(seed)
    seed.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2024, '2026-01-31T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    seed.commit()
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", connect)

    base = ["match", "manual", str(tx_id), "doc_iota_2024"]
    refused = CliRunner().invoke(main, base)
    assert refused.exit_code != 0
    assert "closed year 2024" in refused.output
    done = CliRunner().invoke(
        main, [*base, "--reopen-closed-year", "--username", "marie", "--reason", "Retard"]
    )
    assert done.exit_code == 0, done.output
    check = connect()
    assert check.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1
    assert (
        check.execute("SELECT COUNT(*) FROM year_snapshots WHERE superseded_at IS NULL").fetchone()[
            0
        ]
        == 0
    )
    check.close()


def test_manual_match_cross_year_not_filed_allowed(matching_db):
    """Cross-year matches into a non-filed year remain allowed."""
    tx_id = _insert_filed_year_pair(matching_db)
    # 2024 is NOT marked BNB-filed

    allocated, _ = manual_match(matching_db, tx_id, "doc_iota_2024")
    assert allocated == Decimal("363.00")


def test_filed_year_check_tolerates_missing_or_garbage_doc_date(matching_db):
    """No document date (or an unparseable one) means nothing to recognise
    retroactively — the check passes instead of raising."""
    from komptine.matching import check_document_year_not_filed

    _mark_bnb_filed(matching_db, 2024)
    for doc_date in (None, "", "n/a"):
        check_document_year_not_filed(matching_db, 1, "doc_x", doc_date, "2026-01-12")


def test_manual_match_same_filed_year_blocked_as_closed(matching_db):
    """Doc and TX both in the filed year: the closed-year check fires (filed implies closed)."""
    from komptine.exceptions import YearClosedError

    matching_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2024, '2025-06-30T00:00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    _mark_bnb_filed(matching_db, 2024)
    tx_id = _insert_filed_year_pair(matching_db)
    matching_db.execute(
        "UPDATE bank_transactions SET tx_date = '2024-12-05', booking_date = '2024-12-05' "
        "WHERE id = ?",
        (tx_id,),
    )
    matching_db.commit()

    with pytest.raises(YearClosedError):
        manual_match(matching_db, tx_id, "doc_iota_2024")


def test_auto_match_skips_filed_year_candidate(matching_db):
    """Auto-match never proposes a cross-year candidate into a BNB-filed year
    and reports the skipped pair as a warning.

    Doc date 2025-11-15 keeps the pair inside strategy 4's ±365-day window
    (the default 2024-11-15 date is excluded by the window
    before the filed-year guard is even consulted — see the window tests).
    """
    tx_id = _insert_filed_year_pair(matching_db, doc_date="2025-11-15")
    _mark_bnb_filed(matching_db, 2025)

    candidates, _amb, _amb_rev, warnings = find_match_candidates(matching_db)
    assert not any(c.document_id == "doc_iota_2024" for c in candidates)
    filed_warnings = [
        w for w in warnings if isinstance(w, dict) and w.get("document_id") == "doc_iota_2024"
    ]
    assert len(filed_warnings) == 1
    assert "BNB-filed year 2025" in filed_warnings[0]["text"]
    assert filed_warnings[0]["bank_tx_id"] == tx_id

    # Applying never allocates the pair, and the writer never has to refuse it.
    result = _run_production_match(matching_db, dry_run=False)
    assert not any(m.document_id == "doc_iota_2024" for m in result.matches)
    assert not any(c.document_id == "doc_iota_2024" for c, _reason in result.skipped)
    alloc = matching_db.execute(
        "SELECT COUNT(*) AS n FROM allocations WHERE document_id = 'doc_iota_2024'"
    ).fetchone()
    assert alloc["n"] == 0


def test_a_deposited_long_exercise_s_first_year_is_filed_for_the_candidates(matching_db):
    """The deposit is recorded under 2025 and holds 2024: neither is proposed across years."""
    from komptine.matching import _build_match_context

    matching_db.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
    )
    _mark_bnb_filed(matching_db, 2025)

    assert {2024, 2025} <= _build_match_context(matching_db).filed_years


def test_a_payment_in_a_deposited_long_exercise_s_first_year_is_not_proposed(matching_db):
    """2024 has no snapshot of its own, but it was deposited with 2025: nothing is proposed."""
    tx_id = _insert_filed_year_pair(matching_db, doc_date="2024-11-15")
    matching_db.execute(
        "UPDATE bank_transactions SET tx_date = '2024-12-05', booking_date = '2024-12-05' "
        "WHERE id = ?",
        (tx_id,),
    )
    matching_db.commit()
    candidates, *_ = find_match_candidates(matching_db)
    assert any(c.document_id == "doc_iota_2024" for c in candidates)  # before the deposit

    matching_db.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
    )
    _mark_bnb_filed(matching_db, 2025)

    candidates, *_ = find_match_candidates(matching_db)
    assert not any(c.document_id == "doc_iota_2024" for c in candidates)


def test_an_entity_in_a_deposited_long_exercise_s_first_year_is_not_matchable(matching_db):
    """Its only open payment and document are in 2024, deposited with 2025."""
    tx_id = _insert_filed_year_pair(matching_db, doc_date="2024-11-15")
    matching_db.execute(
        "UPDATE bank_transactions SET tx_date = '2024-12-05', booking_date = '2024-12-05' "
        "WHERE id = ?",
        (tx_id,),
    )
    matching_db.commit()
    assert any(e["name"] == "Iota Consulting" for e in matchable_entities(matching_db))

    matching_db.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
    )
    _mark_bnb_filed(matching_db, 2025)

    assert not any(e["name"] == "Iota Consulting" for e in matchable_entities(matching_db))


def test_auto_match_proposes_cross_year_when_not_filed(matching_db):
    """Sanity: without the BNB filing the same in-window cross-year pair IS proposed."""
    _insert_filed_year_pair(matching_db, doc_date="2025-11-15")

    candidates, _amb, _amb_rev, _warnings = find_match_candidates(matching_db)
    assert any(c.document_id == "doc_iota_2024" for c in candidates)


def test_apply_match_candidate_filed_year_backstop(matching_db):
    """The choke-point guard also stops hand-built candidates (apply-selected path)."""
    from komptine.matching import MatchCandidate, apply_match_candidate

    tx_id = _insert_filed_year_pair(matching_db)
    _mark_bnb_filed(matching_db, 2024)

    candidate = MatchCandidate(
        bank_tx_id=tx_id,
        document_id="doc_iota_2024",
        amount=Decimal("363.00"),
        strategy="entity_amount",
    )
    with pytest.raises(ValidationError, match="BNB-filed year 2024"):
        apply_match_candidate(matching_db, candidate)


def _book_a_receipt_whose_entry_closes_a_position(conn) -> tuple[int, int]:
    """The 5,000.00 receipt (REF002), booked; a position closure points to its entry."""
    from komptine.matching import book_bank_transaction
    from komptine.positions import create_closure, create_position

    tx_id = conn.execute("SELECT id FROM bank_transactions WHERE bank_ref = 'REF002'").fetchone()[0]
    entry_id = book_bank_transaction(conn, tx_id, "700")
    add_account(conn, "5101", "Placements", "asset")
    pid = create_position(
        conn, "5101", "BTC", "2025-01-02", Decimal("1"), Decimal("5000"), "impairment_only"
    )
    create_closure(conn, pid, "2025-01-20", Decimal("1"), journal_entry_id=entry_id)
    conn.commit()
    return tx_id, entry_id


def test_apply_match_candidate_refuses_a_protected_entry_before_writing(matching_db):
    """Matching rebooks a booked transaction: an entry a closure points to is refused.

    The allocation is not committed first and left in place by a foreign-key failure
    when deleting the entry.
    """
    from komptine.matching import apply_match_candidate, find_match_candidates

    tx_id, entry_id = _book_a_receipt_whose_entry_closes_a_position(matching_db)
    candidates, *_ = find_match_candidates(matching_db)
    candidate = next(c for c in candidates if c.bank_tx_id == tx_id)

    with pytest.raises(ValidationError, match="referenced by a position closure"):
        apply_match_candidate(matching_db, candidate)
    allocated = matching_db.execute(
        "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id = ?", (tx_id,)
    ).fetchone()[0]
    assert allocated == 0
    entry = matching_db.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (tx_id,)
    ).fetchone()[0]
    assert entry == entry_id


class _KeepOpen:
    """The test's connection, handed to the CLI: its closing is left to the fixture."""

    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_match_auto_skips_a_protected_entry_and_goes_on(matching_db, monkeypatch):
    """komptine match auto skips such a candidate with its reason and applies the others."""
    from click.testing import CliRunner

    from komptine.cli import main

    tx_id, _ = _book_a_receipt_whose_entry_closes_a_position(matching_db)
    monkeypatch.setattr("komptine.cli.get_connection", lambda *a, **k: _KeepOpen(matching_db))

    result = CliRunner().invoke(main, ["match", "auto", "--yes"])

    assert result.exit_code == 0, result.output
    assert f"Skipped: Bank TX {tx_id}'s journal entry is referenced by a position closure" in (
        result.output
    )
    assert "1 skipped" in result.output
    others = matching_db.execute(
        "SELECT COUNT(*) FROM allocations WHERE bank_transaction_id != ?", (tx_id,)
    ).fetchone()[0]
    assert others >= 1


# ---------------------------------------------------------------------------
# A document in a CLOSED year: the year is reopened first (a superuser, with a
# reason), never through a BNB-filed year — a closed year never moves silently.
# ---------------------------------------------------------------------------


def _close_year(conn, year):
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2026-01-31T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )
    conn.commit()


def _closed_years(conn):
    return [
        r[0]
        for r in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL ORDER BY year"
        )
    ]


def _allocations_of(conn, document_id="doc_iota_2024"):
    return conn.execute(
        "SELECT COUNT(*) FROM allocations WHERE document_id = ?", (document_id,)
    ).fetchone()[0]


def test_manual_match_into_a_closed_year_is_refused(matching_db):
    tx_id = _insert_filed_year_pair(matching_db)  # document 2024, payment 2026
    _close_year(matching_db, 2024)

    with pytest.raises(ValidationError, match="closed year 2024"):
        manual_match(matching_db, tx_id, "doc_iota_2024")

    assert _allocations_of(matching_db) == 0
    assert _closed_years(matching_db) == [2024]


def test_manual_match_reopens_the_closed_years_with_who_and_why(matching_db):
    """The document's year and every closed year after it reopen; earlier ones stay closed."""
    tx_id = _insert_filed_year_pair(matching_db)
    for year in (2023, 2024, 2025):
        _close_year(matching_db, year)

    allocated, _ = manual_match(
        matching_db,
        tx_id,
        "doc_iota_2024",
        reopen_closed_year=True,
        username="marie",
        reason="Facture 2024 reçue en retard",
    )

    assert allocated == Decimal("363.00")
    assert _closed_years(matching_db) == [2023]
    reopened = matching_db.execute(
        "SELECT entity_id, username FROM audit_log WHERE action = 'reopen' ORDER BY id"
    ).fetchall()
    assert [(r["entity_id"], r["username"]) for r in reopened] == [
        ("2024", "marie"),
        ("2025", "marie"),
    ]


def test_manual_match_never_reopens_through_a_filed_year(matching_db):
    """A filed year after the document's: nothing reopens, nothing is allocated."""
    from komptine.exceptions import KomptineError

    tx_id = _insert_filed_year_pair(matching_db)
    _close_year(matching_db, 2024)
    _close_year(matching_db, 2025)
    _mark_bnb_filed(matching_db, 2025)

    with pytest.raises(KomptineError, match="2025"):
        manual_match(
            matching_db,
            tx_id,
            "doc_iota_2024",
            reopen_closed_year=True,
            username="marie",
            reason="Correction",
        )

    assert _allocations_of(matching_db) == 0
    assert _closed_years(matching_db) == [2024, 2025]


@pytest.mark.parametrize("who, why", [(None, "Correction"), ("marie", None), ("marie", " ")])
def test_manual_match_reopen_needs_who_and_why(matching_db, who, why):
    tx_id = _insert_filed_year_pair(matching_db)
    _close_year(matching_db, 2024)

    with pytest.raises(ValidationError):
        manual_match(
            matching_db,
            tx_id,
            "doc_iota_2024",
            reopen_closed_year=True,
            username=who,
            reason=why,
        )

    assert _closed_years(matching_db) == [2024]


def test_the_filed_year_override_leaves_the_filed_snapshot_current(matching_db):
    """The superuser's filed-year correction never reopens (a filed year cannot be)."""
    tx_id = _insert_filed_year_pair(matching_db)
    _close_year(matching_db, 2024)
    _mark_bnb_filed(matching_db, 2024)

    manual_match(
        matching_db,
        tx_id,
        "doc_iota_2024",
        allow_filed_year=True,
        username="marie",
        reason="Correction voulue",
    )

    assert _allocations_of(matching_db) == 1
    assert _closed_years(matching_db) == [2024]


@pytest.mark.parametrize("lock", ["closed", "filed"])
def test_unlinking_a_document_of_a_closed_or_filed_year_is_refused(matching_db, lock):
    """Removing the link withdraws the document's VAT from that year as much as adding it."""
    from komptine.matching import delete_allocation

    tx_id = _insert_filed_year_pair(matching_db)
    manual_match(matching_db, tx_id, "doc_iota_2024")
    (alloc_id,) = matching_db.execute(
        "SELECT id FROM allocations WHERE document_id = 'doc_iota_2024'"
    ).fetchone()
    if lock == "closed":
        _close_year(matching_db, 2024)
    else:
        _mark_bnb_filed(matching_db, 2024)

    with pytest.raises(ValidationError, match="year 2024"):
        delete_allocation(matching_db, alloc_id, username="marie", reason="Mauvais lien")

    assert _allocations_of(matching_db) == 1


def test_auto_match_skips_a_document_of_a_closed_year(matching_db):
    tx_id = _insert_filed_year_pair(matching_db, doc_date="2025-11-15")
    _close_year(matching_db, 2025)

    candidates, _amb, _amb_rev, warnings = find_match_candidates(matching_db)

    assert not any(c.document_id == "doc_iota_2024" for c in candidates)
    skipped = [
        w for w in warnings if isinstance(w, dict) and w.get("document_id") == "doc_iota_2024"
    ]
    assert len(skipped) == 1
    assert "closed year 2025" in skipped[0]["text"]
    assert skipped[0]["bank_tx_id"] == tx_id


def test_cli_match_auto_dry_run_unpacks_four_tuple(matching_db, monkeypatch):
    """`komptine match auto` must unpack find_match_candidates' 4-tuple (regression:
    the CLI crashed with 'too many values to unpack' after ambiguous_reverse
    was added to the return)."""
    from click.testing import CliRunner

    import komptine.cli as cli_mod
    from komptine.cli import main

    monkeypatch.setattr(cli_mod, "_get_conn", lambda ctx: matching_db, raising=False)
    result = CliRunner().invoke(main, ["match", "auto", "--dry-run", "-y"])
    assert result.exit_code == 0, result.output
    assert "too many values to unpack" not in str(result.output)


# --- FX-aware match proposals (foreign-currency docs) ----------------------


def _seed_fx_doc(
    conn,
    doc_id,
    *,
    amount,
    currency,
    doc_date,
    doc_type="purchase_invoice",
    entity_id=None,
    supplier="US Corp",
):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id) VALUES (?, ?, ?, ?, ?, ?, ?, '0', ?, ?, 'x.pdf', ?)",
        (
            doc_id,
            "h_" + doc_id,
            doc_type,
            supplier,
            "N-" + doc_id,
            doc_date,
            amount,
            amount,
            currency,
            entity_id,
        ),
    )


def _seed_fx_tx(conn, *, amount, booking_date, currency="EUR", entity_id=None, name="CARD FX"):
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, currency, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE123', ?, ?, ?, ?, ?, ?, 'fxb', '550', ?)",
        (
            booking_date,
            booking_date,
            amount,
            currency,
            name,
            f"FXREF{amount}{booking_date}",
            entity_id,
        ),
    )
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def _seed_usd_rate(conn, day, rate):
    conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
        "VALUES ('USD', 'EUR', ?, ?)",
        (day, rate),
    )


def test_fx_proposal_cross_currency_within_tolerance(matching_db):
    from komptine.matching import find_fx_match_proposals

    _seed_usd_rate(matching_db, "2025-03-01", "0.90")
    _seed_fx_doc(matching_db, "fxdoc1", amount="100.00", currency="USD", doc_date="2025-03-03")
    tx_id = _seed_fx_tx(matching_db, amount="-91.05", booking_date="2025-03-05")  # 1.2% off 90.00
    matching_db.commit()

    props = find_fx_match_proposals(matching_db)
    mine = [p for p in props if p.document_id == "fxdoc1"]
    assert [p.bank_tx_id for p in mine] == [tx_id]
    p = mine[0]
    assert p.expected_eur == Decimal("90.00")
    assert p.same_currency is False
    assert p.rate_date == "2025-03-01"
    assert Decimal("1.1") < p.deviation_pct < Decimal("1.2")


def test_fx_proposal_gates(matching_db):
    """Tolerance, window, sign and entity-conflict gates all decline."""
    from komptine.matching import find_fx_match_proposals

    _seed_usd_rate(matching_db, "2025-03-01", "0.90")
    _seed_fx_doc(
        matching_db, "fxdoc2", amount="100.00", currency="USD", doc_date="2025-03-03", entity_id=1
    )
    _seed_fx_tx(matching_db, amount="-95.00", booking_date="2025-03-05")  # 5.6% off
    _seed_fx_tx(matching_db, amount="-90.00", booking_date="2025-06-01")  # 90d away
    _seed_fx_tx(matching_db, amount="90.00", booking_date="2025-03-05")  # wrong sign
    _seed_fx_tx(
        matching_db, amount="-90.00", booking_date="2025-03-05", entity_id=2
    )  # other entity
    matching_db.commit()

    assert [p for p in find_fx_match_proposals(matching_db) if p.document_id == "fxdoc2"] == []


def test_fx_proposal_same_currency_and_eur_excluded(matching_db):
    from komptine.matching import find_fx_match_proposals

    # same-currency GBP pair: no rate needed, tight tolerance
    _seed_fx_doc(matching_db, "fxdoc3", amount="50.00", currency="GBP", doc_date="2025-04-01")
    tx_id = _seed_fx_tx(matching_db, amount="-50.00", booking_date="2025-04-02", currency="GBP")
    # EUR docs are never proposed by the FX path
    _seed_fx_doc(matching_db, "fxdoc4", amount="77.77", currency="EUR", doc_date="2025-04-01")
    _seed_fx_tx(matching_db, amount="-77.77", booking_date="2025-04-02")
    matching_db.commit()

    props = find_fx_match_proposals(matching_db)
    assert [p.bank_tx_id for p in props if p.document_id == "fxdoc3"] == [tx_id]
    same = [p for p in props if p.document_id == "fxdoc3"][0]
    assert same.same_currency is True and same.expected_eur is None
    assert not [p for p in props if p.document_id == "fxdoc4"]


def test_fx_import_ecb_sdmx(db_conn, tmp_path):
    from komptine.fx import get_rate, import_ecb_sdmx

    xml = (
        '<?xml version="1.0"?><CompactData xmlns="urn:x"><DataSet>'
        '<Series FREQ="D" CURRENCY="USD" CURRENCY_DENOM="EUR">'
        '<Obs TIME_PERIOD="2025-01-02" OBS_VALUE="1.2500" />'
        '<Obs TIME_PERIOD="2025-01-03" OBS_VALUE="1.0000" />'
        "</Series></DataSet></CompactData>"
    )
    p = tmp_path / "usd.xml"
    p.write_text(xml)
    stats = import_ecb_sdmx(db_conn, str(p))
    assert stats["rows"] == 2 and stats["currencies"] == ["USD"]
    assert get_rate(db_conn, "USD", "EUR", "2025-01-02") == Decimal("0.8")
    # upsert: re-import overwrites, no duplicates
    stats2 = import_ecb_sdmx(db_conn, str(p))
    assert stats2["rows"] == 2
    n = db_conn.execute("SELECT COUNT(*) FROM exchange_rates WHERE from_currency='USD'").fetchone()[
        0
    ]
    assert n == 2


def test_fx_import_ecb_csv(db_conn, tmp_path):
    from komptine.fx import get_rate, import_ecb_csv

    csv_text = "Date,USD,PLN,GBP,\n2025-01-02,1.2500,4.00,N/A,\n2025-01-03,1.0000,N/A,0.80,\n"
    p = tmp_path / "eurofxref-hist.csv"
    p.write_text(csv_text)
    stats = import_ecb_csv(db_conn, str(p))
    assert stats["currencies"] == ["GBP", "PLN", "USD"]
    assert stats["rows"] == 4
    assert get_rate(db_conn, "USD", "EUR", "2025-01-02") == Decimal("0.8")
    assert get_rate(db_conn, "PLN", "EUR", "2025-01-02") == Decimal("0.25")
    assert get_rate(db_conn, "GBP", "EUR", "2025-01-03") == Decimal("1.25")
    # currency filter
    stats2 = import_ecb_csv(db_conn, str(p), currencies={"USD"})
    assert stats2["currencies"] == ["USD"]
    # date filter: the file reaches back to 1999 — nothing before `since` enters
    stats3 = import_ecb_csv(db_conn, str(p), since="2025-01-03")
    assert stats3["first"] == "2025-01-03"
    assert stats3["rows"] == 2  # USD + GBP on 2025-01-03 only


def test_match_context_fx_cache_is_the_latest_rate_in_the_year(db_conn):
    """One deterministic rate per (pair, year), aggregated server-side.

    A daily history gives one pair many rows per year; the old whole-table
    scan kept whichever row arrived last (scan-order luck) and broke the
    libsql transport at full-ECB row counts.  The bounded query pins the
    latest rate in the year — the year-end basis to_reporting_currency uses.
    """
    from komptine.matching import _build_match_context

    for row in [
        ("USD", "EUR", "2025-01-02", "0.50"),
        ("USD", "EUR", "2025-06-30", "0.70"),
        ("USD", "EUR", "2025-12-30", "0.90"),
        ("USD", "EUR", "2024-12-31", "0.40"),
        ("BTC", "EUR", "2025-02-01", "50000"),
        ("BTC", "EUR", "2025-11-15", "90000"),
    ]:
        db_conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate) "
            "VALUES (?, ?, ?, ?)",
            row,
        )
    db_conn.commit()

    ctx = _build_match_context(db_conn)
    assert ctx.fx_rates[("USD", "EUR", 2025)] == Decimal("0.90")
    assert ctx.fx_rates[("USD", "EUR", 2024)] == Decimal("0.40")
    assert ctx.fx_rates[("BTC", "EUR", 2025)] == Decimal("90000")


def test_fx_proposal_excludes_partially_allocated_docs(matching_db):
    """A doc with ANY allocation never surfaces (phantom cross-currency remainders)."""
    from komptine.matching import find_fx_match_proposals

    _seed_usd_rate(matching_db, "2025-03-01", "0.90")
    _seed_fx_doc(matching_db, "fxdoc5", amount="100.00", currency="USD", doc_date="2025-03-03")
    paid_tx = _seed_fx_tx(matching_db, amount="-89.50", booking_date="2025-03-04")
    matching_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'fxdoc5', '89.50')",
        (paid_tx,),
    )
    _seed_fx_tx(matching_db, amount="-90.00", booking_date="2025-03-05")
    matching_db.commit()

    assert [p for p in find_fx_match_proposals(matching_db) if p.document_id == "fxdoc5"] == []


def test_progressive_yields_before_running_next_strategy(matching_db, monkeypatch):
    """A consumer receives the first finalized strategy before the second runs."""
    from komptine import matching

    def fail_if_run(_ctx):
        raise AssertionError("second strategy ran too early")

    monkeypatch.setattr(matching, "_match_by_payment_reference", fail_if_run)
    stream = matching.find_match_candidates_progressive(matching_db)
    assert next(stream).strategy == "structured_comm"
    with pytest.raises(AssertionError, match="too early"):
        next(stream)
