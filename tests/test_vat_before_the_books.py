"""The VAT of an invoice dated before the books is counted in the books (issue #64).

The books count their years from the exercise of their first entry. An invoice dated
before that day and paid inside it used to put its VAT in 411 while no year of the
books held it in its result: every balance sheet was out by that VAT. It is now counted
on the date of the payment, with its cost; the VAT return and the deduction rules still
read the invoice's own date. A snapshot that counted it at the document's date keeps
that form in every year.
"""

from __future__ import annotations

import contextlib
import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account, set_vat_deductibility
from komptine.audit import _check_balance_sheet_equation, _check_ledger_trial_balance_consistency
from komptine.company import set_company
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    payment_document_hold,
    vat_books_start,
    vat_expansion_atoms,
)
from komptine.reports import balance_sheet, profit_and_loss
from komptine.vat import compute_vat_return
from komptine.year_close import (
    VAT_BEFORE_BOOKS_KEY,
    VAT_BEFORE_BOOKS_PAYMENT_SINCE,
    VAT_REVERSE_CHARGE_ROUNDING_KEY,
    CurrentSnapshot,
    close_year,
    create_integrity_waiver,
    current_snapshots,
    integrity_check,
    post_closed_year_correction,
    readiness_check,
    reopen_year,
    settle_vat_before_books_form,
    vat_before_books_conflicts,
    vat_before_books_form,
    vat_before_books_forms,
    vat_before_books_in_force,
    vat_before_books_unsettled,
    year_lock,
)


def _chart(conn) -> None:
    for code, label, kind in (
        ("411", "VAT to recover", "asset"),
        ("451", "VAT due", "liability"),
        ("550", "Bank", "asset"),
        ("613", "Fees", "expense"),
        ("7000", "Sales", "income"),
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


def _document(conn, doc_id, day, base, vat, *, kind="purchase_invoice", grid="82", rate="0.21"):
    total = Decimal(base) + Decimal(vat)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES (?, ?, ?, 'Alpha NV', ?, ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", kind, f"N-{doc_id}", day, base, vat, str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, ?, ?, ?, ?)",
        (doc_id, rate, base, vat, grid),
    )


def _payment(conn, doc_id, day, amount, *, account="613") -> int:
    """A bank movement of ``amount`` (negative = paid out), booked gross and matched."""
    value = abs(Decimal(amount))
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Alpha NV', ?, 'b', '550')",
        (day, day, amount, f"ref_{doc_id}_{day}"),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    bank = JournalEntryLine("550", Decimal("0"), value)
    other = JournalEntryLine(account, value, Decimal("0"))
    if Decimal(amount) > 0:
        bank = JournalEntryLine("550", value, Decimal("0"))
        other = JournalEntryLine(account, Decimal("0"), value)
    create_journal_entry(
        conn, day, "FIN", f"Alpha NV {doc_id}", [other, bank], bank_transaction_id=tx_id
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, str(value)),
    )
    return tx_id


def _paid_invoice(conn, doc_id: str, invoice_day: str, pay_day: str, base: str, vat: str) -> int:
    """A purchase invoice, its payment booked gross on 613 and matched: the bank tx id."""
    _document(conn, doc_id, invoice_day, base, vat)
    return _payment(conn, doc_id, pay_day, str(-(Decimal(base) + Decimal(vat))))


def _books_with_a_december_invoice(conn) -> int:
    """The issue's example: books from 1 January 2025, a December invoice paid on 10 January."""
    _chart(conn)
    _entry(conn, "2025-01-01", "550", "1109", "10000")
    tx_id = _paid_invoice(conn, "dec", "2024-12-17", "2025-01-10", "1000", "210")
    conn.commit()
    return tx_id


def _row(rows, code):
    return next((r for r in rows if r.account_code == code), None)


def _balanced(conn, day: str) -> Decimal:
    bs = balance_sheet(conn, day)
    assert bs.total_assets == bs.total_liabilities_equity, day
    return bs.total_assets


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
    assert _balanced(db_conn, "2025-01-05") == Decimal("10000.00")
    assert _row(balance_sheet(db_conn, "2025-01-05").assets, "411") is None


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
    assert _balanced(db_conn, "2026-06-30") == Decimal("8900.00")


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
    _balanced(db_conn, "2025-12-31")
    assert _row(balance_sheet(db_conn, "2025-12-31").assets, "411").balance == Decimal("220.50")


def test_an_invoice_of_the_books_keeps_its_own_date(db_conn):
    _books_with_a_december_invoice(db_conn)
    _paid_invoice(db_conn, "late", "2025-12-20", "2026-01-15", "100", "21")
    db_conn.commit()

    dates = {a.document_id: a.recognition_date for a in vat_expansion_atoms(db_conn)}
    assert dates["late"] == "2025-12-20"
    _balanced(db_conn, "2025-12-31")


def test_a_payment_in_a_later_year_carries_the_vat_into_that_year(db_conn):
    _chart(db_conn)
    _entry(db_conn, "2025-01-01", "550", "1109", "10000")
    _paid_invoice(db_conn, "old", "2024-11-05", "2026-03-02", "1000", "210")
    db_conn.commit()

    assert _balanced(db_conn, "2025-12-31") == Decimal("10000.00")
    assert _row(balance_sheet(db_conn, "2025-12-31").assets, "411") is None
    assert _balanced(db_conn, "2026-12-31") == Decimal("9000.00")
    first = profit_and_loss(db_conn, "2025-01-01", "2025-12-31").result_before_tax
    second = profit_and_loss(db_conn, "2026-01-01", "2026-12-31").result_before_tax
    assert (first, second) == (Decimal("0"), Decimal("-1000.00"))


def test_instalments_in_two_years_share_one_rounding(db_conn):
    """A reverse charge 35 % deductible, paid in 2024 and 2025: one decision, not two.

    Each instalment takes what it adds to the rounded running total, in the order of its
    payment: the two years add up to the invoice's 13.66, and the second payment leaves
    the first year's share as it was.
    """
    _chart(db_conn)
    set_vat_deductibility(
        db_conn,
        "613",
        Decimal("0.35"),
        effective_from="2023-01-01",
        basis="A third of these services is deductible",
        username="test",
    )
    _entry(db_conn, "2024-01-01", "550", "1109", "1000")
    _document(db_conn, "rc", "2023-12-05", "100.04", "0", grid="87", rate="0")
    _payment(db_conn, "rc", "2024-03-05", "-50.02")
    db_conn.commit()

    def total(*window):
        return sum((a.deductible_vat for a in vat_expansion_atoms(db_conn, *window)), Decimal(0))

    assert total("2024-01-01", "2024-12-31") == Decimal("-6.82")
    second = _payment(db_conn, "rc", "2025-03-05", "-50.02")
    db_conn.commit()
    first_year, second_year = total("2024-01-01", "2024-12-31"), total("2025-01-01", "2025-12-31")
    assert (first_year, second_year) == (Decimal("-6.82"), Decimal("-6.84"))
    assert total() == first_year + second_year == Decimal("-13.66")
    entry = db_conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (second,)
    ).fetchone()[0]
    assert sum(a.deductible_vat for a in vat_expansion_atoms(db_conn, entry_id=entry)) == Decimal(
        "-6.84"
    )
    _balanced(db_conn, "2024-12-31")
    _balanced(db_conn, "2025-12-31")


def test_a_later_payment_leaves_each_account_of_an_earlier_one(db_conn):
    """The first payment on two accounts: their cents stay where they were."""
    _chart(db_conn)
    add_account(db_conn, "614", "Other fees", "expense")
    set_vat_deductibility(
        db_conn,
        "613",
        Decimal("0.35"),
        effective_from="2023-01-01",
        basis="A third of these services is deductible",
        username="test",
    )
    set_vat_deductibility(
        db_conn,
        "614",
        Decimal("0.35"),
        effective_from="2023-01-01",
        basis="A third of these services is deductible",
        username="test",
    )
    _entry(db_conn, "2024-01-01", "550", "1109", "1000")
    _document(db_conn, "rc", "2023-12-05", "40.06", "0", grid="87", rate="0")
    db_conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', '2024-03-05', '2024-03-05', '-20.03', 'Alpha NV', 'split', 'b', '550')"
    )
    tx = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        db_conn,
        "2024-03-05",
        "FIN",
        "Alpha NV rc",
        [
            JournalEntryLine("613", Decimal("10.01"), Decimal("0")),
            JournalEntryLine("614", Decimal("10.02"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("20.03")),
        ],
        bank_transaction_id=tx,
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'rc', '20.03')",
        (tx,),
    )
    db_conn.commit()

    def by_account(*window):
        out: dict[str, Decimal] = {}
        for atom in vat_expansion_atoms(db_conn, *window):
            out[atom.account_code] = out.get(atom.account_code, Decimal(0)) + atom.deductible_vat
        return out

    first = by_account("2024-01-01", "2024-12-31")
    assert first == {"613": Decimal("-1.37"), "614": Decimal("-1.37")}
    _payment(db_conn, "rc", "2025-03-05", "-20.03")
    db_conn.commit()
    assert by_account("2024-01-01", "2024-12-31") == first
    whole = sum(by_account().values(), Decimal(0))
    assert whole == sum(first.values(), Decimal(0)) + sum(
        by_account("2025-01-01", "2025-12-31").values(), Decimal(0)
    )


def _reverse_charge_in_two_payments(conn, first: str, second: str) -> None:
    """A reverse charge of December 2023, 35 % deductible, paid in 2024 and in 2025."""
    _chart(conn)
    set_vat_deductibility(
        conn,
        "613",
        Decimal("0.35"),
        effective_from="2023-01-01",
        basis="A third of these services is deductible",
        username="test",
    )
    _entry(conn, "2024-01-01", "550", "1109", "1000")
    total = str(Decimal(first) + Decimal(second))
    _document(conn, "rc", "2023-12-05", total, "0", grid="87", rate="0")
    _payment(conn, "rc", "2024-03-05", f"-{first}")
    _payment(conn, "rc", "2025-03-05", f"-{second}")
    conn.commit()


@pytest.mark.parametrize(
    ("first", "second", "whole"),
    [("50.02", "50.29", "-13.70"), ("50.79", "50.66", "-13.84"), ("50.02", "50.02", "-13.66")],
)
def test_the_instalments_add_up_to_the_line_s_own_rounding(db_conn, first, second, whole):
    """A day may need two cents from its one instalment: they are all given."""
    _reverse_charge_in_two_payments(db_conn, first, second)

    def total(*window):
        return sum((a.deductible_vat for a in vat_expansion_atoms(db_conn, *window)), Decimal(0))

    assert total() == Decimal(whole)
    assert total("2024-01-01", "2024-12-31") + total("2025-01-01", "2025-12-31") == Decimal(whole)
    _balanced(db_conn, "2025-12-31")


#: A close while #106 was on ``master``: payment date, nothing recorded.
CLOSED_BY_106 = "2027-01-02T15:00:00+00:00"


def _written_at(conn, moment: str) -> None:
    """Date every allocation and entry written so far at ``moment``, as the books record it."""
    conn.execute("UPDATE allocations SET created_at = ?", (moment,))
    conn.execute("UPDATE journal_entries SET created_at = ?", (moment,))


def _split_reverse_charge(conn, deductible: str = "0.35") -> None:
    """A reverse charge of 40.06 dated before the books, paid 20.03 on 5 March 2024 over
    613 and 614."""
    _chart(conn)
    add_account(conn, "614", "Other fees", "expense")
    for account in ("613", "614"):
        set_vat_deductibility(
            conn,
            account,
            Decimal(deductible),
            effective_from="2023-01-01",
            basis="A third of these services is deductible",
            username="test",
        )
    _entry(conn, "2024-01-01", "550", "1109", "1000")
    _document(conn, "rc", "2023-12-05", "40.06", "0", grid="87", rate="0")
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', '2024-03-05', '2024-03-05', '-20.03', 'Alpha NV', 'split', 'b', '550')"
    )
    tx = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        conn,
        "2024-03-05",
        "FIN",
        "Alpha NV rc",
        [
            JournalEntryLine("613", Decimal("10.01"), Decimal("0")),
            JournalEntryLine("614", Decimal("10.02"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("20.03")),
        ],
        bank_transaction_id=tx,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'rc', '20.03')",
        (tx,),
    )


def _by_account(conn, *window) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for atom in vat_expansion_atoms(conn, *window):
        out[atom.account_code] = out.get(atom.account_code, Decimal(0)) + atom.deductible_vat
    return out


def test_a_year_closed_by_110_before_the_next_instalment_keeps_its_accounts(db_conn, monkeypatch):
    """#110 closed 2024 with its one instalment: the 2025 one, written after, moves nothing."""
    _split_reverse_charge(db_conn)
    _written_at(db_conn, "2027-01-02 16:00:00")
    db_conn.commit()
    _close_as(
        db_conn,
        monkeypatch,
        2024,
        "2027-01-02T16:10:00+00:00",
        "payment",
        recorded="payment",
        rounding="instalment",
    )
    frozen = _by_account(db_conn, "2024-01-01", "2024-12-31")
    assert frozen == {"613": Decimal("-1.37"), "614": Decimal("-1.37")}

    _payment(db_conn, "rc", "2025-03-05", "-20.03")
    db_conn.execute(
        "UPDATE allocations SET created_at = '2027-01-02 17:00:00' "
        "WHERE created_at != '2027-01-02 16:00:00'"
    )
    db_conn.commit()
    assert _by_account(db_conn, "2024-01-01", "2024-12-31") == frozen
    assert sum(_by_account(db_conn, "2024-01-01", "2025-12-31").values()) == Decimal("-5.47")
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_year_closed_by_106_keeps_its_own_rounding(db_conn, monkeypatch):
    """#106 rounded each year's instalments on their own, over 613 and 614 alike."""
    _split_reverse_charge(db_conn)
    _payment(db_conn, "rc", "2025-03-05", "-20.03")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2024, CLOSED_BY_106, "payment", rounding="year")
    assert vat_before_books_unsettled(db_conn) == [2024]  # #106 recorded nothing
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "payment"
    db_conn.commit()
    assert _form_of(db_conn, 2024) == "payment"

    forms = vat_before_books_forms(current_snapshots(db_conn))
    assert [(f["year"], f["rounding"]) for f in forms] == [(2024, "year")]
    assert _by_account(db_conn, "2024-01-01", "2024-12-31") == {
        "613": Decimal("-1.37"),
        "614": Decimal("-1.37"),
    }
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_later_year_takes_the_cent_a_year_closed_by_106_left(db_conn, monkeypatch):
    """Two instalments of 32.50 at no deduction: #106 froze 6.82 in each year, as 6.825
    rounds; the line's total is 13.65, so the year after them takes 0.01 back."""
    _chart(db_conn)
    set_vat_deductibility(
        db_conn,
        "613",
        Decimal("0"),
        effective_from="2023-01-01",
        basis="None of these services is deductible",
        username="test",
    )
    _entry(db_conn, "2024-01-01", "550", "1109", "1000")
    _document(db_conn, "rc", "2023-12-05", "97.50", "0", grid="87", rate="0")
    _payment(db_conn, "rc", "2024-03-05", "-32.50")
    _payment(db_conn, "rc", "2025-03-05", "-32.50")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2024, CLOSED_BY_106, "payment", recorded="payment")
    _close_as(db_conn, monkeypatch, 2025, CLOSED_BY_106, "payment", rounding="year")
    db_conn.execute(  # #106 recorded nothing, and closed 2025 with 2024 as it was
        "UPDATE year_snapshots SET metadata_json = json_remove(metadata_json, '$.' || ?)",
        (VAT_BEFORE_BOOKS_KEY,),
    )
    db_conn.commit()
    assert settle_vat_before_books_form(db_conn, 2025, username="test") == "payment"
    db_conn.commit()
    assert [
        (f["year"], f["rounding"]) for f in vat_before_books_forms(current_snapshots(db_conn))
    ] == [
        (2024, "year"),
        (2025, "year"),
    ]
    assert sum(_by_account(db_conn, "2025-01-01", "2025-12-31").values()) == Decimal("-6.82")
    assert integrity_check(db_conn, 2025)["is_clean"]

    _payment(db_conn, "rc", "2026-03-05", "-32.50")
    db_conn.commit()
    assert sum(_by_account(db_conn, "2025-01-01", "2025-12-31").values()) == Decimal("-6.82")
    assert sum(_by_account(db_conn, "2026-01-01", "2026-12-31").values()) == Decimal("-6.84")
    assert sum(_by_account(db_conn, "2024-01-01", "2026-12-31").values()) == Decimal("-20.48")


def test_three_split_reverse_charges_closed_by_106_are_settled_with_its_rounding(
    db_conn, monkeypatch
):
    """Three lines each paid over 613 and 614 in 2024, then in 2025: #106 froze 1.37 and
    1.37 on each, three cents from #110's rounding on each account, more than the
    integrity check lets pass. Settled, the year keeps #106's rounding and reads clean."""
    _split_reverse_charge(db_conn)
    for n in (2, 3):
        _document(db_conn, f"rc{n}", "2023-12-05", "40.06", "0", grid="87", rate="0")
        db_conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "counterparty_name, bank_ref, import_batch, account_code) VALUES "
            "('BE', '2024-03-05', '2024-03-05', '-20.03', 'Alpha NV', ?, 'b', '550')",
            (f"split{n}",),
        )
        tx = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        create_journal_entry(
            db_conn,
            "2024-03-05",
            "FIN",
            "Alpha NV rc",
            [
                JournalEntryLine("613", Decimal("10.01"), Decimal("0")),
                JournalEntryLine("614", Decimal("10.02"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("20.03")),
            ],
            bank_transaction_id=tx,
        )
        db_conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, '20.03')",
            (tx, f"rc{n}"),
        )
    for doc in ("rc", "rc2", "rc3"):
        _payment(db_conn, doc, "2025-03-05", "-20.03")
    _written_at(db_conn, "2027-01-02 14:50:00")  # all in the books when #106 closed 2024
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2024, CLOSED_BY_106, "payment", rounding="year")
    assert vat_before_books_unsettled(db_conn) == [2024]

    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "payment"
    db_conn.commit()
    assert _by_account(db_conn, "2024-01-01", "2024-12-31") == {
        "613": Decimal("-4.11"),
        "614": Decimal("-4.11"),
    }
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_settlement_rolled_back_by_its_caller_records_nothing(db_conn, monkeypatch):
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, CLOSED_BY_106, "payment")
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "payment"
    db_conn.rollback()
    assert _form_of(db_conn, 2024) is None
    audited = db_conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action = 'set_vat_before_books_form'"
    ).fetchone()[0]
    assert audited == 0


def test_a_year_closed_by_110_keeps_its_instalment_rounding(db_conn, monkeypatch):
    """#110 took the running total instalment by instalment: its closed years read so."""
    _chart(db_conn)
    add_account(db_conn, "614", "Other fees", "expense")
    for account in ("613", "614"):
        set_vat_deductibility(
            db_conn,
            account,
            Decimal("0.35"),
            effective_from="2023-01-01",
            basis="A third of these services is deductible",
            username="test",
        )
    _entry(db_conn, "2024-01-01", "550", "1109", "1000")
    _document(db_conn, "rc", "2023-12-05", "40.06", "0", grid="87", rate="0")
    db_conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', '2024-03-05', '2024-03-05', '-20.03', 'Alpha NV', 'split', 'b', '550')"
    )
    tx = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        db_conn,
        "2024-03-05",
        "FIN",
        "Alpha NV rc",
        [
            JournalEntryLine("613", Decimal("10.01"), Decimal("0")),
            JournalEntryLine("614", Decimal("10.02"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("20.03")),
        ],
        bank_transaction_id=tx,
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'rc', '20.03')",
        (tx,),
    )
    _payment(db_conn, "rc", "2025-03-05", "-20.03")
    _written_at(db_conn, "2027-01-02 16:00:00")
    db_conn.commit()
    _close_as(
        db_conn,
        monkeypatch,
        2024,
        "2027-01-02T16:10:00+00:00",
        "payment",
        recorded="payment",
        rounding="instalment",
    )

    def by_account(*window):
        out: dict[str, Decimal] = {}
        for atom in vat_expansion_atoms(db_conn, *window):
            out[atom.account_code] = out.get(atom.account_code, Decimal(0)) + atom.deductible_vat
        return out

    rounding = vat_before_books_forms(current_snapshots(db_conn))
    assert [(f["year"], f["rounding"]) for f in rounding] == [(2024, "instalment")]
    assert by_account("2024-01-01", "2024-12-31") == {
        "613": Decimal("-1.36"),
        "614": Decimal("-1.38"),
    }
    assert integrity_check(db_conn, 2024)["is_clean"]

    reopen_year(db_conn, 2024, reopened_by="test", reason="close it with the rounding by day")
    db_conn.commit()
    assert by_account("2024-01-01", "2024-12-31") == {
        "613": Decimal("-1.37"),
        "614": Decimal("-1.37"),
    }
    close_year(db_conn, 2024, closed_by="test", force_warnings=True)
    db_conn.commit()
    meta = db_conn.execute(
        "SELECT metadata_json FROM year_snapshots WHERE year = 2024 AND superseded_at IS NULL"
    ).fetchone()[0]
    assert f'"{VAT_REVERSE_CHARGE_ROUNDING_KEY}":"day"' in meta.replace(" ", "")
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_year_closed_by_110_leaves_a_later_line_s_rounding_alone(db_conn, monkeypatch):
    """#110 froze 2023 alone: a reverse charge paid in 2024 and 2025 is rounded by day."""
    _chart(db_conn)
    add_account(db_conn, "614", "Other fees", "expense")
    for account in ("613", "614"):
        set_vat_deductibility(
            db_conn,
            account,
            Decimal("0.35"),
            effective_from="2022-01-01",
            basis="A third of these services is deductible",
            username="test",
        )
    _entry(db_conn, "2023-01-02", "550", "1109", "1000")
    db_conn.commit()
    _close_as(
        db_conn,
        monkeypatch,
        2023,
        "2027-01-02T16:10:00+00:00",
        "payment",
        recorded="payment",
        rounding="instalment",
    )
    _document(db_conn, "rc", "2022-12-05", "40.06", "0", grid="87", rate="0")
    db_conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) "
        "VALUES ('BE', '2024-03-05', '2024-03-05', '-20.03', 'Alpha NV', 'split', 'b', '550')"
    )
    tx = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        db_conn,
        "2024-03-05",
        "FIN",
        "Alpha NV rc",
        [
            JournalEntryLine("613", Decimal("10.01"), Decimal("0")),
            JournalEntryLine("614", Decimal("10.02"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("20.03")),
        ],
        bank_transaction_id=tx,
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'rc', '20.03')",
        (tx,),
    )
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="test", force_warnings=True)
    db_conn.commit()

    def by_account(*window):
        out: dict[str, Decimal] = {}
        for atom in vat_expansion_atoms(db_conn, *window):
            out[atom.account_code] = out.get(atom.account_code, Decimal(0)) + atom.deductible_vat
        return out

    first = by_account("2024-01-01", "2024-12-31")
    assert first == {"613": Decimal("-1.37"), "614": Decimal("-1.37")}
    _payment(db_conn, "rc", "2025-03-05", "-20.03")
    db_conn.commit()
    assert by_account("2024-01-01", "2024-12-31") == first
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_an_earlier_entry_gives_the_invoice_its_own_date_back(db_conn):
    _books_with_a_december_invoice(db_conn)
    _entry(db_conn, "2024-12-01", "550", "1109", "500")
    db_conn.commit()

    assert vat_books_start(db_conn) == "2024-01-01"
    [atom] = vat_expansion_atoms(db_conn)
    assert atom.recognition_date == "2024-12-17"
    assert _balanced(db_conn, "2025-12-31") == Decimal("9500.00")


def test_the_first_year_closes_and_an_earlier_entry_may_not_move_it(db_conn):
    _books_with_a_december_invoice(db_conn)
    close_year(db_conn, 2025, closed_by="test", force_warnings=True)
    db_conn.commit()

    # Booking before the books would give the invoice its own date back, and take its
    # VAT out of the closed year.
    with pytest.raises(ValidationError, match="closed year 2025"):
        _entry(db_conn, "2024-12-01", "550", "1109", "500")


def test_a_correction_before_the_books_may_not_move_a_later_closed_year(db_conn):
    """Two entries that cancel out, in an empty closed year before the books."""
    _chart(db_conn)
    _entry(db_conn, "2024-01-01", "550", "1109", "10000")
    _paid_invoice(db_conn, "dec", "2023-12-15", "2024-02-10", "100", "21")
    db_conn.commit()
    close_year(db_conn, 2023, closed_by="test", force_warnings=True)
    close_year(db_conn, 2024, closed_by="test", force_warnings=True)
    db_conn.commit()
    lines = [{"account_code": "550", "debit": "1", "credit": "0"}]
    back = [{"account_code": "1109", "debit": "0", "credit": "1"}]
    entries = [
        {"entry_date": "2023-06-30", "description": "Transfer", "lines": lines + back},
        {
            "entry_date": "2023-06-30",
            "description": "Transfer back",
            "lines": [
                {"account_code": "1109", "debit": "1", "credit": "0"},
                {"account_code": "550", "debit": "0", "credit": "1"},
            ],
        },
    ]

    with pytest.raises(KomptineError, match="closed year 2024"):
        post_closed_year_correction(db_conn, entries, "test")
    count = db_conn.execute("SELECT COUNT(*) FROM journal_entries WHERE entry_date < '2024-01-01'")
    assert count.fetchone()[0] == 0
    assert integrity_check(db_conn, 2024)["is_clean"]


def _lines(conn, year: int) -> dict[str, Decimal]:
    pnl = profit_and_loss(conn, f"{year}-01-01", f"{year}-12-31")
    return {r.account_code: r.amount for r in pnl.rows if r.account_code in ("613", "7000")}


def _cancelling_books(conn):
    """A purchase and a sale before the books, whose VAT cancels out in 411.

    At the document's date their VAT stays outside every year of the books, so 2024
    balances with the purchase's gross cost; on the payments' dates the purchase's VAT
    comes into 2024 and the sale's into 2025: other figures, the same balance.
    """
    _chart(conn)
    _entry(conn, "2024-01-01", "550", "1109", "10000")
    _paid_invoice(conn, "buy", "2023-12-10", "2024-02-10", "1000", "210")
    _document(conn, "sell", "2023-12-12", "1000", "210", kind="sale_invoice", grid="03")
    _payment(conn, "sell", "2025-02-10", "1210", account="7000")
    conn.commit()


def _close_as(
    conn, monkeypatch, year: int, closed_at: str, form: str, recorded=None, rounding="day"
) -> None:
    """Close ``year`` as a release computing that VAT in ``form`` would have, at ``closed_at``.

    ``recorded`` is what that release wrote in the snapshot (nothing before #109; true or
    false as #109 merged, the form itself from #110). No release before this one recorded
    its reverse-charge ``rounding``.
    """
    import komptine.year_close as year_close

    forced = [{"year": year, "form": form, "rounding": rounding, "closed_at": None, "rank": 0}]
    monkeypatch.setattr(year_close, "vat_before_books_forms", lambda snaps: forced)
    close_year(conn, year, closed_by="test", force_warnings=True)
    monkeypatch.undo()
    conn.execute(
        "UPDATE year_snapshots SET closed_at = ?, metadata_json = "
        "json_remove(metadata_json, '$.' || ?, '$.' || ?) WHERE year = ? AND superseded_at IS NULL",
        (closed_at, VAT_BEFORE_BOOKS_KEY, VAT_REVERSE_CHARGE_ROUNDING_KEY, year),
    )
    if recorded is not None:
        conn.execute(
            "UPDATE year_snapshots SET metadata_json = json_set(metadata_json, '$.' || ?, json(?))"
            " WHERE year = ? AND superseded_at IS NULL",
            (VAT_BEFORE_BOOKS_KEY, json.dumps(recorded), year),
        )
    conn.commit()


def test_a_snapshot_closed_before_the_payment_date_keeps_the_document_date(db_conn, monkeypatch):
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, "2026-03-01T10:00:00+00:00", "document")

    assert vat_before_books_in_force(db_conn) == "document"
    assert {a.recognition_date for a in vat_expansion_atoms(db_conn)} == {
        "2023-12-10",
        "2023-12-12",
    }
    assert _balanced(db_conn, "2024-12-31") == Decimal("8790.00")
    assert _lines(db_conn, 2024) == {"613": Decimal("1210.00")}
    assert integrity_check(db_conn, 2024)["is_clean"]

    reopen_year(db_conn, 2024, reopened_by="test", reason="close it with the payment's date")
    db_conn.commit()
    assert vat_before_books_in_force(db_conn) == "payment"
    assert _balanced(db_conn, "2024-12-31") == Decimal("9000.00")
    assert _lines(db_conn, 2024) == {"613": Decimal("1000.00")}
    close_year(db_conn, 2024, closed_by="test", force_warnings=True)
    db_conn.commit()
    meta = db_conn.execute(
        "SELECT metadata_json FROM year_snapshots WHERE year = 2024 AND superseded_at IS NULL"
    ).fetchone()[0]
    assert f'"{VAT_BEFORE_BOOKS_KEY}":"payment"' in meta.replace(" ", "")
    assert integrity_check(db_conn, 2024)["is_clean"]


AFTER_106 = "2027-01-02T16:00:00+00:00"


def test_an_older_release_closing_after_106_reads_as_the_document_date(db_conn, monkeypatch):
    """Closed with the release before #106 after #106 reached master, nothing recorded.

    The close time cannot tell which release froze it: it reads as the document's date,
    the form every release had before #106, and is listed until its figures settle it.
    """
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "document")

    assert vat_before_books_in_force(db_conn) == "document"
    assert _balanced(db_conn, "2024-12-31") == Decimal("8790.00")
    assert integrity_check(db_conn, 2024)["is_clean"]
    assert vat_before_books_unsettled(db_conn) == [2024]
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "document"
    db_conn.commit()
    assert vat_before_books_unsettled(db_conn) == []
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_snapshot_closed_by_106_is_settled_from_its_figures(db_conn, monkeypatch):
    """#106 counted that VAT on the payment's date and recorded nothing."""
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment")

    assert not integrity_check(db_conn, 2024)["is_clean"]  # read as the document's date
    assert vat_before_books_unsettled(db_conn) == [2024]
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "payment"
    db_conn.commit()
    assert vat_before_books_in_force(db_conn) == "payment"
    assert _balanced(db_conn, "2024-12-31") == Decimal("9000.00")
    assert integrity_check(db_conn, 2024)["is_clean"]
    audit = db_conn.execute(
        "SELECT username, changes FROM audit_log WHERE action = 'set_vat_before_books_form'"
    ).fetchone()
    assert audit["username"] == "test" and '"payment"' in audit["changes"]


def test_a_year_that_reads_alike_in_both_forms_decides_nothing(db_conn, monkeypatch):
    """2026 after both payments: the purchase's and the sale's VAT cancel out in its figures."""
    _cancelling_books(db_conn)
    _entry(db_conn, "2026-03-01", "550", "1109", "100")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2026, AFTER_106, "payment")

    assert settle_vat_before_books_form(db_conn, 2026, username="test") == "any"
    db_conn.commit()
    assert (
        vat_before_books_forms([CurrentSnapshot(2026, {VAT_BEFORE_BOOKS_KEY: "any"}, AFTER_106)])
        == []
    )


def test_a_stated_form_needs_its_basis_and_a_recorded_one_stays(db_conn, monkeypatch):
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment")

    with pytest.raises(ValidationError, match="reason"):
        settle_vat_before_books_form(db_conn, 2024, username="test", form="payment")
    settle_vat_before_books_form(
        db_conn, 2024, username="test", form="payment", basis="closed with #106 on that day"
    )
    db_conn.commit()
    with pytest.raises(ValidationError, match="already records"):
        settle_vat_before_books_form(db_conn, 2024, username="test")


def _form_of(conn, year):
    meta = conn.execute(
        "SELECT metadata_json FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
        (year,),
    ).fetchone()[0]
    return json.loads(meta or "{}").get(VAT_BEFORE_BOOKS_KEY)


def test_a_later_snapshot_that_holds_none_of_that_vat_stops_deciding(db_conn, monkeypatch):
    """2024 closed before #106, 2026 closed by #110: settling 2024 settles 2026 too."""
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, "2026-03-01T10:00:00+00:00", "document")
    _entry(db_conn, "2026-03-01", "550", "1109", "100")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2026, AFTER_106, "payment", recorded="payment")

    assert vat_before_books_conflicts(db_conn) == [(2024, "document"), (2026, "payment")]
    assert not integrity_check(db_conn, 2024)["is_clean"]  # read as 2026's form
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "document"
    db_conn.commit()
    assert (_form_of(db_conn, 2024), _form_of(db_conn, 2026)) == ("document", "any")
    assert vat_before_books_conflicts(db_conn) == []
    assert integrity_check(db_conn, 2024)["is_clean"]
    assert integrity_check(db_conn, 2026)["is_clean"]
    errors = [str(e["name"]) for e in readiness_check(db_conn, 2027)["errors"]]
    assert not any("form to settle" in name for name in errors)


def test_two_snapshots_that_cannot_both_hold_stay_unsettled(db_conn, monkeypatch):
    """2026 holds a purchase before the books paid in 2026: it needs the payment's date."""
    _cancelling_books(db_conn)
    _paid_invoice(db_conn, "buy2", "2023-12-20", "2026-02-10", "1000", "210")
    _document(db_conn, "sell2", "2023-12-21", "1000", "210", kind="sale_invoice", grid="03")
    _payment(db_conn, "sell2", "2027-02-10", "1210", account="7000")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2024, "2026-03-01T10:00:00+00:00", "document")
    _close_as(db_conn, monkeypatch, 2026, AFTER_106, "payment", recorded="payment")

    assert vat_before_books_conflicts(db_conn) == [(2024, "document"), (2026, "payment")]
    with pytest.raises(ValidationError, match="cannot both hold"):
        settle_vat_before_books_form(db_conn, 2024, username="test")
    db_conn.rollback()
    assert (_form_of(db_conn, 2024), _form_of(db_conn, 2026)) == (None, "payment")
    assert vat_before_books_conflicts(db_conn) != []


def _form_errors(conn, year: int) -> list[str]:
    return [
        str(e["name"])
        for e in readiness_check(conn, year)["errors"]
        if "form to settle" in str(e["name"])
    ]


def test_two_snapshots_closed_by_106_are_settled_together(db_conn, monkeypatch):
    """2024 and 2025 both closed by #106 on the payment's date: settling one settles both."""
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment", recorded="payment")
    _close_as(db_conn, monkeypatch, 2025, AFTER_106, "payment", recorded="payment")
    db_conn.execute(  # #106 recorded no form, and closed 2025 with 2024 as it was
        "UPDATE year_snapshots SET metadata_json = json_remove(metadata_json, '$.' || ?)",
        (VAT_BEFORE_BOOKS_KEY,),
    )
    db_conn.commit()
    assert vat_before_books_unsettled(db_conn) == [2024, 2025]
    assert not integrity_check(db_conn, 2024)["is_clean"]
    assert not integrity_check(db_conn, 2025)["is_clean"]

    assert settle_vat_before_books_form(db_conn, 2025, username="test") == "payment"
    db_conn.commit()
    assert (_form_of(db_conn, 2024), _form_of(db_conn, 2025)) == ("payment", "payment")
    assert vat_before_books_unsettled(db_conn) == []
    assert integrity_check(db_conn, 2024)["is_clean"]
    assert integrity_check(db_conn, 2025)["is_clean"]
    assert _form_errors(db_conn, 2026) == []


def test_a_year_whose_form_is_known_is_not_settled(db_conn, monkeypatch):
    """Closed before #106 on the document's date: stating the payment's date is refused."""
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, "2026-06-01T10:00:00+00:00", "document")
    assert vat_before_books_unsettled(db_conn) == []
    with pytest.raises(ValidationError, match="no form of the VAT .* to settle"):
        settle_vat_before_books_form(
            db_conn, 2024, username="test", form="payment", basis="closed on the payment's date"
        )
    db_conn.rollback()
    assert _form_of(db_conn, 2024) is None
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_stated_form_the_figures_contradict_is_refused(db_conn, monkeypatch):
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment")
    with pytest.raises(ValidationError, match="they decide"):
        settle_vat_before_books_form(
            db_conn, 2024, username="test", form="document", basis="closed as the old release"
        )
    db_conn.rollback()
    assert _form_of(db_conn, 2024) is None


def test_a_waived_difference_still_tells_the_form(db_conn, monkeypatch):
    """An older release closed 2024 on the document's date after #106, and the differences
    the payment's date showed were waived: they still tell, and the document's date is
    recorded, not « any »."""
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "document")
    db_conn.execute(
        "UPDATE year_snapshots SET metadata_json = json_set(metadata_json, '$.' || ?, 'payment')"
        " WHERE year = 2024",
        (VAT_BEFORE_BOOKS_KEY,),
    )
    diffs = integrity_check(db_conn, 2024)["diffs"]
    assert diffs
    for d in diffs:
        create_integrity_waiver(
            db_conn,
            2024,
            d["section"],
            d["account_or_grid"],
            str(d["snapshot_value"]),
            str(d["computed_value"]),
            str(d["delta"]),
            "accepted",
            "read on the payment's date",
            "test",
            _commit=False,
        )
    db_conn.execute(
        "UPDATE year_snapshots SET metadata_json = json_remove(metadata_json, '$.' || ?)"
        " WHERE year = 2024",
        (VAT_BEFORE_BOOKS_KEY,),
    )
    db_conn.commit()
    assert vat_before_books_unsettled(db_conn) == [2024]
    assert settle_vat_before_books_form(db_conn, 2024, username="test") == "document"


def test_a_document_that_holds_no_vat_leaves_nothing_to_settle(db_conn, monkeypatch):
    """A fee outside the return and a receipt that is no invoice, both before the books."""
    _chart(db_conn)
    _entry(db_conn, "2024-01-01", "550", "1109", "10000")
    _document(db_conn, "fee", "2023-12-20", "100", "0", grid="OTHER", rate="0")
    _payment(db_conn, "fee", "2024-02-10", "-100")
    _paid_invoice(db_conn, "receipt", "2023-12-21", "2024-02-11", "100", "21")
    db_conn.execute("UPDATE documents SET not_invoice_or_assimilated = 1 WHERE id = 'receipt'")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment")
    assert vat_before_books_unsettled(db_conn) == []
    assert _form_errors(db_conn, 2025) == []


def test_the_command_settles_a_year(db_conn, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "payment")

    class Kept:  # the command closes its connection: the fixture's must stay open
        def __getattr__(self, name):
            return getattr(db_conn, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli.get_connection", lambda *a, **k: Kept())
    run = CliRunner().invoke(main, ["year-end", "vat-before-books", "2024", "--username", "test"])
    assert run.exit_code == 0, run.output
    assert "payment" in run.output
    assert vat_before_books_unsettled(db_conn) == []


def test_a_year_does_not_close_while_a_form_is_unsettled(db_conn, monkeypatch):
    _cancelling_books(db_conn)
    _close_as(db_conn, monkeypatch, 2024, AFTER_106, "document")

    errors = [e["name"] for e in readiness_check(db_conn, 2025)["errors"]]
    assert any("form to settle" in str(name) for name in errors)
    with pytest.raises(KomptineError, match="form to settle"):
        close_year(db_conn, 2025, closed_by="test", force_warnings=True)


def test_a_snapshot_closed_in_the_second_the_payment_date_came_keeps_the_document_date(
    db_conn, monkeypatch
):
    _cancelling_books(db_conn)
    same_second = VAT_BEFORE_BOOKS_PAYMENT_SINCE.replace("+00:00", ".600+00:00")
    _close_as(db_conn, monkeypatch, 2024, same_second, "document")

    assert vat_before_books_in_force(db_conn) == "document"
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_a_snapshot_closed_as_109_merged_keeps_the_books_first_day(db_conn, monkeypatch):
    """#109 merged with the books' first day and recorded it as true."""
    _chart(db_conn)
    _entry(db_conn, "2025-01-01", "550", "1109", "10000")
    _paid_invoice(db_conn, "old", "2024-11-05", "2026-03-02", "1000", "210")
    db_conn.commit()
    _close_as(db_conn, monkeypatch, 2025, "2027-01-02T16:00:00+00:00", "first_day", recorded=True)

    assert vat_before_books_in_force(db_conn) == "first_day"
    [atom] = vat_expansion_atoms(db_conn)
    assert atom.recognition_date == "2025-01-01"
    # The VAT slice in 2025, its cost with the 2026 payment, as frozen.
    assert _balanced(db_conn, "2025-12-31") == Decimal("10210.00")
    assert integrity_check(db_conn, 2025)["is_clean"]


def test_the_recorded_forms_read_as_written():
    def form(recorded):
        return vat_before_books_form(CurrentSnapshot(2025, {VAT_BEFORE_BOOKS_KEY: recorded}, None))

    assert [form(v) for v in (True, False, "payment", "document")] == [
        "first_day",
        "document",
        "payment",
        "document",
    ]


def test_the_last_close_decides_between_two_forms(db_conn):
    _books_with_a_december_invoice(db_conn)
    early = CurrentSnapshot(2025, {}, "2026-02-01T00:00:00+00:00")
    late = CurrentSnapshot(2026, {VAT_BEFORE_BOOKS_KEY: "payment"}, "2027-02-01T00:00:00+00:00")
    assert vat_before_books_in_force(db_conn, snapshots=[early, late]) == "payment"
    early_late = CurrentSnapshot(
        2025, {VAT_BEFORE_BOOKS_KEY: "document"}, "2027-03-01T00:00:00+00:00"
    )
    assert vat_before_books_in_force(db_conn, snapshots=[early_late, late]) == "document"
    assert [f["form"] for f in vat_before_books_forms([late, early_late])] == [
        "payment",
        "document",
    ]


def test_a_snapshot_of_a_year_before_the_books_decides_nothing(db_conn):
    """An empty year closed long ago, before the books' first entry."""
    _books_with_a_december_invoice(db_conn)
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (2023, '2024-02-01T00:00:00+00:00', '{}', '{}', '[]', '[]', '{}')"
    )
    db_conn.commit()

    assert vat_before_books_in_force(db_conn) == "payment"
    [atom] = vat_expansion_atoms(db_conn)
    assert atom.recognition_date == "2025-01-10"
    assert _balanced(db_conn, "2025-12-31") == Decimal("9000.00")


def test_a_locked_year_before_the_books_still_holds_its_payment(db_conn):
    """The VAT return of the invoice's quarter reads the payment's entry, whatever the books."""
    tx_id = _books_with_a_december_invoice(db_conn)
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2024, '2025-02-01', '{}', '{}', "
        "'[]', '{}')"
    )
    db_conn.commit()

    assert year_lock(db_conn, 2024)
    hold = payment_document_hold(db_conn, tx_id, "2025-01-10")
    assert (hold.document_id, hold.year) == ("dec", 2024)
