"""A closed year's invoice holds the entry of the payment it is matched to.

An invoice's VAT is recognised at the invoice's date, and how much of it is deductible is
read from the account its payment is booked on. So an invoice of December paid in January
puts its VAT in December's year from an entry of January: booking that payment, booking it
on another account or unbooking it changes the earlier year, however open January's is.
These tests close the invoice's year and try each of those.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import ValidationError
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    get_journal_entry,
    payment_document_hold,
    update_journal_entry,
)
from komptine.matching import (
    MatchCandidate,
    apply_match_candidate,
    book_bank_transaction,
    bulk_rebook,
    manual_match,
)
from komptine.vat import compute_vat_return
from komptine.year_close import reopen_year

WHO = "agent"
SUPPLIER = 1


@pytest.fixture
def books(db_conn):
    """A supplier, a bank account, two accounts deductible in full and a restaurant one.

    The books open on 1 January 2024, so December's invoice is dated in a year of the
    books: one dated before them is counted with its payment (``journal.vat_books_start``).
    """
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Bank", "asset"),
        ("6110", "Maintenance", "expense"),
        ("6120", "Supplies", "expense"),
        ("6130", "Restaurant", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("1000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("1000")),
        ],
    )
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


def _december(conn):
    """The input VAT of the last quarter of 2024."""
    return compute_vat_return(conn, 2024, 4).grids["59"]


def _paid_in_january(conn, *, booked=True, day="2024-12-20", grid="82", rate="21"):
    """An invoice of 121.00 dated ``day``, matched to its payment of 10 January 2025."""
    _doc(conn, "p1", day, "121.00", grid=grid, rate=rate)
    payment = _tx(conn, "2025-01-10", "-121.00")
    manual_match(conn, payment, "p1", username=WHO)
    if booked:
        book_bank_transaction(conn, payment, "6120")
    conn.commit()
    return payment


def _entry(conn, payment):
    row = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (payment,)
    ).fetchone()
    return get_journal_entry(conn, row["id"]) if row else None


def _on(account, amount="121.00"):
    return [
        JournalEntryLine(account, Decimal(amount), Decimal("0")),
        JournalEntryLine("550", Decimal("0"), Decimal(amount)),
    ]


def _rebook(conn, payment, account, *, description=None):
    entry = _entry(conn, payment)
    update_journal_entry(
        conn,
        entry.id,
        entry.entry_date,
        entry.journal_code,
        description or entry.description,
        _on(account),
    )


def _expense_account(conn, payment):
    return next(ln.account_code for ln in _entry(conn, payment).lines if ln.account_code != "550")


def test_the_invoice_s_year_reads_its_vat_from_the_entry_of_january(books):
    payment = _paid_in_january(books)

    assert _december(books) == Decimal("21.00")
    assert payment_document_hold(books, payment, "2025-01-10") is None  # nothing closed yet
    _close(books, 2024)
    hold = payment_document_hold(books, payment, "2025-01-10")
    assert (hold.document_id, hold.day, hold.year, hold.lock) == (
        "p1",
        "2024-12-20",
        2024,
        "closed",
    )


def test_booking_the_payment_on_another_account_is_refused(books):
    payment = _paid_in_january(books)
    _close(books, 2024)

    with pytest.raises(ValidationError) as refused:
        _rebook(books, payment, "6130")

    message = str(refused.value)
    assert f"Bank transaction {payment} pays document p1, dated 2024-12-20" in message
    assert "closed year 2024" in message and "reopens year 2024 first" in message
    assert _december(books) == Decimal("21.00")
    assert _expense_account(books, payment) == "6120"


def test_an_account_deductible_at_the_same_rate_is_refused_too(books):
    """The VAT taken off the expense moves from one account of the closed year to another."""
    payment = _paid_in_january(books)
    _close(books, 2024)

    with pytest.raises(ValidationError, match="closed year 2024"):
        _rebook(books, payment, "6110")

    assert _expense_account(books, payment) == "6120"


def test_unbooking_the_payment_is_refused(books):
    payment = _paid_in_january(books)
    _close(books, 2024)
    entry = _entry(books, payment)

    with pytest.raises(ValidationError, match="reopens year 2024 first"):
        delete_journal_entry(books, entry.id, "booked by mistake", deleted_by=WHO)

    assert _december(books) == Decimal("21.00")
    assert _entry(books, payment).id == entry.id
    assert books.execute("SELECT COUNT(*) FROM entry_deletions").fetchone()[0] == 0


def test_a_bulk_rebook_stops_at_the_payment(books):
    payment = _paid_in_january(books)
    _close(books, 2024)

    with pytest.raises(ValidationError, match="closed year 2024"):
        bulk_rebook(books, "6120", "6130")

    assert _december(books) == Decimal("21.00")
    assert _expense_account(books, payment) == "6120"


def test_booking_a_payment_matched_before_the_close_is_refused(books):
    payment = _paid_in_january(books, booked=False)
    assert _december(books) == Decimal("0.00")  # not booked, not in the return
    _close(books, 2024)

    with pytest.raises(ValidationError) as refused:
        book_bank_transaction(books, payment, "6120")

    assert "booking it" in str(refused.value) and "closed year 2024" in str(refused.value)
    assert _december(books) == Decimal("0.00")
    assert _entry(books, payment) is None


def test_a_year_filed_with_the_national_bank_says_so(books):
    payment = _paid_in_january(books)
    _close(books, 2024)
    _file_with_the_bank(books, 2024)

    with pytest.raises(ValidationError, match="Withdraw the BNB filing first"):
        _rebook(books, payment, "6130")


def test_the_first_booking_completes_a_correction_of_a_filed_year(books):
    """`allow_filed_year` attaches the late invoice of a filed year; booking follows."""
    _doc(books, "p1", "2024-12-20", "121.00")
    payment = _tx(books, "2025-01-10", "-121.00")
    _close(books, 2024)
    _file_with_the_bank(books, 2024)
    manual_match(books, payment, "p1", allow_filed_year=True, username=WHO, reason="late invoice")

    book_bank_transaction(books, payment, "6120")

    assert _expense_account(books, payment) == "6120"
    with pytest.raises(ValidationError, match="Withdraw the BNB filing first"):
        _rebook(books, payment, "6130")  # booked once, the filed year holds the entry


def test_automatic_matching_leaves_the_payment_before_writing_anything(books):
    """A match rebooks the payment: the candidate is refused with the allocation unwritten."""
    _doc(books, "p1", "2024-12-20", "121.00")
    payment = _tx(books, "2025-01-10", "-242.00")
    manual_match(books, payment, "p1", username=WHO)
    book_bank_transaction(books, payment, "6120")
    _close(books, 2024)
    _doc(books, "p2", "2025-01-05", "121.00")

    with pytest.raises(ValidationError) as refused:
        apply_match_candidate(
            books, MatchCandidate(payment, "p2", Decimal("121.00"), "entity_amount")
        )

    assert (
        "journal entry is read by closed year 2024 for the VAT of document p1 (2024-12-20)"
        in str(refused.value)
    )
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1
    assert _december(books) == Decimal("21.00")


def test_the_same_lines_under_another_description_pass(books):
    payment = _paid_in_january(books)
    _close(books, 2024)

    _rebook(books, payment, "6120", description="Beta SRL, supplies of December")

    assert _entry(books, payment).description == "Beta SRL, supplies of December"
    assert _december(books) == Decimal("21.00")


def test_a_document_without_vat_holds_nothing(books):
    payment = _paid_in_january(books, grid=None, rate="0")
    _close(books, 2024)
    assert payment_document_hold(books, payment, "2025-01-10") is None

    _rebook(books, payment, "6130")

    assert _expense_account(books, payment) == "6130"


def test_an_invoice_of_the_payment_s_own_year_holds_nothing(books):
    payment = _paid_in_january(books, day="2025-01-05")
    _close(books, 2024)

    _rebook(books, payment, "6130")

    assert _expense_account(books, payment) == "6130"


def test_once_the_year_is_reopened_the_payment_is_booked_elsewhere(books):
    payment = _paid_in_january(books)
    _close(books, 2024)
    reopen_year(books, 2024, reopened_by=WHO, reason="account of a payment of January")

    _rebook(books, payment, "6130")

    assert _expense_account(books, payment) == "6130"
    assert _december(books) == Decimal("0.00")
