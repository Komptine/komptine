"""Tests for documents CSV document import."""

from __future__ import annotations

import csv
import json
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine.documents import (
    dedup_file_links,
    dedup_void,
    detect_duplicates,
    get_document,
    get_document_vat_lines,
    import_documents_csv,
    link_files,
    list_documents,
    mark_duplicate,
    parse_vat_lines,
    void_document,
)
from komptine.exceptions import ValidationError

# --- Helpers ---

CSV_FIELDS = [
    "file_hash",
    "Filename",
    "UBLVersionID",
    "ID",
    "IssueDate",
    "InvoiceTypeCode",
    "InvoiceTypeCode_listID",
    "Note",
    "TaxPointDate",
    "Supplier_PartyName",
    "Supplier_StreetName",
    "Supplier_CityName",
    "Supplier_PostalZone",
    "Supplier_CountryCode",
    "PaymentID",
    "TaxTotal_TaxAmount",
    "TaxTotal_TaxAmount_currencyID",
    "TaxExclusiveAmount",
    "TaxExclusiveAmount_currencyID",
    "PayableAmount",
    "PayableAmount_currencyID",
    "Description",
    "vat_lines",
]

CSV_FIELDS_NO_HASH = [f for f in CSV_FIELDS if f != "file_hash"]
CSV_FIELDS_NO_VAT_LINES = [f for f in CSV_FIELDS if f != "vat_lines"]


def _write_documents_csv(rows: list[dict], fields: list[str] | None = None) -> Path:
    """Write documents CSV rows to a temp file."""
    if fields is None:
        fields = CSV_FIELDS
    with NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return Path(f.name)


def _register_file_hashes(conn, rows: list[dict]) -> None:
    """Pre-register file hashes in document_files so import can reference them."""
    for row in rows:
        file_hash = row.get("file_hash", "").strip()
        if not file_hash:
            continue
        existing = conn.execute(
            "SELECT id FROM document_files WHERE id = ?", (file_hash,)
        ).fetchone()
        if existing:
            continue
        filename = row.get("Filename", "unknown.pdf")
        conn.execute(
            "INSERT INTO document_files (id, filename, content_type, file_size) "
            "VALUES (?, ?, 'application/pdf', 1000)",
            (file_hash, filename),
        )
    conn.commit()


SAMPLE_PURCHASE = {
    "file_hash": "aabbccdd11223344aabbccdd11223344",
    "Filename": "invoice_001.pdf",
    "UBLVersionID": "2.1",
    "ID": "2023-001",
    "IssueDate": "15/03/2023",
    "InvoiceTypeCode": "380",
    "InvoiceTypeCode_listID": "UNCL1001",
    "Note": "Acme SPRL - 2023-001",
    "TaxPointDate": "",
    "Supplier_PartyName": "Acme SPRL",
    "Supplier_StreetName": "Rue Test 1",
    "Supplier_CityName": "Bruxelles",
    "Supplier_PostalZone": "1000",
    "Supplier_CountryCode": "BE",
    "PaymentID": "",
    "TaxTotal_TaxAmount": "210.00",
    "TaxTotal_TaxAmount_currencyID": "EUR",
    "TaxExclusiveAmount": "1000.00",
    "TaxExclusiveAmount_currencyID": "EUR",
    "PayableAmount": "1210.00",
    "PayableAmount_currencyID": "EUR",
    "Description": "Consulting services",
    "vat_lines": "0.21:1000.00:210.00:82",
}

SAMPLE_CREDIT_NOTE = {
    **SAMPLE_PURCHASE,
    "file_hash": "eeff0011223344556677889900aabbcc",
    "ID": "2023-001-CR",
    "InvoiceTypeCode": "381",
    "TaxTotal_TaxAmount": "-42.00",
    "TaxExclusiveAmount": "-200.00",
    "PayableAmount": "-242.00",
    "Description": "Credit for overage",
    "vat_lines": "0.21:-200.00:-42.00:82",
}

SAMPLE_FOREIGN = {
    **SAMPLE_PURCHASE,
    "file_hash": "ff00112233445566778899aabbccddee",
    "ID": "US-2023-001",
    "Supplier_PartyName": "Omega Insights LLC",
    "Supplier_CountryCode": "US",
    "TaxTotal_TaxAmount": "0",
    "TaxExclusiveAmount": "1500.00",
    "PayableAmount": "1500.00",
    "PayableAmount_currencyID": "USD",
    "Description": "US consulting",
    "vat_lines": "0.00:1500.00:0.00:82",
}


# --- parse_vat_lines ---


def test_parse_vat_lines_single():
    lines = parse_vat_lines("0.21:1000.00:210.00:82")
    assert len(lines) == 1
    assert lines[0].vat_rate == Decimal("0.21")
    assert lines[0].base_amount == Decimal("1000.00")
    assert lines[0].vat_amount == Decimal("210.00")
    assert lines[0].vat_grid_code == "82"


def test_parse_vat_lines_multiple():
    lines = parse_vat_lines("0.21:500.00:105.00:82;0.06:500.00:30.00:81")
    assert len(lines) == 2
    assert lines[0].vat_grid_code == "82"
    assert lines[1].vat_grid_code == "81"


def test_parse_vat_lines_zero_vat():
    lines = parse_vat_lines("0.00:1500.00:0.00:00")
    assert len(lines) == 1
    assert lines[0].vat_rate == Decimal("0.00")


def test_parse_vat_lines_empty():
    assert parse_vat_lines("") == []
    assert parse_vat_lines(None) == []


def test_parse_vat_lines_no_grid():
    lines = parse_vat_lines("0.21:1000.00:210.00")
    assert len(lines) == 1
    assert lines[0].vat_grid_code is None


def test_parse_vat_lines_invalid():
    with pytest.raises(ValidationError, match="Invalid vat_lines"):
        parse_vat_lines("0.21:1000.00")  # Missing amount


def test_enforce_autoliquidation_rates_corrects_nonzero():
    """Autoliquidation grid with vat_rate/vat_amount is corrected."""
    from komptine.documents import DocumentVatLine, _enforce_autoliquidation_rates

    lines = [DocumentVatLine(Decimal("0.21"), Decimal("500.00"), Decimal("105.00"), "88")]
    result = _enforce_autoliquidation_rates(lines)
    assert result[0].vat_rate == Decimal("0")
    assert result[0].vat_amount == Decimal("0")
    assert result[0].base_amount == Decimal("605.00")
    assert result[0].vat_grid_code == "88"


def test_enforce_autoliquidation_rates_leaves_correct_unchanged():
    from komptine.documents import DocumentVatLine, _enforce_autoliquidation_rates

    lines = [DocumentVatLine(Decimal("0"), Decimal("800.00"), Decimal("0"), "86")]
    result = _enforce_autoliquidation_rates(lines)
    assert result[0].base_amount == Decimal("800.00")
    assert result[0].vat_rate == Decimal("0")


def test_enforce_autoliquidation_rates_ignores_regular_grids():
    from komptine.documents import DocumentVatLine, _enforce_autoliquidation_rates

    lines = [DocumentVatLine(Decimal("0.21"), Decimal("1000.00"), Decimal("210.00"), "82")]
    result = _enforce_autoliquidation_rates(lines)
    assert result[0].vat_rate == Decimal("0.21")
    assert result[0].vat_amount == Decimal("210.00")


# --- import_documents_csv ---


def test_import_single_purchase(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1
    assert result.skipped == 0

    doc = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert doc is not None
    assert doc.supplier_or_customer == "Acme SPRL"
    assert doc.document_number == "2023-001"
    assert doc.document_date == "2023-03-15"  # Converted from DD/MM/YYYY
    assert doc.document_type == "purchase_invoice"
    assert doc.amount_excl_vat == Decimal("1000.00")
    assert doc.vat_amount == Decimal("210.00")
    assert doc.amount_incl_vat == Decimal("1210.00")
    assert doc.currency == "EUR"
    assert doc.supplier_country_code == "BE"


def test_import_vat_lines_stored(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    vat_lines = get_document_vat_lines(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert len(vat_lines) == 1
    assert vat_lines[0].vat_rate == Decimal("0.21")
    assert vat_lines[0].base_amount == Decimal("1000.00")
    assert vat_lines[0].vat_grid_code == "82"


def test_import_credit_note(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_CREDIT_NOTE])
    csv_path = _write_documents_csv([SAMPLE_CREDIT_NOTE])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1

    doc = get_document(db_conn, SAMPLE_CREDIT_NOTE["file_hash"])
    assert doc.document_type == "credit_note_purchase_reversal"
    assert doc.amount_incl_vat == Decimal("-242.00")


def test_import_foreign_currency(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_FOREIGN])
    csv_path = _write_documents_csv([SAMPLE_FOREIGN])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1

    doc = get_document(db_conn, SAMPLE_FOREIGN["file_hash"])
    assert doc.currency == "USD"
    assert doc.supplier_country_code == "US"
    assert doc.vat_amount == Decimal("0")


def test_import_duplicate_skipped(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 0
    assert result.skipped == 1


def test_import_composite_hash_warning(db_conn):
    """Two different file hashes with same supplier/number/date trigger a warning."""
    row2 = {**SAMPLE_PURCHASE, "file_hash": "different_hash_same_invoice_1234"}
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    csv_path2 = _write_documents_csv([row2])
    result = import_documents_csv(db_conn, csv_path2)
    assert result.inserted == 1
    assert any("Possible duplicate" in w for w in result.warnings)


def test_import_rejects_missing_file_hash_column(db_conn):
    """CSV without file_hash column is rejected."""
    row = {k: v for k, v in SAMPLE_PURCHASE.items() if k != "file_hash"}
    csv_path = _write_documents_csv([row], fields=CSV_FIELDS_NO_HASH)
    with pytest.raises(ValidationError, match="missing the required 'file_hash' column"):
        import_documents_csv(db_conn, csv_path)


def test_import_rejects_missing_vat_lines_column(db_conn):
    """CSV without vat_lines column is rejected."""
    row = {k: v for k, v in SAMPLE_PURCHASE.items() if k != "vat_lines"}
    csv_path = _write_documents_csv([row], fields=CSV_FIELDS_NO_VAT_LINES)
    with pytest.raises(ValidationError, match="missing the required 'vat_lines' column"):
        import_documents_csv(db_conn, csv_path)


def test_import_skips_row_with_vat_but_no_lines(db_conn):
    """Row with non-zero TaxTotal_TaxAmount but empty vat_lines is skipped."""
    row = {**SAMPLE_PURCHASE, "vat_lines": ""}
    _register_file_hashes(db_conn, [row])
    csv_path = _write_documents_csv([row])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 0
    assert any("no vat_lines breakdown" in w for w in result.warnings)


def test_import_derives_headline_from_lines(db_conn):
    """Headline amounts are derived from vat_lines, not CSV columns."""
    row = {
        **SAMPLE_PURCHASE,
        # CSV headlines intentionally wrong
        "TaxExclusiveAmount": "999.99",
        "TaxTotal_TaxAmount": "999.99",
        "PayableAmount": "999.99",
        # VAT lines are correct
        "vat_lines": "0.21:1000.00:210.00:82",
    }
    _register_file_hashes(db_conn, [row])
    csv_path = _write_documents_csv([row])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1
    assert any("differs from" in w for w in result.warnings)

    doc = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert doc.amount_excl_vat == Decimal("1000.00")
    assert doc.vat_amount == Decimal("210.00")
    assert doc.amount_incl_vat == Decimal("1210.00")


def test_import_zero_vat_auto_creates_line(db_conn):
    """Zero-VAT row with empty vat_lines gets a 0% line auto-created."""
    row = {**SAMPLE_FOREIGN, "vat_lines": ""}
    _register_file_hashes(db_conn, [row])
    csv_path = _write_documents_csv([row])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1

    vat_lines = get_document_vat_lines(db_conn, row["file_hash"])
    assert len(vat_lines) == 1
    assert vat_lines[0].vat_rate == Decimal("0")
    assert vat_lines[0].base_amount == Decimal("1500.00")


def test_import_multiple_documents(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE, SAMPLE_FOREIGN])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE, SAMPLE_FOREIGN])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 3


def test_import_sets_file_key_and_document_id(db_conn):
    """Import sets documents.file_key and document_files.document_id."""
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 1

    doc = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert doc.file_key == SAMPLE_PURCHASE["file_hash"]

    file_row = db_conn.execute(
        "SELECT document_id FROM document_files WHERE id = ?",
        (SAMPLE_PURCHASE["file_hash"],),
    ).fetchone()
    assert file_row["document_id"] == SAMPLE_PURCHASE["file_hash"]


def test_import_skips_empty_file_hash(db_conn):
    """Row with empty file_hash is skipped with a warning."""
    row = {**SAMPLE_PURCHASE, "file_hash": ""}
    csv_path = _write_documents_csv([row])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 0
    assert result.skipped == 1
    assert any("empty file_hash" in w for w in result.warnings)


def test_import_skips_file_hash_not_in_document_files(db_conn):
    """Row with file_hash not in document_files is skipped with a warning."""
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    result = import_documents_csv(db_conn, csv_path)
    assert result.inserted == 0
    assert result.skipped == 1
    assert any("not found in document_files" in w for w in result.warnings)


# --- list_documents ---


def test_list_documents(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    import_documents_csv(db_conn, csv_path)

    docs = list_documents(db_conn)
    assert len(docs) == 2


def test_list_documents_type_filter(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    import_documents_csv(db_conn, csv_path)

    purchases = list_documents(db_conn, doc_type="purchase_invoice")
    assert len(purchases) == 1


def test_list_documents_date_filter(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    docs = list_documents(db_conn, from_date="2023-03-01", to_date="2023-03-31")
    assert len(docs) == 1

    docs = list_documents(db_conn, from_date="2023-04-01")
    assert len(docs) == 0


# --- void ---


def test_void_document(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="duplicate", username="test-user")
    doc = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert doc.is_void is True

    # Voided docs excluded from list
    docs = list_documents(db_conn)
    assert len(docs) == 0


def test_void_document_writes_audit_log(db_conn):
    """Every void leaves an audit_log row with the reason."""
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="duplicate", username="test-user")

    rows = db_conn.execute(
        "SELECT username, action, changes FROM audit_log "
        "WHERE entity_type = 'document' AND entity_id = ? AND action = 'void'",
        (SAMPLE_PURCHASE["file_hash"],),
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["username"] == "test-user"
    changes = json.loads(rows[0]["changes"])
    assert changes["reason"]["new"] == "duplicate"
    assert changes["is_void"] == {"old": 0, "new": 1}


def test_void_document_requires_username_and_reason(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    with pytest.raises(ValidationError, match="username"):
        void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="dup", username="")
    with pytest.raises(ValidationError, match="reason"):
        void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="", username="test-user")


def test_void_already_voided_raises(db_conn):
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="dup", username="test-user")

    with pytest.raises(ValidationError, match="already voided"):
        void_document(db_conn, SAMPLE_PURCHASE["file_hash"], reason="again", username="test-user")


def test_void_not_found_raises(db_conn):
    with pytest.raises(ValidationError, match="not found"):
        void_document(db_conn, "nonexistent_hash", reason="reason", username="test-user")


def _setup_allocated_doc(conn):
    """Insert a document, bank transaction, and allocation linking them."""
    from komptine.accounts import add_account

    add_account(conn, "550", "Banque", "asset")
    add_account(conn, "6110", "Entretien", "expense")
    add_account(conn, "411", "TVA récup", "asset")
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE123', 'EUR', '550')"
    )

    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Acme SPRL', 'supplier')")
    entity_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    _register_file_hashes(conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(conn, csv_path)

    conn.execute(
        "UPDATE documents SET entity_id = ? WHERE id = ?",
        (entity_id, SAMPLE_PURCHASE["file_hash"]),
    )

    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, bank_ref, import_batch, "
        "account_code, entity_id) "
        "VALUES (1, 'BE123', '2023-03-15', '2023-03-15', '-1210.00', 'REF1', 'b1', '550', ?)",
        (entity_id,),
    )
    conn.commit()

    from komptine.matching import book_bank_transaction

    book_bank_transaction(conn, 1, "6110", document_id=SAMPLE_PURCHASE["file_hash"])
    conn.commit()
    return SAMPLE_PURCHASE["file_hash"]


def test_void_document_clears_allocations(db_conn):
    """Voiding a document removes its allocations and journal entry."""
    doc_id = _setup_allocated_doc(db_conn)

    alloc = db_conn.execute(
        "SELECT COUNT(*) as cnt FROM allocations WHERE document_id = ?",
        (doc_id,),
    ).fetchone()
    assert alloc["cnt"] == 1

    void_document(db_conn, doc_id, reason="bad invoice", username="test-user")

    alloc = db_conn.execute(
        "SELECT COUNT(*) as cnt FROM allocations WHERE document_id = ?",
        (doc_id,),
    ).fetchone()
    assert alloc["cnt"] == 0
    je = db_conn.execute(
        "SELECT COUNT(*) as cnt FROM journal_entries WHERE bank_transaction_id = 1"
    ).fetchone()
    assert je["cnt"] == 0


def test_void_document_deletes_journal_entry(db_conn):
    """Voiding a document hard-deletes the associated journal entry."""
    doc_id = _setup_allocated_doc(db_conn)

    entries_before = db_conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()[
        "cnt"
    ]
    assert entries_before >= 1

    void_document(db_conn, doc_id, reason="bad invoice", username="test-user")

    entries_after = db_conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()["cnt"]
    assert entries_after == entries_before - 1

    snapshot = db_conn.execute(
        "SELECT * FROM entry_deletions WHERE reason = 'bad invoice'"
    ).fetchone()
    assert snapshot is not None


def test_delete_allocation_clears_link(db_conn):
    """Deleting an allocation removes it but preserves the journal entry."""
    from komptine.matching import delete_allocation

    doc_id = _setup_allocated_doc(db_conn)

    alloc = db_conn.execute(
        "SELECT id FROM allocations WHERE document_id = ?", (doc_id,)
    ).fetchone()
    assert alloc is not None
    alloc_id = alloc["id"]

    result = delete_allocation(db_conn, alloc_id, username="tester", reason="wrong match")
    assert result["allocation_id"] == alloc_id
    assert result["document_id"] == doc_id

    remaining = db_conn.execute(
        "SELECT COUNT(*) as cnt FROM allocations WHERE document_id = ?", (doc_id,)
    ).fetchone()
    assert remaining["cnt"] == 0
    je = db_conn.execute(
        "SELECT COUNT(*) as cnt FROM journal_entries WHERE bank_transaction_id = 1"
    ).fetchone()
    assert je["cnt"] == 1


def test_delete_allocation_preserves_journal_entry(db_conn):
    """Deleting an allocation does not delete the bank TX's journal entry."""
    from komptine.matching import delete_allocation

    _setup_allocated_doc(db_conn)

    alloc = db_conn.execute(
        "SELECT id, journal_entry_id FROM allocations WHERE bank_transaction_id = 1"
    ).fetchone()
    assert alloc["journal_entry_id"] is not None

    entries_before = db_conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()[
        "cnt"
    ]

    delete_allocation(db_conn, alloc["id"], username="tester", reason="test unlink")

    entries_after = db_conn.execute("SELECT COUNT(*) as cnt FROM journal_entries").fetchone()["cnt"]
    assert entries_after == entries_before


def test_delete_allocation_not_found(db_conn):
    """Deleting a non-existent allocation raises ValidationError."""
    from komptine.exceptions import ValidationError
    from komptine.matching import delete_allocation

    with pytest.raises(ValidationError, match="not found"):
        delete_allocation(db_conn, 99999, username="tester", reason="wrong match")


def test_delete_allocation_audits_both_sides(db_conn):
    """The unlink is recorded on the bank transaction AND the document.

    Either detail page is where a reader asks what happened to a link that used
    to be there, so both must carry the entry — and the snapshot must preserve
    enough to reconstruct the removed row.
    """
    import json

    from komptine.matching import delete_allocation

    doc_id = _setup_allocated_doc(db_conn)
    alloc = db_conn.execute(
        "SELECT id, allocated_amount FROM allocations WHERE document_id = ?", (doc_id,)
    ).fetchone()

    delete_allocation(
        db_conn, alloc["id"], username="tester", reason="London invoice on an Amsterdam charge"
    )

    rows = db_conn.execute(
        "SELECT entity_type, entity_id, username, changes FROM audit_log "
        "WHERE action = 'allocation_delete' ORDER BY entity_type"
    ).fetchall()
    assert [r["entity_type"] for r in rows] == ["bank_transaction", "document"]
    assert rows[0]["entity_id"] == "1"
    assert rows[1]["entity_id"] == doc_id
    for row in rows:
        assert row["username"] == "tester"
        changes = json.loads(row["changes"])
        assert changes["reason"] == "London invoice on an Amsterdam charge"
        snapshot = changes["allocation"]["old"]
        assert changes["allocation"]["new"] is None
        assert snapshot["allocation_id"] == alloc["id"]
        assert snapshot["document_id"] == doc_id
        assert snapshot["allocated_amount"] == alloc["allocated_amount"]


@pytest.mark.parametrize(
    ("username", "reason", "expected"),
    [
        ("", "wrong match", "username"),
        ("tester", "", "reason"),
        ("tester", "   ", "reason"),
    ],
)
def test_delete_allocation_requires_audit_identity(db_conn, username, reason, expected):
    """No unlink without a stated author and justification, and no partial write."""
    from komptine.exceptions import ValidationError
    from komptine.matching import delete_allocation

    doc_id = _setup_allocated_doc(db_conn)
    alloc = db_conn.execute(
        "SELECT id FROM allocations WHERE document_id = ?", (doc_id,)
    ).fetchone()

    with pytest.raises(ValidationError, match=expected):
        delete_allocation(db_conn, alloc["id"], username=username, reason=reason)

    still_there = db_conn.execute(
        "SELECT COUNT(*) AS cnt FROM allocations WHERE id = ?", (alloc["id"],)
    ).fetchone()
    assert still_there["cnt"] == 1
    logged = db_conn.execute(
        "SELECT COUNT(*) AS cnt FROM audit_log WHERE action = 'allocation_delete'"
    ).fetchone()
    assert logged["cnt"] == 0


# --- duplicate detection on import ---


def test_import_marks_duplicate_on_import(db_conn):
    """A second document with same supplier, date, and amount is marked as duplicate."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "different_hash_same_invoice_1234",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    csv_path2 = _write_documents_csv([row2])
    result = import_documents_csv(db_conn, csv_path2)
    assert result.inserted == 1
    assert result.duplicates_marked == 1

    doc = get_document(db_conn, row2["file_hash"])
    assert doc.duplicate_of == SAMPLE_PURCHASE["file_hash"]

    # Original is NOT marked as duplicate
    original = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert original.duplicate_of is None


def test_import_different_amount_not_duplicate(db_conn):
    """Documents with different amounts are not duplicates."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "different_hash_different_amt_01",
        "TaxExclusiveAmount": "2000.00",
        "TaxTotal_TaxAmount": "420.00",
        "PayableAmount": "2420.00",
        "vat_lines": "0.21:2000.00:420.00:82",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    csv_path2 = _write_documents_csv([row2])
    result = import_documents_csv(db_conn, csv_path2)
    assert result.duplicates_marked == 0

    doc = get_document(db_conn, row2["file_hash"])
    assert doc.duplicate_of is None


def test_import_different_supplier_not_duplicate(db_conn):
    """Documents from different suppliers are not duplicates."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "different_hash_different_sup_01",
        "Supplier_PartyName": "Beta Corp",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)

    csv_path2 = _write_documents_csv([row2])
    result = import_documents_csv(db_conn, csv_path2)
    assert result.duplicates_marked == 0


def test_list_documents_duplicates_only(db_conn):
    """The duplicates_only filter returns only duplicate documents."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "different_hash_for_dupe_filter1",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    import_documents_csv(db_conn, csv_path)

    csv_path2 = _write_documents_csv([row2])
    import_documents_csv(db_conn, csv_path2)

    all_docs = list_documents(db_conn)
    assert len(all_docs) == 3

    dupes = list_documents(db_conn, duplicates_only=True)
    assert len(dupes) == 1
    assert dupes[0].id == row2["file_hash"]


def test_list_documents_search(db_conn):
    """Search matches across id, composite_hash, supplier, number, description,
    structured_comm, and payment_reference."""
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    import_documents_csv(db_conn, csv_path)

    # Search by supplier name
    docs = list_documents(db_conn, search="Acme")
    assert len(docs) == 2

    # Search by document number
    docs = list_documents(db_conn, search="2023-001-CR")
    assert len(docs) == 1
    assert docs[0].document_number == "2023-001-CR"

    # Search by description
    docs = list_documents(db_conn, search="overage")
    assert len(docs) == 1

    # Search by doc id (file_hash)
    docs = list_documents(db_conn, search=SAMPLE_PURCHASE["file_hash"][:12])
    assert len(docs) == 1
    assert docs[0].id == SAMPLE_PURCHASE["file_hash"]

    # Search by composite_hash
    doc = list_documents(db_conn)[0]
    assert doc.composite_hash is not None
    docs = list_documents(db_conn, search=doc.composite_hash[:12])
    assert any(d.composite_hash == doc.composite_hash for d in docs)

    # Search by structured_comm
    sample_with_comm = {
        **SAMPLE_PURCHASE,
        "file_hash": "ff00112233445566778899aabbccddee",
        "ID": "INV-0001",
        "PaymentID": "+++123/4567/89002+++",
    }
    _register_file_hashes(db_conn, [sample_with_comm])
    csv_path = _write_documents_csv([sample_with_comm])
    import_documents_csv(db_conn, csv_path)
    docs = list_documents(db_conn, search="123/4567/89002")
    assert len(docs) == 1
    assert docs[0].structured_comm == "+++123/4567/89002+++"

    # No match
    docs = list_documents(db_conn, search="nonexistent_xyz_12345")
    assert len(docs) == 0


# --- batch detect_duplicates ---


def test_detect_duplicates_batch(db_conn):
    """Batch scan marks duplicates among existing documents."""
    # Insert two documents with same supplier/date/amount but bypass the
    # import-time detection by inserting directly
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "hash_a",
            "comp_a",
            "purchase_invoice",
            "Acme SPRL",
            "INV-001",
            "2023-03-15",
            "1000.00",
            "210.00",
            "1210.00",
            "EUR",
            "a.pdf",
        ),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "hash_b",
            "comp_b",
            "purchase_invoice",
            "Acme SPRL",
            "INV-001",
            "2023-03-15",
            "1000.00",
            "210.00",
            "1210.00",
            "EUR",
            "b.pdf",
        ),
    )
    db_conn.commit()

    result = detect_duplicates(db_conn)
    assert result.duplicates_marked == 1

    doc_b = get_document(db_conn, "hash_b")
    assert doc_b.duplicate_of == "hash_a"

    doc_a = get_document(db_conn, "hash_a")
    assert doc_a.duplicate_of is None


def test_detect_duplicates_clears_when_original_voided(db_conn):
    """Voiding the canonical doc immediately rehabilitates its duplicates."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "hash_for_void_clear_test_0001",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    csv_path2 = _write_documents_csv([row2])
    import_documents_csv(db_conn, csv_path2)

    # Confirm duplicate is marked
    doc = get_document(db_conn, row2["file_hash"])
    assert doc.duplicate_of == SAMPLE_PURCHASE["file_hash"]

    # Void the original — cascade should clear duplicate_of immediately
    void_document(
        db_conn, SAMPLE_PURCHASE["file_hash"], reason="wrong invoice", username="test-user"
    )

    doc = get_document(db_conn, row2["file_hash"])
    assert doc.duplicate_of is None

    # Re-run detection — nothing left to clear
    result = detect_duplicates(db_conn)
    assert result.duplicates_cleared == 0


def test_detect_duplicates_idempotent(db_conn):
    """Running detect_duplicates twice doesn't double-mark."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "hash_for_idempotent_test_0001",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    csv_path2 = _write_documents_csv([row2])
    import_documents_csv(db_conn, csv_path2)

    detect_duplicates(db_conn)
    result2 = detect_duplicates(db_conn)
    # Second run should find 0 new duplicates (already marked)
    assert result2.duplicates_marked == 0


def _insert_plain_doc(conn, doc_id, *, date="2024-05-21", amount="14520.00"):
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'ALPHA SA', 'INV-2024/05', ?, "
        "'12000.00', '2520.00', ?, 'EUR', ?)",
        (doc_id, f"comp_{doc_id}", date, amount, f"{doc_id}.pdf"),
    )


def _allocate_to_new_tx(conn, doc_id, tx_id):
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, bank_ref, import_batch) "
        "VALUES (?, 'BE00000000000000', '2024-05-21', '2024-05-21', '-14520.00', 'EUR', ?, "
        "'test')",
        (tx_id, f"REF-{tx_id}"),
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '14520.00')",
        (tx_id, doc_id),
    )


def test_detect_duplicates_never_marks_linked_document(db_conn):
    """The pièce carrying the payment survives the scan, whatever its rowid."""
    _insert_plain_doc(db_conn, "dup_linked_early")
    _insert_plain_doc(db_conn, "dup_linked_late")
    _allocate_to_new_tx(db_conn, "dup_linked_late", 990001)
    db_conn.commit()

    detect_duplicates(db_conn)

    assert get_document(db_conn, "dup_linked_late").duplicate_of is None


def test_detect_duplicates_keeps_audited_canonical_with_link(db_conn):
    """An audited "this copy survives" curation holds across rescans.

    A canonical invoice cleared by an audited curation is not re-marked toward its
    earlier-rowid copy by the next scan (rowid order alone must not decide), or each
    pair would become a mutual duplicate cycle.
    """
    _insert_plain_doc(db_conn, "cur_early")
    _insert_plain_doc(db_conn, "cur_late")
    _allocate_to_new_tx(db_conn, "cur_late", 990002)
    db_conn.commit()
    mark_duplicate(
        db_conn, "cur_early", "cur_late", username="tester", reason="copy of the linked pièce"
    )
    db_conn.commit()

    detect_duplicates(db_conn)

    assert get_document(db_conn, "cur_late").duplicate_of is None
    assert get_document(db_conn, "cur_early").duplicate_of == "cur_late"


def _insert_comm_doc(conn, doc_id, supplier, date, amount, comm, number="INV"):
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, structured_comm) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"comp_{doc_id}",
            "purchase_invoice",
            supplier,
            number,
            date,
            amount,
            "0",
            amount,
            "EUR",
            f"{doc_id}.pdf",
            comm,
        ),
    )


def test_detect_duplicates_by_structured_comm(db_conn):
    """Same structured_comm at the same date and amount is a duplicate."""
    _insert_comm_doc(db_conn, "sc_a", "Supplier A", "2023-03-15", "121", "+++090/9337/55493+++")
    _insert_comm_doc(db_conn, "sc_b", "Different Name", "2023-03-15", "121", "+++090/9337/55493+++")
    db_conn.commit()

    result = detect_duplicates(db_conn)
    assert result.duplicates_marked == 1

    doc_b = get_document(db_conn, "sc_b")
    assert doc_b.duplicate_of == "sc_a"


def test_detect_duplicates_keeps_recurring_reference_documents_distinct(db_conn):
    """A recurring payer reference must not weld a whole correspondence together.

    An SPF VAT OGM, a syndic provision reference or an insurance policy number
    is reprinted unchanged on every statement the counterparty sends.  Marking
    those statements duplicates of one another would hide real pièces from the
    matching pool.
    """
    ogm = "+++123/4567/89002+++"
    _insert_comm_doc(db_conn, "vat_q1", "FOD Financien", "2024-01-10", "1000.00", ogm)
    _insert_comm_doc(db_conn, "vat_q2", "FOD Financien", "2024-10-10", "2000.00", ogm)
    # Same amount, different statement date — still two distinct statements.
    _insert_comm_doc(db_conn, "vat_q3", "FOD Financien", "2025-01-10", "3000.00", ogm)
    _insert_comm_doc(db_conn, "vat_q4", "FOD Financien", "2025-04-10", "3000.00", ogm)
    db_conn.commit()

    detect_duplicates(db_conn)

    for doc_id in ("vat_q1", "vat_q2", "vat_q3", "vat_q4"):
        assert get_document(db_conn, doc_id).duplicate_of is None


def test_detect_duplicates_repoints_a_flag_at_the_real_original(db_conn):
    """A flag naming a non-partner is re-pointed, not left dangling.

    Marking only ever touches rows where ``duplicate_of IS NULL``, so a copy
    that keeps a partner of its own would carry a stale original forever unless
    the clear pass judges the *pair* and runs first.
    """
    ogm = "+++123/4567/89002+++"
    # Two genuine copies of one statement, plus an unrelated statement the old
    # bare-reference rule had made their "original".
    _insert_comm_doc(db_conn, "unrelated", "FOD Financien", "2025-01-10", "3000.00", ogm)
    _insert_comm_doc(db_conn, "copy_a", "FOD Financien", "2025-04-23", "4000.00", ogm)
    _insert_comm_doc(db_conn, "copy_b", "FOD Financien", "2025-04-23", "4000.00", ogm)
    db_conn.execute("UPDATE documents SET duplicate_of = 'unrelated' WHERE id = 'copy_a'")
    db_conn.execute("UPDATE documents SET duplicate_of = 'copy_a' WHERE id = 'copy_b'")
    db_conn.commit()

    detect_duplicates(db_conn)

    assert get_document(db_conn, "unrelated").duplicate_of is None
    assert get_document(db_conn, "copy_a").duplicate_of is None
    assert get_document(db_conn, "copy_b").duplicate_of == "copy_a"


def _insert_typed_doc(conn, doc_id, supplier, date, amount, doc_type, *, comm=None, entity_id=None):
    """Insert a document with an explicit ``document_type`` (and optional entity)."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, structured_comm, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"comp_{doc_id}",
            doc_type,
            supplier,
            f"NUM-{doc_id}",
            date,
            amount,
            "0",
            amount,
            "EUR",
            f"{doc_id}.pdf",
            comm,
            entity_id,
        ),
    )


def test_detect_duplicates_never_welds_a_credit_note_to_its_invoice(db_conn):
    """A reversal is not a copy of the invoice it reverses.

    A credit note carries the same counterparty, date and amount as its
    invoice by construction, so every strategy matched the pair and marked the
    reversal a duplicate — which drops it out of the matching pool, leaving the
    refund on the bank statement permanently undocumented.
    """
    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (7, 'Exemple VZW', 'supplier')"
    )
    # Strategy 1 (entity), 2 (supplier) and 3 (structured comm) all match here.
    _insert_typed_doc(
        db_conn,
        "inv",
        "Exemple VZW",
        "2022-11-10",
        "180.00",
        "purchase_invoice",
        comm="+++123/4567/89012+++",
        entity_id=7,
    )
    _insert_typed_doc(
        db_conn,
        "cn",
        "Exemple VZW",
        "2022-11-10",
        "180.00",
        "credit_note_purchase_reversal",
        comm="+++123/4567/89012+++",
        entity_id=7,
    )
    # A genuine second scan of the invoice must still be caught.
    _insert_typed_doc(
        db_conn,
        "inv_rescan",
        "Exemple VZW",
        "2022-11-10",
        "180.00",
        "purchase_invoice",
        comm="+++123/4567/89012+++",
        entity_id=7,
    )
    db_conn.commit()

    detect_duplicates(db_conn)

    assert get_document(db_conn, "cn").duplicate_of is None
    assert get_document(db_conn, "inv").duplicate_of is None
    assert get_document(db_conn, "inv_rescan").duplicate_of == "inv"


def test_detect_duplicates_clears_a_credit_note_welded_to_an_invoice(db_conn):
    """The clear pass drops an existing wrong-polarity flag."""
    _insert_typed_doc(
        db_conn, "inv2", "Theatre Exemple", "2025-03-14", "134.00", "purchase_invoice"
    )
    _insert_typed_doc(
        db_conn,
        "cn2",
        "Theatre Exemple",
        "2025-03-14",
        "134.00",
        "credit_note_purchase_reversal",
    )
    db_conn.execute("UPDATE documents SET duplicate_of = 'inv2' WHERE id = 'cn2'")
    db_conn.commit()

    result = detect_duplicates(db_conn)

    assert result.duplicates_cleared == 1
    assert get_document(db_conn, "cn2").duplicate_of is None


def test_detect_duplicates_preserves_audited_manual_mark(db_conn):
    """A re-scan must not undo an audited manual duplicate mark.

    ``mark_duplicate`` exists for the copy no strategy can catch — the same
    pièce scanned twice with dates a day apart — so every clear-pass would
    otherwise silently revert the curation.
    """
    from komptine.documents import mark_duplicate

    _insert_comm_doc(db_conn, "scan_a", "Supplier A", "2023-03-15", "121", None, number="INV-1")
    _insert_comm_doc(db_conn, "scan_b", "Supplier A", "2023-03-16", "121", None, number="INV-1")
    db_conn.commit()

    assert mark_duplicate(
        db_conn, "scan_b", "scan_a", username="tester", reason="same pièce, date read a day apart"
    )
    db_conn.commit()

    detect_duplicates(db_conn)

    assert get_document(db_conn, "scan_b").duplicate_of == "scan_a"


def test_find_duplicate_by_structured_comm(db_conn):
    """_find_duplicate_original needs the comm AND the date AND the amount."""
    from komptine.documents import _find_duplicate_original

    _insert_comm_doc(db_conn, "existing", "Supplier A", "2023-03-15", "121", "+++090/9337/55493+++")
    db_conn.commit()

    # Same reference, same date and amount, different supplier spelling → duplicate
    assert (
        _find_duplicate_original(
            db_conn,
            "Other Supplier",
            "2023-03-15",
            "121",
            structured_comm="+++090/9337/55493+++",
            document_type="purchase_invoice",
        )
        == "existing"
    )

    # Same reference, different amount → a different statement, not a duplicate
    assert (
        _find_duplicate_original(
            db_conn,
            "Other Supplier",
            "2023-03-15",
            "999.00",
            structured_comm="+++090/9337/55493+++",
            document_type="purchase_invoice",
        )
        is None
    )

    # Same reference, different date → a different statement, not a duplicate
    assert (
        _find_duplicate_original(
            db_conn,
            "Other Supplier",
            "2023-04-01",
            "121",
            structured_comm="+++090/9337/55493+++",
            document_type="purchase_invoice",
        )
        is None
    )

    # No match without structured_comm
    assert (
        _find_duplicate_original(
            db_conn,
            "Other Supplier",
            "2023-04-01",
            "999.00",
            document_type="purchase_invoice",
        )
        is None
    )


def test_detect_duplicates_by_entity(db_conn):
    """Documents with different supplier names but same entity are duplicates."""
    # Create an entity with two aliases
    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Exemple', 'supplier')"
    )
    db_conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) "
        "VALUES (1, 'Exemple Drukwerk', 'manual')"
    )
    db_conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) "
        "VALUES (1, 'EXEMPLE DRUKWERK (XYZ-Print bv)', 'manual')"
    )

    # Insert two documents with different supplier names but same entity, date, amount
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ent_dup_a",
            "comp_ea",
            "purchase_invoice",
            "Exemple Drukwerk",
            "F-2023-0417",
            "2023-03-14",
            "316.00",
            "66.36",
            "382.36",
            "EUR",
            "a.pdf",
            1,
        ),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ent_dup_b",
            "comp_eb",
            "purchase_invoice",
            "EXEMPLE DRUKWERK (XYZ-Print bv)",
            "F-2023-0417",
            "2023-03-14",
            "316.00",
            "66.36",
            "382.36",
            "EUR",
            "b.pdf",
            1,
        ),
    )
    db_conn.commit()

    result = detect_duplicates(db_conn)
    assert result.duplicates_marked == 1

    doc_b = get_document(db_conn, "ent_dup_b")
    assert doc_b.duplicate_of == "ent_dup_a"

    doc_a = get_document(db_conn, "ent_dup_a")
    assert doc_a.duplicate_of is None


def test_find_duplicate_by_entity(db_conn):
    """_find_duplicate_original catches entity-based matches across supplier name variations."""
    from komptine.documents import _find_duplicate_original

    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Exemple', 'supplier')"
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "existing_ent",
            "comp_ent",
            "purchase_invoice",
            "Exemple Drukwerk",
            "F-2023-0417",
            "2023-03-14",
            "316.00",
            "66.36",
            "382.36",
            "EUR",
            "a.pdf",
            1,
        ),
    )
    db_conn.commit()

    # Different supplier name, same entity — should match
    dup = _find_duplicate_original(
        db_conn,
        "EXEMPLE (XYZ-Print)",
        "2023-03-14",
        "382.36",
        entity_id=1,
        document_type="purchase_invoice",
    )
    assert dup == "existing_ent"

    # Without entity_id, different supplier name — no match
    dup2 = _find_duplicate_original(
        db_conn,
        "EXEMPLE (XYZ-Print)",
        "2023-03-14",
        "382.36",
        document_type="purchase_invoice",
    )
    assert dup2 is None


# --- File link dedup tests ---


def _insert_doc_with_file_key(conn, doc_id, supplier, file_key, duplicate_of=None):
    """Insert a minimal document with a file_key for testing dedup."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, file_key, duplicate_of) "
        "VALUES (?, ?, 'purchase_invoice', ?, 'INV-1', '2023-01-15', "
        "'100.00', '21.00', '121.00', 'EUR', 'invoice.pdf', ?, ?)",
        (doc_id, doc_id, supplier, file_key, duplicate_of),
    )


def test_dedup_file_links_moves_to_original(db_conn):
    """File link should move from duplicate to original document."""
    _insert_doc_with_file_key(db_conn, "orig_hash", "Supplier A", "file_abc")
    _insert_doc_with_file_key(
        db_conn, "dupe_hash", "Supplier A", "file_abc", duplicate_of="orig_hash"
    )
    db_conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES ('file_abc', 'invoice.pdf', 'application/pdf', 1000, 'dupe_hash')"
    )
    db_conn.commit()

    result = dedup_file_links(db_conn)
    assert result.cleared == 1
    assert result.reassigned == 1

    orig = get_document(db_conn, "orig_hash")
    dupe = get_document(db_conn, "dupe_hash")
    assert orig.file_key == "file_abc"
    assert dupe.file_key == ""

    file_row = db_conn.execute(
        "SELECT document_id FROM document_files WHERE id = 'file_abc'"
    ).fetchone()
    assert file_row["document_id"] == "orig_hash"


def test_dedup_file_links_no_dupes_noop(db_conn):
    """No changes when file links are already clean."""
    _insert_doc_with_file_key(db_conn, "only_hash", "Supplier A", "file_xyz")
    db_conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES ('file_xyz', 'invoice.pdf', 'application/pdf', 1000, 'only_hash')"
    )
    db_conn.commit()

    result = dedup_file_links(db_conn)
    assert result.cleared == 0
    assert result.reassigned == 0


def test_dedup_file_links_prefers_non_void(db_conn):
    """Among shared file_key holders, prefer non-void over void."""
    _insert_doc_with_file_key(db_conn, "void_hash", "Supplier A", "file_v")
    _insert_doc_with_file_key(db_conn, "live_hash", "Supplier A", "file_v")
    db_conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'void_hash'")
    db_conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES ('file_v', 'invoice.pdf', 'application/pdf', 1000, 'void_hash')"
    )
    db_conn.commit()

    result = dedup_file_links(db_conn)
    assert result.cleared == 1

    live = get_document(db_conn, "live_hash")
    assert live.file_key == "file_v"


# --- Batch link_files tests ---


def _insert_doc_no_file(conn, doc_id, source_file, duplicate_of=None):
    """Insert a minimal document without a file_key."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, currency, source_file, duplicate_of) "
        "VALUES (?, ?, 'purchase_invoice', 'Supplier A', 'INV-1', '2023-01-15', "
        "'100.00', '21.00', '121.00', 'EUR', ?, ?)",
        (doc_id, doc_id, source_file, duplicate_of),
    )


def _insert_orphan_file(conn, file_id, filename):
    """Insert an unlinked file."""
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size) "
        "VALUES (?, ?, 'application/pdf', 1000)",
        (file_id, filename),
    )


def test_link_files_hash_match(db_conn):
    """link_files matches by content hash (document_files.id = documents.id)."""
    _insert_doc_no_file(db_conn, "abc123hash", "invoice.pdf")
    _insert_orphan_file(db_conn, "abc123hash", "totally_different_name.pdf")
    db_conn.commit()

    result = link_files(db_conn)
    assert result.linked == 1
    assert result.no_match == 0

    doc = get_document(db_conn, "abc123hash")
    assert doc.file_key == "abc123hash"


def test_link_files_no_match_when_hashes_differ(db_conn):
    """link_files does NOT match by filename — different hashes means no link."""
    _insert_doc_no_file(db_conn, "doc_hash_1", "invoice.pdf")
    _insert_orphan_file(db_conn, "file_hash_2", "invoice.pdf")
    db_conn.commit()

    result = link_files(db_conn)
    assert result.linked == 0
    assert result.no_match == 1

    doc = get_document(db_conn, "doc_hash_1")
    assert doc.file_key == ""


def test_link_files_skips_duplicates(db_conn):
    """Duplicate documents should not get files linked."""
    _insert_doc_no_file(db_conn, "hash_orig", "invoice.pdf")
    _insert_doc_no_file(db_conn, "hash_dupe", "invoice.pdf", duplicate_of="hash_orig")
    _insert_orphan_file(db_conn, "hash_orig", "invoice.pdf")
    _insert_orphan_file(db_conn, "hash_dupe", "invoice.pdf")
    db_conn.commit()

    result = link_files(db_conn)
    assert result.linked == 1

    orig = get_document(db_conn, "hash_orig")
    dupe = get_document(db_conn, "hash_dupe")
    assert orig.file_key == "hash_orig"
    assert dupe.file_key == ""


def test_link_files_noop_when_all_linked(db_conn):
    _insert_doc_with_file_key(db_conn, "doc5", "Supplier A", "file5")
    db_conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES ('file5', 'invoice.pdf', 'application/pdf', 1000, 'doc5')"
    )
    db_conn.commit()

    result = link_files(db_conn)
    assert result.linked == 0


# --- entity_id exposure ---


def test_get_document_includes_entity_id(db_conn):
    """get_document returns entity_id when set on the document."""
    db_conn.execute("INSERT INTO entities (id, name, entity_type) VALUES (1, 'TestCo', 'supplier')")
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_ent",
            "he",
            "purchase_invoice",
            "TestCo",
            "INV-E1",
            "2025-06-01",
            "100",
            "21",
            "121",
            "test.csv",
            1,
        ),
    )
    db_conn.commit()

    doc = get_document(db_conn, "doc_ent")
    assert doc is not None
    assert doc.entity_id == 1


def test_get_document_entity_id_none_when_unlinked(db_conn):
    """get_document returns entity_id=None for unlinked documents."""
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_no_ent",
            "hn",
            "purchase_invoice",
            "Nobody",
            "INV-N1",
            "2025-06-01",
            "50",
            "10",
            "60",
            "test.csv",
        ),
    )
    db_conn.commit()

    doc = get_document(db_conn, "doc_no_ent")
    assert doc is not None
    assert doc.entity_id is None


def test_list_documents_includes_entity_id(db_conn):
    """list_documents returns entity_id for each document."""
    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (1, 'SupplierX', 'supplier')"
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_l1",
            "h1",
            "purchase_invoice",
            "SupplierX",
            "INV-L1",
            "2025-06-01",
            "200",
            "42",
            "242",
            "test.csv",
            1,
        ),
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_l2",
            "h2",
            "purchase_invoice",
            "UnknownCo",
            "INV-L2",
            "2025-06-02",
            "100",
            "21",
            "121",
            "test.csv",
        ),
    )
    db_conn.commit()

    docs = list_documents(db_conn)
    assert len(docs) == 2
    linked = next(d for d in docs if d.id == "doc_l1")
    unlinked = next(d for d in docs if d.id == "doc_l2")
    assert linked.entity_id == 1
    assert unlinked.entity_id is None


# --- dedup_void ---


def test_dedup_void_voids_newer_duplicates(db_conn):
    """dedup_void keeps the oldest and voids newer docs in each group."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "dup_hash_001122334455667788990011",
        "Filename": "invoice_001_v2.pdf",
    }
    row3 = {
        **SAMPLE_PURCHASE,
        "file_hash": "dup_hash_aabbccddeeff001122334455",
        "Filename": "invoice_001_v3.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2, row3])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, row2, row3])
    import_documents_csv(db_conn, csv_path)

    result = dedup_void(db_conn, username="test-user")
    assert result.voided == 2

    original = get_document(db_conn, SAMPLE_PURCHASE["file_hash"])
    assert original.is_void is False

    dup1 = get_document(db_conn, row2["file_hash"])
    assert dup1.is_void is True
    assert dup1.duplicate_of == SAMPLE_PURCHASE["file_hash"]

    dup2 = get_document(db_conn, row3["file_hash"])
    assert dup2.is_void is True
    assert dup2.duplicate_of == SAMPLE_PURCHASE["file_hash"]


def test_dedup_void_idempotent(db_conn):
    """Running dedup_void twice does not re-void already voided docs."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "dup_hash_idempotent_aabb001122",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, row2])
    import_documents_csv(db_conn, csv_path)

    result1 = dedup_void(db_conn, username="test-user")
    assert result1.voided == 1

    result2 = dedup_void(db_conn, username="test-user")
    assert result2.voided == 0


def test_dedup_void_no_duplicates(db_conn):
    """dedup_void with no duplicate groups voids nothing."""
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, SAMPLE_CREDIT_NOTE])
    import_documents_csv(db_conn, csv_path)

    result = dedup_void(db_conn, username="test-user")
    assert result.voided == 0


def test_dedup_void_dry_run(db_conn):
    """dry_run reports what would be voided without changing anything."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "dup_hash_dryrun_aabb0011223344",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, row2])
    import_documents_csv(db_conn, csv_path)

    result = dedup_void(db_conn, dry_run=True, username="test-user")
    assert result.voided == 1
    assert len(result.details) == 1
    assert result.details[0]["id"] == row2["file_hash"]

    doc = get_document(db_conn, row2["file_hash"])
    assert doc.is_void is False


def test_void_canonical_rehabilitates_dedup_voided_duplicate(db_conn):
    """When the canonical doc is voided, its dedup-voided duplicate is un-voided."""
    row2 = {
        **SAMPLE_PURCHASE,
        "file_hash": "dup_hash_rehab_aabb0011223344",
        "Filename": "invoice_001_v2.pdf",
    }
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE, row2])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE, row2])
    import_documents_csv(db_conn, csv_path)

    dedup_void(db_conn, username="test-user")
    dup = get_document(db_conn, row2["file_hash"])
    assert dup.is_void is True
    assert dup.duplicate_of == SAMPLE_PURCHASE["file_hash"]

    void_document(
        db_conn, SAMPLE_PURCHASE["file_hash"], reason="wrong invoice", username="test-user"
    )

    dup = get_document(db_conn, row2["file_hash"])
    assert dup.is_void is False
    assert dup.duplicate_of is None


# ---------------------------------------------------------------------------
# Unparsed files & skip_parse
# ---------------------------------------------------------------------------

from komptine.documents import (  # noqa: E402
    count_parse_attempts,
    count_pdf_pages,
    create_document_file,
    get_document_file,
    list_unparsed_files,
    set_file_notes,
    set_skip_parse,
)


def _insert_file(conn, file_id="f1", filename="test.pdf", size=1024):
    """Helper to insert a bare document_files row."""
    create_document_file(conn, file_id, filename, "application/pdf", size)


def test_list_unparsed_files_basic(db_conn):
    """Unparsed files appear when no linked document, with attempt count."""
    _insert_file(db_conn, "f1", "invoice1.pdf", 5000)
    _insert_file(db_conn, "f2", "invoice2.pdf", 3000)
    result = list_unparsed_files(db_conn)
    assert len(result) == 2
    assert result[0]["id"] == "f1"
    assert result[0]["parse_attempt_count"] == 0
    assert result[1]["id"] == "f2"
    assert result[1]["parse_attempt_count"] == 0


def test_list_unparsed_files_sorted_by_size_desc(db_conn):
    """Unparsed files are sorted by file_size descending."""
    _insert_file(db_conn, "small", "small.pdf", 100)
    _insert_file(db_conn, "big", "big.pdf", 999999)
    result = list_unparsed_files(db_conn)
    assert result[0]["id"] == "big"
    assert result[1]["id"] == "small"


def test_list_unparsed_includes_failed_parse_with_count(db_conn):
    """Files with parse attempts but no document still appear, with count."""
    _insert_file(db_conn, "f1")
    db_conn.execute(
        "INSERT INTO document_parse_attempts (file_hash, source) VALUES (?, ?)",
        ("f1", "parse"),
    )
    db_conn.commit()
    result = list_unparsed_files(db_conn)
    assert len(result) == 1
    assert result[0]["id"] == "f1"
    assert result[0]["parse_attempt_count"] == 1


def test_list_unparsed_excludes_linked(db_conn):
    """Files linked to a document (document_id set) are excluded."""
    file_hash = SAMPLE_PURCHASE["file_hash"]
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    # After import, document_files.document_id is set
    df = get_document_file(db_conn, file_hash)
    assert df.document_id is not None
    assert list_unparsed_files(db_conn) == []


def test_list_unparsed_includes_skipped_only_for_the_review_queues(db_conn):
    """A skip_parse file is never to be read: left out, except on the queues that unmark it."""
    _insert_file(db_conn, "f1")
    set_skip_parse(db_conn, "f1", True)
    assert list_unparsed_files(db_conn) == []  # what komptine doctor counts as still to read
    result = list_unparsed_files(db_conn, include_skipped=True)  # shown dimmed in the UI
    assert len(result) == 1
    assert result[0]["skip_parse"] is True


def test_count_parse_attempts(db_conn):
    """count_parse_attempts returns correct count."""
    _insert_file(db_conn, "f1")
    assert count_parse_attempts(db_conn, "f1") == 0
    db_conn.execute(
        "INSERT INTO document_parse_attempts (file_hash, source) VALUES (?, ?)",
        ("f1", "parse"),
    )
    db_conn.commit()
    assert count_parse_attempts(db_conn, "f1") == 1
    db_conn.execute(
        "INSERT INTO document_parse_attempts (file_hash, source) VALUES (?, ?)",
        ("f1", "parse"),
    )
    db_conn.commit()
    assert count_parse_attempts(db_conn, "f1") == 2


def test_set_skip_parse_toggle(db_conn):
    """skip_parse can be toggled on and off."""
    _insert_file(db_conn, "f1")
    df = get_document_file(db_conn, "f1")
    assert df.skip_parse is False

    set_skip_parse(db_conn, "f1", True)
    df = get_document_file(db_conn, "f1")
    assert df.skip_parse is True

    set_skip_parse(db_conn, "f1", False)
    df = get_document_file(db_conn, "f1")
    assert df.skip_parse is False


def test_create_document_file_with_page_count(db_conn):
    """page_count is stored and retrieved."""
    create_document_file(db_conn, "f1", "doc.pdf", "application/pdf", 2048, page_count=5)
    df = get_document_file(db_conn, "f1")
    assert df.page_count == 5


def test_count_pdf_pages_non_pdf():
    """Non-PDF data returns None."""
    assert count_pdf_pages(b"not a pdf") is None


def test_count_pdf_pages_valid():
    """A minimal valid PDF returns the correct page count."""
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    assert count_pdf_pages(buf.getvalue()) == 2


def test_set_file_notes(db_conn):
    """Notes can be set and cleared on a document file."""
    _insert_file(db_conn, "f1")
    df = get_document_file(db_conn, "f1")
    assert df.notes is None

    set_file_notes(db_conn, "f1", "check with supplier")
    df = get_document_file(db_conn, "f1")
    assert df.notes == "check with supplier"

    set_file_notes(db_conn, "f1", "")
    df = get_document_file(db_conn, "f1")
    assert df.notes is None


# ---------------------------------------------------------------------------
# list_parsed_undocumented_files
# ---------------------------------------------------------------------------

from komptine.documents import list_parsed_undocumented_files  # noqa: E402


def test_list_parsed_undocumented_basic(db_conn):
    """Files with a parse attempt but no linked document appear."""
    _insert_file(db_conn, "f1", "invoice.pdf", 2000)
    db_conn.execute(
        "INSERT INTO document_parse_attempts "
        "(file_hash, source, supplier_or_customer, amount_incl_vat) "
        "VALUES (?, ?, ?, ?)",
        ("f1", "parse", "Acme Corp", "121.00"),
    )
    db_conn.commit()
    result = list_parsed_undocumented_files(db_conn)
    assert len(result) == 1
    assert result[0]["id"] == "f1"
    assert result[0]["parsed_supplier"] == "Acme Corp"
    assert result[0]["parsed_amount"] == "121.00"


def test_list_parsed_undocumented_excludes_linked(db_conn):
    """Files linked to a document are excluded."""
    file_hash = SAMPLE_PURCHASE["file_hash"]
    _register_file_hashes(db_conn, [SAMPLE_PURCHASE])
    csv_path = _write_documents_csv([SAMPLE_PURCHASE])
    import_documents_csv(db_conn, csv_path)
    # Add a parse attempt for the file
    db_conn.execute(
        "INSERT INTO document_parse_attempts (file_hash, source) VALUES (?, ?)",
        (file_hash, "parse"),
    )
    db_conn.commit()
    # File has document_id set, so should not appear
    result = list_parsed_undocumented_files(db_conn)
    assert len(result) == 0


def test_list_parsed_undocumented_excludes_unparsed(db_conn):
    """Files without parse attempts are excluded (those go to unparsed view)."""
    _insert_file(db_conn, "f1", "invoice.pdf", 2000)
    result = list_parsed_undocumented_files(db_conn)
    assert len(result) == 0


# --- detach_voided_predecessor (replace-voided-document path) ---


def _insert_voided_doc_with_note(db_conn, doc_id="voided-doc-1"):
    """Insert a voided document carrying a note, a file link and a dup pointer."""
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, "
        "supplier_or_customer, document_number, document_date, amount_incl_vat, "
        "amount_excl_vat, vat_amount, source_file, is_void) "
        "VALUES (?, 'ch-voided-1', 'purchase_invoice', 'Acme', 'INV-1', "
        "'2025-01-15', '121.00', '100.00', '21.00', 'inv.pdf', 1)",
        (doc_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
        "vat_amount, vat_grid_code) VALUES (?, '0.21', '100.00', '21.00', '82')",
        (doc_id,),
    )
    db_conn.execute(
        "INSERT INTO document_notes (document_id, username, comment) "
        "VALUES (?, 'system', 'duplicate of some-other-doc')",
        (doc_id,),
    )
    db_conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size) "
        "VALUES (?, 'inv.pdf', 'application/pdf', 1000)",
        (doc_id,),
    )
    db_conn.execute("UPDATE document_files SET document_id = ? WHERE id = ?", (doc_id, doc_id))
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, "
        "supplier_or_customer, document_number, document_date, amount_incl_vat, "
        "amount_excl_vat, vat_amount, source_file, duplicate_of) "
        "VALUES ('dup-pointer-1', 'ch-dup-1', 'purchase_invoice', "
        "'Acme', 'INV-1b', '2025-01-16', '121.00', '100.00', '21.00', "
        "'inv2.pdf', ?)",
        (doc_id,),
    )
    db_conn.commit()


def test_detach_voided_predecessor_clears_notes_and_references(db_conn):
    """A voided doc with a note can be replaced — FK references are cleared.

    Re-uploading a file whose document was voided must not fail with 'FOREIGN KEY
    constraint failed': document_notes rows are removed before DELETE FROM documents.
    """
    from komptine.documents import detach_voided_predecessor, restore_document_notes

    _insert_voided_doc_with_note(db_conn)

    notes = detach_voided_predecessor(db_conn, "voided-doc-1")

    assert [(n[0], n[1]) for n in notes] == [("system", "duplicate of some-other-doc")]
    row = db_conn.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE id = 'voided-doc-1'"
    ).fetchone()
    assert row["n"] == 0
    assert (
        db_conn.execute(
            "SELECT document_id FROM document_files WHERE id = 'voided-doc-1'"
        ).fetchone()["document_id"]
        is None
    )
    assert (
        db_conn.execute("SELECT duplicate_of FROM documents WHERE id = 'dup-pointer-1'").fetchone()[
            "duplicate_of"
        ]
        is None
    )

    # Re-create under the same id and restore the notes
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, "
        "supplier_or_customer, document_number, document_date, amount_incl_vat, "
        "amount_excl_vat, vat_amount, source_file) "
        "VALUES ('voided-doc-1', 'ch-voided-1', 'purchase_invoice', 'Acme', "
        "'INV-1', '2025-01-15', '121.00', '100.00', '21.00', 'inv.pdf')"
    )
    restore_document_notes(db_conn, "voided-doc-1", notes)
    db_conn.commit()
    restored = db_conn.execute(
        "SELECT username, comment FROM document_notes WHERE document_id = 'voided-doc-1'"
    ).fetchall()
    assert [(r["username"], r["comment"]) for r in restored] == [
        ("system", "duplicate of some-other-doc")
    ]


def test_detach_voided_predecessor_refuses_entry_line_references(db_conn):
    """A voided doc still referenced by journal entry lines is not deleted."""
    from komptine.documents import detach_voided_predecessor

    _insert_voided_doc_with_note(db_conn)
    # Simulate the live schema where journal_entry_lines still carries the
    # legacy document_id column (no longer in the baseline schema, but present in
    # databases rebuilt from older ones).
    db_conn.execute(
        "ALTER TABLE journal_entry_lines ADD COLUMN document_id TEXT REFERENCES documents(id)"
    )
    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) "
        "VALUES ('610000', 'Test expense', 'expense')"
    )
    db_conn.execute(
        "INSERT INTO journal_entries (journal_code, entry_date, description) "
        "VALUES ('OD', '2025-01-15', 'test')"
    )
    entry_id = db_conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    db_conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit, "
        "document_id) VALUES (?, '610000', '121.00', '0', 'voided-doc-1')",
        (entry_id,),
    )
    db_conn.commit()

    with pytest.raises(ValidationError, match="journal entry line"):
        detach_voided_predecessor(db_conn, "voided-doc-1")


# --- restoring spreadsheet-wrecked invoice numbers ----------------------------


def _mangled_doc(conn, doc_id, number, date="2023-05-23", incl="60.50"):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES (?, ?, 'purchase_invoice', 'Brico Exemple', ?, ?, '50.00', "
        "'10.50', ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", number, date, incl),
    )


def _booking_for(conn, doc_id, number):
    conn.execute(
        "INSERT INTO accountant_journal_bookings (source, year, quarter, period, booking_no, "
        "document_number, deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', 2023, 2, '2023-Q2', '23600001', ?, '10.50', ?, "
        "'document_number')",
        (number, doc_id),
    )


def test_the_true_number_is_restored_from_the_journal(db_conn):
    from komptine.documents import repair_mangled_document_numbers
    from komptine.utils import compute_composite_hash

    _mangled_doc(db_conn, "d1", "2.02E+13")
    _booking_for(db_conn, "d1", "20230000000001")
    db_conn.commit()

    found = repair_mangled_document_numbers(db_conn, dry_run=False, username="tester")

    assert [f["recovered"] for f in found] == ["20230000000001"]
    row = db_conn.execute(
        "SELECT document_number, document_date, composite_hash FROM documents WHERE id='d1'"
    ).fetchone()
    assert row["document_number"] == "20230000000001"
    # The dedup identity follows the repaired number, so a clean re-import of
    # the same invoice still hits composite dedup.
    assert row["composite_hash"] == compute_composite_hash(
        "Brico Exemple", "20230000000001", row["document_date"]
    )


def test_a_candidate_of_the_wrong_magnitude_is_refused(db_conn):
    """2021000000001 renders 2.02E+12, not the stored 2.02E+13 — not this number.

    This is the whole safety of the repair: everything else about that booking
    can match and it still cannot be the document's number.
    """
    from komptine.documents import repair_mangled_document_numbers

    _mangled_doc(db_conn, "d1", "2.02E+13")
    _booking_for(db_conn, "d1", "2021000000001")
    db_conn.commit()

    found = repair_mangled_document_numbers(db_conn, dry_run=False, username="tester")

    assert [f["recovered"] for f in found] == [None]
    row = db_conn.execute("SELECT document_number FROM documents WHERE id='d1'").fetchone()
    assert row["document_number"] == "2.02E+13"  # untouched


def test_the_dry_run_writes_nothing(db_conn):
    from komptine.documents import repair_mangled_document_numbers

    _mangled_doc(db_conn, "d1", "2.02E+13")
    _booking_for(db_conn, "d1", "20230000000001")
    db_conn.commit()

    repair_mangled_document_numbers(db_conn, dry_run=True)

    row = db_conn.execute("SELECT document_number FROM documents WHERE id='d1'").fetchone()
    assert row["document_number"] == "2.02E+13"


def test_the_repair_is_audited(db_conn):
    from komptine.documents import repair_mangled_document_numbers

    _mangled_doc(db_conn, "d1", "2.02E+13")
    _booking_for(db_conn, "d1", "20230000000001")
    db_conn.commit()

    repair_mangled_document_numbers(db_conn, dry_run=False, username="tester")

    row = db_conn.execute(
        "SELECT username, action, changes FROM audit_log WHERE entity_id='d1'"
    ).fetchone()
    assert row["username"] == "tester"
    assert "20230000000001" in row["changes"]


# --- Internal (self-issued, file-less) documents ---


def _ticket_lines(base="41.32", vat="8.68", grid="03"):
    from komptine.documents import DocumentVatLine

    return [DocumentVatLine(Decimal("0.21"), Decimal(base), Decimal(vat), grid)]


def test_create_internal_document_derives_headline(db_conn):
    from komptine.documents import create_internal_document

    db_conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (9, 'Billetterie Exemple', 'supplier')"
    )
    doc_id = create_internal_document(
        db_conn,
        document_type="sale_invoice",
        supplier_or_customer="Participant",
        document_number="TICKET-1",
        document_date="2019-05-18",
        vat_lines=_ticket_lines(),
        description="Event ticket, no incoming pièce",
        source_tag="event-ticket",
        entity_id=9,
    )
    doc = get_document(db_conn, doc_id)
    assert doc is not None
    assert doc.amount_incl_vat == Decimal("50.00")
    assert doc.amount_excl_vat == Decimal("41.32")
    assert doc.vat_amount == Decimal("8.68")

    row = db_conn.execute(
        "SELECT file_key, source_file, entity_id FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    assert row["file_key"] == ""
    assert row["source_file"] == "internal:event-ticket"
    assert row["entity_id"] == 9

    lines = get_document_vat_lines(db_conn, doc_id)
    assert len(lines) == 1
    assert lines[0].vat_grid_code == "03"


def test_create_internal_document_is_deterministic_and_dedups(db_conn):
    from komptine.documents import create_internal_document

    kwargs = dict(
        document_type="sale_invoice",
        supplier_or_customer="Participant",
        document_number="TICKET-1",
        document_date="2019-05-18",
        vat_lines=_ticket_lines(),
        description="Event ticket",
        source_tag="event-ticket",
    )
    create_internal_document(db_conn, **kwargs)
    with pytest.raises(ValidationError, match="already exists"):
        create_internal_document(db_conn, **kwargs)


def test_an_internal_sale_is_no_duplicate_of_a_purchase_with_the_same_key(db_conn):
    """A supplier's invoice may carry the number and date of the company's own sale."""
    from komptine.documents import create_internal_document
    from komptine.utils import compute_composite_hash

    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES ('p1', ?, 'purchase_invoice', 'Participant', 'TICKET-1', "
        "'2019-05-18', '100.00', '21.00', '121.00', 'f.pdf')",
        (compute_composite_hash("Participant", "TICKET-1", "2019-05-18"),),
    )
    doc_id = create_internal_document(
        db_conn,
        document_type="sale_invoice",
        supplier_or_customer="Participant",
        document_number="TICKET-1",
        document_date="2019-05-18",
        vat_lines=_ticket_lines(),
        description="Event ticket",
        source_tag="event-ticket",
    )
    kinds = {r[0] for r in db_conn.execute("SELECT document_type FROM documents")}
    assert doc_id and kinds == {"purchase_invoice", "sale_invoice"}


def test_internal_documents_of_two_types_with_one_key_are_two_documents(db_conn):
    """A ticket sold and a purchase recorded from the same source, party, number, date and
    amount: two documents, two ids. The same one twice is still refused."""
    from dataclasses import replace

    from komptine.documents import create_internal_document

    kwargs = dict(
        supplier_or_customer="Participant",
        document_number="TICKET-1",
        document_date="2019-05-18",
        description="Event ticket",
        source_tag="event-ticket",
    )
    bought = [replace(line, vat_grid_code="82") for line in _ticket_lines()]
    sale = create_internal_document(
        db_conn, document_type="sale_invoice", vat_lines=_ticket_lines(), **kwargs
    )
    purchase = create_internal_document(
        db_conn, document_type="purchase_invoice", vat_lines=bought, **kwargs
    )
    assert sale != purchase
    kinds = dict(db_conn.execute("SELECT id, document_type FROM documents").fetchall())
    assert kinds == {sale: "sale_invoice", purchase: "purchase_invoice"}
    with pytest.raises(ValidationError, match="already exists"):
        create_internal_document(
            db_conn, document_type="purchase_invoice", vat_lines=bought, **kwargs
        )


def test_create_internal_document_requires_description(db_conn):
    from komptine.documents import create_internal_document

    with pytest.raises(ValidationError, match="description is required"):
        create_internal_document(
            db_conn,
            document_type="sale_invoice",
            supplier_or_customer="Participant",
            document_number="TICKET-1",
            document_date="2019-05-18",
            vat_lines=_ticket_lines(),
            description="  ",
            source_tag="event-ticket",
        )


def test_create_internal_document_rejects_missing_grid(db_conn):
    from komptine.documents import DocumentVatLine, create_internal_document

    with pytest.raises(ValidationError, match="missing vat_grid_code"):
        create_internal_document(
            db_conn,
            document_type="sale_invoice",
            supplier_or_customer="Participant",
            document_number="TICKET-1",
            document_date="2019-05-18",
            vat_lines=[DocumentVatLine(Decimal("0.21"), Decimal("41.32"), Decimal("8.68"), None)],
            description="Event ticket",
            source_tag="event-ticket",
        )


def test_create_internal_document_rejects_purchase_grid_on_sale(db_conn):
    from komptine.documents import create_internal_document

    with pytest.raises(ValidationError):
        create_internal_document(
            db_conn,
            document_type="sale_invoice",
            supplier_or_customer="Participant",
            document_number="TICKET-1",
            document_date="2019-05-18",
            vat_lines=_ticket_lines(grid="82"),
            description="Event ticket",
            source_tag="event-ticket",
        )


def test_create_internal_document_rejects_unknown_entity(db_conn):
    from komptine.documents import create_internal_document

    with pytest.raises(ValidationError, match="does not match any entity"):
        create_internal_document(
            db_conn,
            document_type="sale_invoice",
            supplier_or_customer="Participant",
            document_number="TICKET-1",
            document_date="2019-05-18",
            vat_lines=_ticket_lines(),
            description="Event ticket",
            source_tag="event-ticket",
            entity_id=404,
        )
