"""The VAT of an invoice dated before the books is counted in the books (issue #64).

The books count their years from the exercise of their first entry. An invoice dated
before that day and paid inside it used to put its VAT in 411 while no year of the
books held it in its result: every balance sheet was out by that VAT. It is now counted
on the date of the entry that pays it, with the cost it is taken off; the VAT return
and the deduction rules still read the invoice's own date.
"""

from __future__ import annotations

import contextlib
from decimal import Decimal

import pytest

from komptine.accounts import add_account, set_vat_deductibility
from komptine.audit import _check_balance_sheet_equation, _check_ledger_trial_balance_consistency
from komptine.company import set_company
from komptine.exceptions import ValidationError
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    payment_document_hold,
    vat_books_start,
    vat_expansion_atoms,
)
from komptine.reports import balance_sheet, profit_and_loss
from komptine.vat import compute_vat_return
from komptine.year_close import close_year, year_lock


def _chart(conn) -> None:
    for code, label, kind in (
        ("411", "VAT to recover", "asset"),
        ("451", "VAT due", "liability"),
        ("550", "Bank", "asset"),
        ("613", "Fees", "expense"),
        ("1109", "Contribution", "equity"),
    ):
        with contextlib.suppress(Exception):
            add_account(conn, code, label, kind)


def _entry(conn, day: str, debit: str, credit: str, amount: str) -> int:
    value = Decimal(amount)
    return create_journal_entry(
        conn,
        day,
        "OD",
        "Opening",
        [
            JournalEntryLine(debit, value, Decimal("0")),
            JournalEntryLine(credit, Decimal("0"), value),
        ],
    )


def _paid_invoice(conn, doc_id: str, invoice_day: str, pay_day: str, base: str, vat: str) -> int:
    """A purchase invoice, its payment booked gross on 613 and matched: the bank tx id."""
    total = Decimal(base) + Decimal(vat)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES (?, ?, 'purchase_invoice', 'Supplier', ?, ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", f"N-{doc_id}", invoice_day, base, vat, str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '0.21', ?, ?, '82')",
        (doc_id, base, vat),
    )
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Supplier', ?, 'b', '550')",
        (pay_day, pay_day, str(-total), f"ref_{doc_id}"),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        conn,
        pay_day,
        "FIN",
        f"Supplier {doc_id}",
        [
            JournalEntryLine("613", total, Decimal("0")),
            JournalEntryLine("550", Decimal("0"), total),
        ],
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, str(total)),
    )
    return tx_id


def _books_with_a_december_invoice(conn) -> int:
    """The issue's example: books from 1 January 2025, a December invoice paid on 10 January."""
    _chart(conn)
    _entry(conn, "2025-01-01", "550", "1109", "10000")
    tx_id = _paid_invoice(conn, "dec", "2024-12-17", "2025-01-10", "1000", "210")
    conn.commit()
    return tx_id


def _row(rows, code):
    return next((r for r in rows if r.account_code == code), None)


def test_the_balance_sheet_balances_and_the_first_year_bears_the_cost(db_conn):
    _books_with_a_december_invoice(db_conn)

    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity == Decimal("9000.00")
    assert _row(bs.assets, "411").balance == Decimal("210.00")
    # One result, the first year's: no result of a year before the books.
    result = _row(bs.liabilities_equity, "141")
    assert [s.balance for s in result.subrows] == [Decimal("-1000.00")]
    assert "2025" in str(result.subrows[0].account_label)
    assert profit_and_loss(db_conn, "2025-01-01", "2025-12-31").result_before_tax == Decimal(
        "-1000.00"
    )
    assert profit_and_loss(db_conn, "2024-01-01", "2024-12-31").result_before_tax == 0
    assert _check_balance_sheet_equation(db_conn).passed
    assert _check_ledger_trial_balance_consistency(db_conn).passed


def test_the_vat_is_counted_on_the_day_of_the_payment(db_conn):
    _books_with_a_december_invoice(db_conn)

    assert vat_books_start(db_conn) == "2025-01-01"
    [atom] = vat_expansion_atoms(db_conn)
    assert atom.recognition_date == "2025-01-10"
    # Before the payment, neither the cost nor its VAT is in the books.
    early = balance_sheet(db_conn, "2025-01-05")
    assert early.total_assets == early.total_liabilities_equity == Decimal("10000.00")
    assert _row(early.assets, "411") is None


def test_before_the_books_follows_the_closing_date(db_conn):
    """Closing on 30 June, books from 1 July 2025: June's invoice is of the exercise before."""
    set_company(db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10")
    _chart(db_conn)
    _entry(db_conn, "2025-07-01", "550", "1109", "10000")
    _paid_invoice(db_conn, "june", "2025-06-20", "2025-07-10", "1000", "210")
    _paid_invoice(db_conn, "july", "2025-07-03", "2025-08-05", "100", "21")
    db_conn.commit()

    assert vat_books_start(db_conn) == "2025-07-01"
    dates = {a.document_id: a.recognition_date for a in vat_expansion_atoms(db_conn)}
    assert dates == {"june": "2025-07-10", "july": "2025-07-03"}
    bs = balance_sheet(db_conn, "2026-06-30")
    assert bs.total_assets == bs.total_liabilities_equity == Decimal("8900.00")


def test_the_vat_return_keeps_the_invoice_quarter(db_conn):
    _books_with_a_december_invoice(db_conn)

    assert compute_vat_return(db_conn, 2024, 4).grids["59"] == Decimal("210.00")
    assert compute_vat_return(db_conn, 2025, 1).grids["59"] == 0


def test_the_deduction_is_read_on_the_invoice_date(db_conn):
    _books_with_a_december_invoice(db_conn)
    set_vat_deductibility(
        db_conn,
        "613",
        Decimal("0.5"),
        effective_from="2025-01-01",
        basis="Half of these fees serve the directors privately from 2025",
        username="test",
    )
    _paid_invoice(db_conn, "feb", "2025-02-03", "2025-02-10", "100", "21")
    db_conn.commit()

    # The December invoice keeps the rule of its own date; February's takes the new one.
    by_doc = {a.document_id: a.deductible_vat for a in vat_expansion_atoms(db_conn)}
    assert by_doc == {"dec": Decimal("210.00"), "feb": Decimal("10.50")}
    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    assert _row(bs.assets, "411").balance == Decimal("220.50")


def test_an_invoice_of_the_books_keeps_its_own_date(db_conn):
    _books_with_a_december_invoice(db_conn)
    _paid_invoice(db_conn, "late", "2025-12-20", "2026-01-15", "100", "21")
    db_conn.commit()

    dates = {a.document_id: a.recognition_date for a in vat_expansion_atoms(db_conn)}
    assert dates["late"] == "2025-12-20"
    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


def test_a_payment_in_a_later_year_carries_the_vat_into_that_year(db_conn):
    _chart(db_conn)
    _entry(db_conn, "2025-01-01", "550", "1109", "10000")
    _paid_invoice(db_conn, "old", "2024-11-05", "2026-03-02", "1000", "210")
    db_conn.commit()

    bs_2025 = balance_sheet(db_conn, "2025-12-31")
    assert bs_2025.total_assets == bs_2025.total_liabilities_equity == Decimal("10000.00")
    assert _row(bs_2025.assets, "411") is None
    bs_2026 = balance_sheet(db_conn, "2026-12-31")
    assert bs_2026.total_assets == bs_2026.total_liabilities_equity == Decimal("9000.00")
    assert profit_and_loss(db_conn, "2026-01-01", "2026-12-31").result_before_tax == Decimal(
        "-1000.00"
    )


def test_an_earlier_entry_gives_the_invoice_its_own_date_back(db_conn):
    _books_with_a_december_invoice(db_conn)
    _entry(db_conn, "2024-12-01", "550", "1109", "500")
    db_conn.commit()

    assert vat_books_start(db_conn) == "2024-01-01"
    [atom] = vat_expansion_atoms(db_conn)
    assert atom.recognition_date == "2024-12-17"
    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity == Decimal("9500.00")


def test_the_first_year_closes_and_an_earlier_entry_may_not_move_it(db_conn):
    _books_with_a_december_invoice(db_conn)
    close_year(db_conn, 2025, closed_by="test", force_warnings=True)
    db_conn.commit()

    # Booking before the books would give the invoice its own date back, and take its
    # VAT out of the closed year.
    with pytest.raises(ValidationError, match="closed year 2025"):
        _entry(db_conn, "2024-12-01", "550", "1109", "500")


def test_a_locked_year_before_the_books_holds_no_payment(db_conn):
    tx_id = _books_with_a_december_invoice(db_conn)
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2024, '2025-02-01', '{}', '{}', "
        "'[]', '{}')"
    )
    db_conn.commit()

    assert year_lock(db_conn, 2024)
    # The invoice's VAT is counted in 2025, with its payment: 2024 reads nothing of it.
    assert payment_document_hold(db_conn, tx_id, "2025-01-10") is None
