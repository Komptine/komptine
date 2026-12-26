"""A closed year's implied VAT stays where it is.

A movement without its invoice takes the VAT of a documented one (an implied-VAT link),
and recognises it at its own date. So what the documented movement carries reaches the
year of every movement that reads it: unlinking its document, voiding it or matching
another one to it would move that year's VAT, however open the documented movement's own
year is. These tests close the reader's year and try each of those.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.documents import dedup_void, void_document
from komptine.exceptions import ValidationError
from komptine.implied_vat import held_by_dependants, set_implied_vat
from komptine.journal import JournalEntryLine, update_journal_entry
from komptine.matching import book_bank_transaction, delete_allocation, manual_match
from komptine.vat import compute_vat_return

WHO = "agent"
SUPPLIER = 1


@pytest.fixture
def books(db_conn):
    """A supplier paid twice the same amount: in 2024 with no invoice, in 2025 with one."""
    for code, label, kind in (("550", "Bank", "asset"), ("6120", "Supplies", "expense")):
        add_account(db_conn, code, label, kind)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'supplier')")
    db_conn.commit()
    return db_conn


def _doc(conn, doc_id, day, gross, *, grid="82", rate="21"):
    gross = Decimal(gross)
    net = (gross / (1 + Decimal(rate) / 100)).quantize(Decimal("0.01"))
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) "
        "VALUES (?, ?, 'purchase_invoice', 'Beta SRL', ?, ?, ?, ?, ?, 'f.pdf', ?)",
        (doc_id, "hash-" + doc_id, doc_id.upper(), day, str(net), str(gross - net), str(gross), 1),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, ?, ?, ?, ?)",
        (doc_id, rate, str(net), str(gross - net), grid),
    )
    conn.commit()
    return doc_id


def _tx(conn, day, amount):
    cursor = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', ?, ?, ?, 'Beta SRL', ?, 'batch', '550', ?)",
        (day, day, amount, f"REF-{day}-{amount}", SUPPLIER),
    )
    conn.commit()
    return cursor.lastrowid


def _close(conn, year):
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2026-02-01T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )
    conn.commit()


def _file_with_the_bank(conn, year):
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (?, '2026-03-01T00:00:00', 'agent')",
        (year,),
    )
    conn.commit()


def _input_vat(conn, year, quarter):
    return compute_vat_return(conn, year, quarter).grids["59"]


def _linked(conn, *, gross="121.00", source_amount="-121.00"):
    """The movement of June 2024 reads its VAT from the one of March 2025, matched to p1."""
    reader = _tx(conn, "2024-06-10", source_amount)
    book_bank_transaction(conn, reader, "6120")
    _doc(conn, "p1", "2025-03-20", gross)
    source = _tx(conn, "2025-03-25", source_amount)
    manual_match(conn, source, "p1", username=WHO)
    set_implied_vat(conn, reader, source)
    conn.commit()
    return reader, source


def _allocation(conn, source, document_id="p1"):
    return conn.execute(
        "SELECT id FROM allocations WHERE bank_transaction_id = ? AND document_id = ?",
        (source, document_id),
    ).fetchone()["id"]


def test_the_reader_s_year_holds_the_vat_of_the_documented_movement(books):
    reader, source = _linked(books)

    assert _input_vat(books, 2024, 2) == Decimal("21.00")
    assert held_by_dependants(books, source) is None  # nothing closed yet
    _close(books, 2024)
    held = held_by_dependants(books, source)
    assert held.bank_tx_id == reader and held.year == 2024 and held.day == "2024-06-10"
    assert held_by_dependants(books, reader) is None  # the reader lends nothing


def test_unlinking_the_documented_movement_is_refused_while_a_closed_year_reads_it(books):
    reader, source = _linked(books)
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)

    with pytest.raises(ValidationError) as refused:
        delete_allocation(books, _allocation(books, source), username=WHO, reason="wrong invoice")

    message = str(refused.value)
    assert f"source of the implied VAT of bank transaction {reader}" in message
    assert "closed year 2024" in message and "reopens year 2024 first" in message
    assert _input_vat(books, 2024, 2) == before == Decimal("21.00")
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1
    audited = "SELECT COUNT(*) FROM audit_log WHERE action = 'allocation_delete'"
    assert books.execute(audited).fetchone()[0] == 0


def test_a_year_filed_with_the_national_bank_says_so(books):
    _reader, source = _linked(books)
    _close(books, 2024)
    _file_with_the_bank(books, 2024)

    with pytest.raises(ValidationError, match="Withdraw the BNB filing first"):
        delete_allocation(books, _allocation(books, source), username=WHO, reason="wrong invoice")


def test_unlinking_stays_possible_while_the_reader_s_year_is_open(books):
    _reader, source = _linked(books)

    delete_allocation(books, _allocation(books, source), username=WHO, reason="wrong invoice")

    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 0


def test_voiding_the_document_is_refused_while_a_closed_year_reads_it(books):
    reader, _source = _linked(books)
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)

    with pytest.raises(ValidationError) as refused:
        void_document(books, "p1", reason="entered twice", username=WHO)

    assert f"implied VAT of bank transaction {reader}" in str(refused.value)
    assert "closed year 2024" in str(refused.value)
    assert books.execute("SELECT is_void FROM documents WHERE id = 'p1'").fetchone()[0] == 0
    assert _input_vat(books, 2024, 2) == before == Decimal("21.00")


def test_a_duplicate_a_closed_year_reads_is_left_by_the_duplicate_sweep(books):
    """The copy matched to the documented movement is the newer one: the sweep would void
    it, and its payment's match with it."""
    _doc(books, "p0", "2025-03-20", "121.00")
    reader, _source = _linked(books)
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)

    for dry_run in (True, False):
        result = dedup_void(books, dry_run=dry_run, username=WHO)
        assert result.voided == 0
        (skipped,) = result.skipped
        assert skipped["id"] == "p1" and skipped["kept"] == "p0"
        assert f"implied VAT of bank transaction {reader}" in skipped["reason"]

    assert books.execute("SELECT is_void FROM documents WHERE id = 'p1'").fetchone()[0] == 0
    assert _input_vat(books, 2024, 2) == before


def test_another_document_is_not_matched_to_a_movement_a_closed_year_reads(books):
    """A movement matched for half its amount: a second invoice on it would add its VAT
    to the year of the movement that reads it."""
    reader, source = _linked(books, source_amount="-242.00")
    _doc(books, "p2", "2025-03-22", "121.00")
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)
    assert before == Decimal("21.00")

    with pytest.raises(ValidationError) as refused:
        manual_match(books, source, "p2", username=WHO)

    assert f"implied VAT of bank transaction {reader}" in str(refused.value)
    assert "matching document p2 to it" in str(refused.value)
    assert _input_vat(books, 2024, 2) == before
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1


def test_a_document_without_vat_is_held_like_any_other(books):
    """One rule, no exception. The reader is booked on two accounts, 100.00 deductible
    and 142.00 not (restaurant): the invoice's 21.00 of VAT is spread over both, 8.68
    deductible. A notice of 100.00 with no VAT would take the first line for itself and
    leave the invoice on the restaurant: 0.00 deductible in the closed year."""
    add_account(books, "6130", "Restaurant", "expense")
    reader, source = _linked(books, source_amount="-242.00")
    entry = books.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (reader,)
    ).fetchone()["id"]
    update_journal_entry(
        books,
        entry,
        "2024-06-10",
        "FIN",
        "Beta SRL",
        [
            JournalEntryLine("6120", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("6130", Decimal("142.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("242.00")),
        ],
    )
    _doc(books, "notice", "2025-03-22", "100.00", grid="TAX", rate="0")
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)
    assert before == Decimal("8.68")

    with pytest.raises(ValidationError, match=f"implied VAT of bank transaction {reader}"):
        manual_match(books, source, "notice", username=WHO)

    assert _input_vat(books, 2024, 2) == before
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1


def test_a_match_in_an_open_year_still_replaces_the_link(books):
    reader, _source = _linked(books)
    _doc(books, "p2", "2024-06-08", "121.00")

    manual_match(books, reader, "p2", username=WHO)

    assert books.execute("SELECT COUNT(*) FROM bank_transaction_implied_vat").fetchone()[0] == 0
    assert _input_vat(books, 2024, 2) == Decimal("21.00")  # its own invoice now


def test_a_supporting_document_does_not_replace_the_link_of_a_closed_year(books):
    """A document without VAT may be attached in a closed year, since it moves nothing.
    On the reader itself it would: a real match supersedes the implied link."""
    reader, source = _linked(books)
    _doc(books, "notice", "2024-06-10", "121.00", grid="TAX", rate="0")
    _close(books, 2024)
    before = _input_vat(books, 2024, 2)

    with pytest.raises(ValidationError) as refused:
        manual_match(books, reader, "notice", username=WHO, allow_closed_year=True)

    message = str(refused.value)
    assert f"Bank transaction {reader} reads its VAT from bank transaction {source}" in message
    assert "closed year 2024" in message and "reopens year 2024 first" in message
    assert _input_vat(books, 2024, 2) == before == Decimal("21.00")
    assert books.execute("SELECT COUNT(*) FROM bank_transaction_implied_vat").fetchone()[0] == 1
