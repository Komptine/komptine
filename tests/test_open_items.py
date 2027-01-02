"""Invoices unpaid at a closing date, and the payments that settle them.

The books follow the payments, so an invoice of December paid in January belongs to
neither year until it is booked at the closing date. These tests follow that invoice:
booked on 31 December on its trade account, then settled by its payment — which must
never reach the result a second time.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine import doctor, open_items
from komptine.accounts import add_account
from komptine.documents import dedup_void, set_not_invoice_or_assimilated, void_document
from komptine.exceptions import KomptineError, ValidationError
from komptine.fiches import compute_fiches
from komptine.implied_vat import set_implied_vat
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_entry_by_hand,
    delete_journal_entry,
    update_journal_entry,
)
from komptine.matching import (
    _remaining_bank_amount,
    add_rule,
    auto_book_bank_to_account,
    book_bank_transaction,
    find_match_candidates,
    manual_match,
)
from komptine.reports import filed_balance_sheet, profit_and_loss, trial_balance
from komptine.vat import compute_vat_return
from komptine.year_close import (
    accrual_drift_audit,
    create_accrual,
    delete_accrual,
    preview_accrual,
)

YEAR = 2025
WHO = "agent"


@pytest.fixture
def books(db_conn):
    """A company with one customer and one supplier, each with its booking rule."""
    return _trade(db_conn)


def _trade(db_conn):
    for code, label, kind in (
        ("400", "Customers", "asset"),
        ("409", "Write-downs on customers", "asset"),
        ("440", "Suppliers", "liability"),
        ("550", "Bank", "asset"),
        ("6120", "Supplies", "expense"),
        ("6110", "Maintenance", "expense"),
        ("703", "Services", "income"),
    ):
        add_account(db_conn, code, label, kind)
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'customer')")
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'supplier')")
    db_conn.commit()
    add_rule(db_conn, entity_id=1, account_code="703")
    add_rule(db_conn, entity_id=2, account_code="6120")
    db_conn.commit()
    return db_conn


CUSTOMER, SUPPLIER = 1, 2


def _doc(conn, doc_id, kind, entity_id, day, gross, *, number=None, comm=None, currency="EUR"):
    gross = Decimal(gross)
    net = (gross / Decimal("1.21")).quantize(Decimal("0.01"))
    name = conn.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id, structured_comm, currency) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'f.pdf', ?, ?, ?)",
        (
            doc_id,
            "hash-" + doc_id,
            kind,
            name,
            number or doc_id.upper(),
            day,
            str(net),
            str(gross - net),
            str(gross),
            entity_id,
            comm,
            currency,
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '21', ?, ?, ?)",
        (doc_id, str(net), str(gross - net), "03" if kind.startswith("sale") else "82"),
    )
    conn.commit()
    return doc_id


def _tx(conn, day, amount, entity_id, *, comm=None, text=None):
    ref = f"REF-{day}-{amount}-{comm or text or ''}"
    name = conn.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()[0]
    cursor = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, structured_comm, free_comm, bank_ref, import_batch, account_code, "
        "entity_id) VALUES ('BE-TEST', ?, ?, ?, ?, ?, ?, ?, 'batch', '550', ?)",
        (day, day, amount, name, comm, text, ref, entity_id),
    )
    conn.commit()
    return cursor.lastrowid


def _lines(conn, *, tx_id=None, entry_id=None):
    where, key = ("je.bank_transaction_id = ?", tx_id) if tx_id else ("je.id = ?", entry_id)
    return [
        (r["entry_date"], r["account_code"], Decimal(r["debit"]), Decimal(r["credit"]))
        for r in conn.execute(
            "SELECT je.entry_date, jel.account_code, jel.debit, jel.credit "
            "FROM journal_entries je JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            f"WHERE {where} ORDER BY jel.id",
            (key,),
        ).fetchall()
    ]


def _balance(conn, prefix, *, start="0000-01-01", end="9999-12-31"):
    rows = conn.execute(
        "SELECT jel.debit, jel.credit FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.account_code LIKE ? AND je.entry_date BETWEEN ? AND ?",
        (prefix + "%", start, end),
    ).fetchall()
    return sum((Decimal(r["debit"]) - Decimal(r["credit"]) for r in rows), Decimal("0"))


def _close(conn, year):
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2026-02-01T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# What is unpaid at the closing date
# ---------------------------------------------------------------------------


def test_an_invoice_paid_in_the_year_is_not_unpaid(books):
    _doc(books, "s0", "sale_invoice", CUSTOMER, "2025-06-01", "1210.00")
    tx = _tx(books, "2025-06-20", "1210.00", CUSTOMER)
    manual_match(books, tx, "s0", username=WHO)
    books.commit()

    assert open_items.unpaid_at_closing(books, YEAR) == []


def test_unpaid_invoices_are_listed_with_the_account_of_the_counterparty_rule(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "1210.00")
    _doc(books, "next", "sale_invoice", CUSTOMER, "2026-01-05", "100.00")

    unpaid = {d.document_id: d for d in open_items.unpaid_at_closing(books, YEAR)}

    assert set(unpaid) == {"s1", "p1"}
    assert (unpaid["s1"].trade_account, unpaid["s1"].account_code) == ("400", "703")
    assert (unpaid["p1"].trade_account, unpaid["p1"].account_code) == ("440", "6120")
    assert unpaid["s1"].unpaid == Decimal("5445.00") and unpaid["s1"].account_source == "rule"
    assert unpaid["s1"].blocker is None and unpaid["p1"].blocker is None


def test_only_the_part_unpaid_at_the_closing_date_is_listed(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-11-10", "1000.00")
    tx = _tx(books, "2025-12-01", "400.00", CUSTOMER)
    manual_match(books, tx, "s1", username=WHO)
    books.commit()

    (doc,) = open_items.unpaid_at_closing(books, YEAR)

    assert (doc.gross, doc.unpaid) == (Decimal("1000.00"), Decimal("600.00"))


def test_an_invoice_without_a_rule_or_in_another_currency_is_left_with_its_reason(books):
    books.execute("INSERT INTO entities (name, entity_type) VALUES ('Gamma BV', 'supplier')")
    _doc(books, "norule", "purchase_invoice", 3, "2025-12-01", "121.00")
    _doc(books, "usd", "purchase_invoice", SUPPLIER, "2025-12-02", "500.00", currency="USD")

    unpaid = {d.document_id: d for d in open_items.unpaid_at_closing(books, YEAR)}

    assert "no account" in unpaid["norule"].blocker
    assert "USD" in unpaid["usd"].blocker

    result = open_items.book_unpaid(books, YEAR, username=WHO, accounts={"norule": "6110"})
    assert [d.document_id for d, _ in result.booked] == ["norule"]
    assert [d.document_id for d in result.left] == ["usd"]


# ---------------------------------------------------------------------------
# The closing entries
# ---------------------------------------------------------------------------


def test_book_unpaid_books_each_invoice_on_its_trade_account_at_the_closing_date(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "1210.00")
    _doc(books, "cn", "credit_note_sale_reversal", CUSTOMER, "2025-12-22", "121.00")

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    entries = {doc.document_id: entry for doc, entry in result.booked}
    assert _lines(books, entry_id=entries["s1"]) == [
        ("2025-12-31", "400", Decimal("5445.00"), Decimal("0")),
        ("2025-12-31", "703", Decimal("0"), Decimal("5445.00")),
    ]
    assert _lines(books, entry_id=entries["p1"]) == [
        ("2025-12-31", "6120", Decimal("1210.00"), Decimal("0")),
        ("2025-12-31", "440", Decimal("0"), Decimal("1210.00")),
    ]
    assert _lines(books, entry_id=entries["cn"]) == [
        ("2025-12-31", "703", Decimal("121.00"), Decimal("0")),
        ("2025-12-31", "400", Decimal("0"), Decimal("121.00")),
    ]
    link = books.execute(
        "SELECT allocated_amount, vat_date FROM entry_document_links WHERE document_id = 's1'"
    ).fetchone()
    assert (link["allocated_amount"], link["vat_date"]) == ("5445.00", "2025-12-10")
    audited = books.execute(
        "SELECT username FROM audit_log WHERE action = 'book_unpaid' AND entity_id = 's1'"
    ).fetchone()
    assert audited["username"] == WHO

    assert open_items.unpaid_at_closing(books, YEAR) == []
    again = open_items.book_unpaid(books, YEAR, username=WHO)
    assert again.booked == [] and again.left == []


def test_the_vat_of_a_closing_entry_is_read_from_its_invoice(books):
    from komptine.journal import expand_entry_vat, get_journal_entry

    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "1210.00")
    ((_, entry_id),) = open_items.book_unpaid(books, YEAR, username=WHO).booked

    expanded = expand_entry_vat(books, get_journal_entry(books, entry_id))

    by_account = {line.account_code: line.debit - line.credit for line in expanded.lines}
    assert by_account["6120"] == Decimal("1000.00")
    assert by_account["440"] == Decimal("-1210.00")
    assert sum(by_account.values()) == 0


def test_booked_invoices_are_the_open_items(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00", number="2025-015")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "1210.00")
    open_items.book_unpaid(books, YEAR, username=WHO)

    items = {i.document_id: i for i in open_items.open_items(books)}

    assert items["s1"].account_code == "400" and items["s1"].open == Decimal("5445.00")
    assert items["p1"].account_code == "440" and items["p1"].open == Decimal("1210.00")
    assert items["s1"].receivable and not items["p1"].receivable
    assert open_items.open_items(books, at="2025-12-30") == []


def test_a_dry_run_writes_nothing(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")

    result = open_items.book_unpaid(books, YEAR, username=WHO, dry_run=True)

    assert [d.document_id for d, _ in result.booked] == ["s1"]
    assert books.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 0


def test_an_invoice_a_movement_of_the_year_may_have_paid_is_not_booked_unasked(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-11-10", "1000.00")
    tx = _tx(books, "2025-12-05", "1000.00", CUSTOMER)  # booked by the rule, never matched
    auto_book_bank_to_account(books, year=2025, username=WHO)

    (doc,) = open_items.unpaid_at_closing(books, YEAR)
    assert doc.possible_payment == tx and doc.blocker is None

    result = open_items.book_unpaid(books, YEAR, username=WHO)
    assert result.booked == [] and [d.document_id for d in result.left] == ["s1"]

    # The human says it is unpaid all the same: the movement paid something else.
    named = open_items.book_unpaid(books, YEAR, username=WHO, documents=["s1"])
    assert [d.document_id for d, _ in named.booked] == ["s1"]
    (finding,) = open_items.inconsistencies(books)
    assert finding[2] == "warning" and f"movement {tx} " in finding[1]
    assert "was not unpaid on 2025-12-31" in finding[1]  # it cannot settle: it came before


def test_book_unpaid_needs_a_name_and_an_open_year(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    with pytest.raises(ValidationError, match="username"):
        open_items.book_unpaid(books, YEAR, username=" ")
    _close(books, YEAR)
    with pytest.raises(KomptineError):
        open_items.book_unpaid(books, YEAR, username=WHO)


# ---------------------------------------------------------------------------
# The payment that comes the next year
# ---------------------------------------------------------------------------


def test_the_january_payment_settles_the_invoice_and_never_reaches_the_result(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "5445.00", CUSTOMER)

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert [(s.bank_tx_id, s.document_id, s.account_code) for s in result.settled] == [
        (tx, "s1", "400")
    ]
    assert result.booked == [] and result.candidates == 1
    assert _lines(books, tx_id=tx) == [
        ("2026-01-15", "550", Decimal("5445.00"), Decimal("0")),
        ("2026-01-15", "400", Decimal("0"), Decimal("5445.00")),
    ]
    assert _balance(books, "400") == 0
    assert _balance(books, "703", start="2025-01-01", end="2025-12-31") == Decimal("-5445.00")
    assert _balance(books, "703", start="2026-01-01", end="2026-12-31") == 0
    assert open_items.open_items(books) == []
    assert open_items.inconsistencies(books) == []


def test_a_settled_payment_is_spent_for_the_matching_engine(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "5445.00", CUSTOMER)
    auto_book_bank_to_account(books, year=2026, username=WHO)
    # A second invoice of the same amount must not be matched to the spent payment.
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2026-01-10", "5445.00")

    assert _remaining_bank_amount(books, tx, Decimal("5445.00")) == 0
    candidates, _ambiguous, _reverse, _warnings = find_match_candidates(books)
    assert [c for c in candidates if c.bank_tx_id == tx] == []
    with pytest.raises(ValidationError):
        manual_match(books, tx, "s2", username=WHO)


def test_a_supplier_invoice_is_settled_by_its_payment(books):
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "1210.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-08", "-1210.00", SUPPLIER)

    auto_book_bank_to_account(books, year=2026, username=WHO)

    assert _lines(books, tx_id=tx) == [
        ("2026-01-08", "440", Decimal("1210.00"), Decimal("0")),
        ("2026-01-08", "550", Decimal("0"), Decimal("1210.00")),
    ]
    assert _balance(books, "6120", start="2026-01-01") == 0


def test_two_open_invoices_of_one_amount_are_not_guessed(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00", number="2025-014")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-12", "1000.00", number="2025-015")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "1000.00", CUSTOMER)

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert result.settled == [] and result.booked == []
    (waiting,) = result.open_item_candidates
    assert waiting.bank_tx_id == tx
    assert {doc for doc, _number, _left in waiting.documents} == {"s1", "s2"}
    assert _lines(books, tx_id=tx) == []


def test_the_invoice_number_or_the_structured_communication_names_the_invoice(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00", number="2025-014")
    _doc(
        books,
        "s2",
        "sale_invoice",
        CUSTOMER,
        "2025-12-12",
        "1000.00",
        number="2025-015",
        comm="+++000/0000/00101+++",
    )
    open_items.book_unpaid(books, YEAR, username=WHO)
    by_number = _tx(books, "2026-01-15", "1000.00", CUSTOMER, text="Invoice 2025/014 thanks")
    by_comm = _tx(books, "2026-01-16", "1000.00", CUSTOMER, comm="000/0000/00101")

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert {(s.bank_tx_id, s.document_id) for s in result.settled} == {
        (by_number, "s1"),
        (by_comm, "s2"),
    }


def test_a_payment_of_another_amount_is_left_for_the_human(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "750.00", CUSTOMER)

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert result.settled == [] and result.booked == []
    assert [c.bank_tx_id for c in result.open_item_candidates] == [tx]

    done = open_items.settle(books, tx, "s1", username=WHO)
    assert done.amount == Decimal("750.00")
    (item,) = open_items.open_items(books)
    assert item.open == Decimal("250.00")


def test_a_customer_with_nothing_open_is_booked_by_its_rule_as_before(books):
    tx = _tx(books, "2026-01-15", "1000.00", CUSTOMER)

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert [b.bank_tx_id for b in result.booked] == [tx]
    assert result.settled == [] and result.open_item_candidates == []
    assert _lines(books, tx_id=tx)[1][1] == "703"


def test_a_dry_run_of_auto_book_reports_the_settlement_without_writing(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "5445.00", CUSTOMER)

    result = auto_book_bank_to_account(books, dry_run=True, year=2026)

    assert [s.bank_tx_id for s in result.settled] == [tx]
    assert _lines(books, tx_id=tx) == []
    assert open_items.list_settlements(books) == []


# ---------------------------------------------------------------------------
# A payment already matched when the year is closed
# ---------------------------------------------------------------------------


def test_a_later_payment_already_matched_is_turned_into_a_settlement(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "5445.00")
    tx = _tx(books, "2026-01-10", "5445.00", CUSTOMER)
    book_bank_transaction(books, tx, "703", document_id="s1")
    books.commit()
    assert _balance(books, "703", start="2026-01-01") == Decimal("-5445.00")

    (doc,) = open_items.unpaid_at_closing(books, YEAR)
    assert [p.bank_transaction_id for p in doc.later_payments] == [tx]
    assert (doc.account_code, doc.account_source) == ("703", "payment")

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert result.settled == [(tx, "s1", Decimal("5445.00"))]
    assert _balance(books, "703", start="2025-01-01", end="2025-12-31") == Decimal("-5445.00")
    assert _balance(books, "703", start="2026-01-01") == 0
    assert _lines(books, tx_id=tx)[1] == ("2026-01-10", "400", Decimal("0"), Decimal("5445.00"))
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 0
    unlinked = books.execute(
        "SELECT COUNT(*) FROM audit_log WHERE username = ? AND entity_type = 'document' "
        "AND entity_id = 's1'",
        (WHO,),
    ).fetchone()[0]
    assert unlinked >= 2  # the match removed, the closing entry, the settlement
    assert open_items.open_items(books) == []
    assert open_items.inconsistencies(books) == []


def test_a_later_payment_that_pays_other_documents_too_is_left_to_the_human(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "1000.00")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2026-01-03", "500.00")
    tx = _tx(books, "2026-01-10", "1500.00", CUSTOMER)
    manual_match(books, tx, "s1", username=WHO)
    manual_match(books, tx, "s2", username=WHO)
    books.commit()

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert result.booked == []
    assert "also pays 1 other document" in result.left[0].blocker
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 2


# ---------------------------------------------------------------------------
# A later payment that carries an accrual
# ---------------------------------------------------------------------------

ACCRUED = {"username": WHO, "reason": "the period the invoice covers"}


def _accrual(conn, tx, direction, percentage="100", account=None):
    for code, kind in (("490", "asset"), ("491", "asset"), ("492", "liability")):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, code, kind)
    return create_accrual(conn, tx, direction, Decimal(percentage), account, **ACCRUED)["id"]


def _costs(conn, *years):
    """What each year's result holds, net of VAT: a cost positive, an income negative."""
    return [-profit_and_loss(conn, f"{y}-01-01", f"{y}-12-31").result_before_tax for y in years]


def _paid_later(conn, *amounts, kind="purchase_invoice"):
    """An invoice of 1,210.00 of December, and its payments of next year, booked and matched."""
    sale = kind == "sale_invoice"
    entity, sign, account = (CUSTOMER, 1, "703") if sale else (SUPPLIER, -1, "6120")
    _doc(conn, "d1", kind, entity, "2025-12-17", "1210.00")
    movements = []
    for month, amount in enumerate(amounts, 1):
        tx = _tx(conn, f"2026-{month:02}-10", str(sign * Decimal(amount)), entity)
        book_bank_transaction(conn, tx, account)
        manual_match(conn, tx, "d1", username=WHO)
        movements.append(tx)
    conn.commit()
    return movements


@pytest.mark.parametrize("kind", ["purchase_invoice", "sale_invoice"])
def test_an_accrual_into_the_year_is_not_booked_a_second_time(books, kind):
    (tx,) = _paid_later(books, "1210.00", kind=kind)
    _accrual(books, tx, "backward")
    of_the_year = [Decimal("1000"), Decimal("0")]
    if kind == "sale_invoice":
        of_the_year[0] = -of_the_year[0]
    assert _costs(books, 2025, 2026) == of_the_year

    assert open_items.unpaid_at_closing(books, YEAR) == []
    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert result.booked == result.settled == result.left == []
    assert _costs(books, 2025, 2026) == of_the_year


def test_what_the_accrued_payment_leaves_unpaid_is_booked(books):
    accrued, other = _paid_later(books, "605.00", "605.00")
    _accrual(books, accrued, "backward")

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert [(doc.document_id, doc.unpaid) for doc, _ in result.booked] == [("d1", Decimal("605"))]
    assert result.settled == [(other, "d1", Decimal("605.00"))]
    assert _costs(books, 2025, 2026) == [Decimal("1000"), Decimal("0")]


def test_an_accrual_to_another_year_is_deleted_before_the_invoice_is_booked(books):
    """Moved to the trade account, the payment would leave the accrual to take a cost away
    from 2026 that is no longer there."""
    (tx,) = _paid_later(books, "1210.00")
    accrual = _accrual(books, tx, "forward", "40")

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert result.booked == []
    assert f"movement {tx}) carries accrual {accrual}" in result.left[0].blocker
    assert _lines(books, tx_id=tx)[0][1] == "6120"

    delete_accrual(books, accrual, **ACCRUED)
    open_items.book_unpaid(books, YEAR, username=WHO)
    assert _costs(books, 2025, 2026, 2027) == [Decimal("1000"), Decimal("0"), Decimal("0")]


def test_a_payment_with_an_accrual_does_not_settle(books):
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-17", "1210.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "-1210.00", SUPPLIER)
    book_bank_transaction(books, tx, "6120")
    accrual = _accrual(books, tx, "forward", "40")

    with pytest.raises(ValidationError, match=f"carries accrual {accrual}: delete that accrual"):
        open_items.settle(books, tx, "p1", username=WHO)
    assert _lines(books, tx_id=tx)[0][1] == "6120"

    delete_accrual(books, accrual, **ACCRUED)
    open_items.settle(books, tx, "p1", username=WHO)
    assert _costs(books, 2025, 2026) == [Decimal("1000"), Decimal("0")]


def test_a_payment_that_settles_an_invoice_booked_unpaid_takes_no_accrual(books):
    """Converted by book-unpaid, the payment sits on 440: its invoice's cost is in the year
    already, and an accrual made afterwards would have nothing of it to move."""
    (tx,) = _paid_later(books, "1210.00")
    assert open_items.book_unpaid(books, YEAR, username=WHO).settled == [
        (tx, "d1", Decimal("1210.00"))
    ]

    with pytest.raises(KomptineError, match="settles d1"):
        _accrual(books, tx, "backward")
    with pytest.raises(KomptineError, match="settles d1"):
        preview_accrual(books, tx, "backward", Decimal("100"))
    assert books.execute("SELECT COUNT(*) FROM accruals").fetchone()[0] == 0
    assert open_items.book_unpaid(books, YEAR, username=WHO).booked == []
    assert _costs(books, 2025, 2026) == [Decimal("1000"), Decimal("0")]


# ---------------------------------------------------------------------------
# One later payment of several invoices: an accrual covers the account it moves
# ---------------------------------------------------------------------------


def _grouped(conn, *invoices, day="2026-01-10", order=None):
    """One payment of next year for invoices of December, each booked on its own account.

    ``invoices`` are ``(document id, account, amount paid)``, the invoice of that amount
    unless it exists already; the entry has one line per account. ``order`` is the order
    of the matches (each takes what the movement has left, at most its invoice's).
    """
    for n, (doc_id, _account, gross) in enumerate(invoices):
        if conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone() is None:
            _doc(conn, doc_id, "purchase_invoice", SUPPLIER, f"2025-12-{10 + n}", gross)
    on: dict[str, Decimal] = {}
    for _doc_id, account, gross in invoices:
        on[account] = on.get(account, Decimal("0")) + Decimal(gross)
    total = sum(on.values(), Decimal("0"))
    tx = _tx(conn, day, str(-total), SUPPLIER)
    lines = [JournalEntryLine(code, amount, Decimal("0")) for code, amount in on.items()]
    create_journal_entry(
        conn,
        day,
        "FIN",
        "Beta SRL",
        [*lines, JournalEntryLine("550", Decimal("0"), total)],
        bank_transaction_id=tx,
    )
    for doc_id in order or [doc_id for doc_id, _a, _g in invoices]:
        manual_match(conn, tx, doc_id, username=WHO)
    conn.commit()
    return tx


def _drift(conn, year):
    return [(d["id"], str(d["error"] or "")) for d in accrual_drift_audit(conn, year)]


def _balanced(conn):
    """The trial balance of each year foots and the balance sheet balances at its end."""
    for year in (2025, 2026):
        rows = trial_balance(conn, f"{year}-01-01", f"{year}-12-31")
        debit = sum((r.closing_debit for r in rows), Decimal("0"))
        assert debit == sum((r.closing_credit for r in rows), Decimal("0"))
        sheet = filed_balance_sheet(conn, f"{year}-12-31")
        assert sheet.total_assets == sheet.total_liabilities_equity


def _vat_receivable(conn, day):
    rows = filed_balance_sheet(conn, day).assets
    return sum((r.balance for r in rows if r.account_code == "411"), Decimal("0"))


def test_an_accrual_covers_the_invoices_on_the_account_it_moves(books):
    """A of 1,000 + 210 on 6120 and B of 500 + 105 on 6110, one payment of January: the
    accrual of 6120 brings A into December, and nothing of B."""
    tx = _grouped(books, ("a", "6120", "1210.00"), ("b", "6110", "605.00"))
    accrual = _accrual(books, tx, "backward", account="6120")
    assert _costs(books, 2025, 2026) == [Decimal("895"), Decimal("605")]

    (left,) = open_items.unpaid_at_closing(books, YEAR)
    assert (left.document_id, left.unpaid) == ("b", Decimal("605.00"))
    assert f"(movement {tx}) carries accrual {accrual}" in left.blocker
    assert "605.00 of this invoice stays in the next exercise on 6110" in left.blocker
    assert [doc.document_id for doc in doctor._unpaid_at_closing(books, YEAR)] == ["b"]
    result = open_items.book_unpaid(books, YEAR, username=WHO)
    assert (result.booked, [doc.document_id for doc in result.left]) == ([], ["b"])
    ((flagged, why),) = _drift(books, YEAR)
    assert flagged == accrual
    assert (
        f"movement {tx} pays B" in why and "605.00 of it stays in the next exercise on 6110" in why
    )

    # Closed, the year is still reported: it can be reopened. BNB-filed, it cannot move.
    _close(books, YEAR)
    assert [flagged for flagged, _why in _drift(books, YEAR)] == [accrual]
    books.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at) VALUES (?, '2026-07-01')", (YEAR,)
    )
    assert _drift(books, YEAR) == []
    books.execute("DELETE FROM annual_filings")
    books.execute("DELETE FROM year_snapshots")
    books.commit()

    # The way out: 6110 accrued too. 6120 once more is refused: it would move A twice.
    with pytest.raises(KomptineError, match="already exists"):
        _accrual(books, tx, "backward", account="6120")
    assert preview_accrual(books, tx, "backward", Decimal("100"), "6110")["deferred_amount"] == (
        "605.00"
    )
    _accrual(books, tx, "backward", account="6110")

    assert open_items.unpaid_at_closing(books, YEAR) == []
    assert _drift(books, YEAR) == _drift(books, 2026) == []
    for _ in range(2):
        result = open_items.book_unpaid(books, YEAR, username=WHO)
        assert result.booked == result.settled == result.left == []
    assert _costs(books, 2025, 2026) == [Decimal("1500"), Decimal("0")]
    assert _vat_receivable(books, "2025-12-31") == Decimal("315.00")
    _balanced(books)


def test_a_partial_accrual_covers_every_invoice_on_its_account(books):
    """Three invoices, two of them on 6120 accrued at 50 %: the percentage says which year
    the cost is for, and the accrual is the answer for both at the closing date."""
    tx = _grouped(books, ("a", "6120", "1210.00"), ("c", "6120", "363.00"), ("b", "6110", "605.00"))
    _accrual(books, tx, "backward", "50", account="6120")

    assert [doc.document_id for doc in open_items.unpaid_at_closing(books, YEAR)] == ["b"]

    _accrual(books, tx, "backward", account="6110")
    assert open_items.unpaid_at_closing(books, YEAR) == []
    for _ in range(2):
        assert open_items.book_unpaid(books, YEAR, username=WHO).booked == []
    assert _costs(books, 2025, 2026) == [Decimal("650") + Decimal("500"), Decimal("650")]
    assert _drift(books, YEAR) == []
    _balanced(books)


def test_an_invoice_paid_by_a_grouped_payment_and_another_one(books):
    """A paid half by the payment of January, with B, and half in February. The amounts
    bind neither invoice to a line of January: each is spread over both accounts, and
    one accrual covers half of each. komptine asks; both accounts accrued, it books the
    rest of A and settles February's payment with it."""
    _doc(books, "a", "purchase_invoice", SUPPLIER, "2025-12-10", "1210.00")
    january = _grouped(books, ("a", "6120", "605.00"), ("b", "6110", "605.00"), order=["b", "a"])
    february = _tx(books, "2026-02-10", "-605.00", SUPPLIER)
    book_bank_transaction(books, february, "6120")
    manual_match(books, february, "a", username=WHO)
    books.commit()
    first = _accrual(books, january, "backward", account="6120")

    unpaid = {doc.document_id: doc for doc in open_items.unpaid_at_closing(books, YEAR)}
    assert sorted(unpaid) == ["a", "b"]
    assert all(f"carries accrual {first}" in doc.blocker for doc in unpaid.values())
    assert unpaid["b"].unpaid == Decimal("302.50")
    assert open_items.book_unpaid(books, YEAR, username=WHO).booked == []

    _accrual(books, january, "backward", account="6110")
    (rest,) = open_items.unpaid_at_closing(books, YEAR)
    assert (rest.document_id, rest.unpaid, rest.blocker) == ("a", Decimal("605.00"), None)
    result = open_items.book_unpaid(books, YEAR, username=WHO)
    assert result.settled == [(february, "a", Decimal("605.00"))]
    assert open_items.book_unpaid(books, YEAR, username=WHO).booked == []
    assert _costs(books, 2025, 2026) == [Decimal("1500"), Decimal("0")]
    assert _drift(books, YEAR) == []
    _balanced(books)


def test_an_accrued_payment_of_part_of_an_invoice(books):
    """Half of the invoice paid in January, accrued: book-unpaid books the other half, which
    February's payment then settles. Run again, it changes nothing."""
    (tx,) = _paid_later(books, "605.00")
    _accrual(books, tx, "backward")

    for run in range(2):
        result = open_items.book_unpaid(books, YEAR, username=WHO)
        booked = [(doc.document_id, doc.unpaid) for doc, _entry in result.booked]
        assert booked == ([("d1", Decimal("605.00"))] if run == 0 else [])
    february = _tx(books, "2026-02-10", "-605.00", SUPPLIER)
    open_items.settle(books, february, "d1", username=WHO)
    assert _costs(books, 2025, 2026) == [Decimal("1000"), Decimal("0")]
    _balanced(books)


def test_a_payout_whose_fee_alone_is_accrued_leaves_the_sale_unpaid(books):
    """A sale of December paid out in January, net of the platform's fee: the fee's accrual
    brings none of the sale into the year."""
    add_account(books, "6560", "Fees", "expense")
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-17", "121.00")
    tx = _tx(books, "2026-01-10", "118.00", CUSTOMER)
    lines = [
        JournalEntryLine("550", Decimal("118.00"), Decimal("0")),
        JournalEntryLine("6560", Decimal("3.00"), Decimal("0")),
        JournalEntryLine("703", Decimal("0"), Decimal("121.00")),
    ]
    create_journal_entry(books, "2026-01-10", "FIN", "Alpha NV", lines, bank_transaction_id=tx)
    manual_match(books, tx, "s1", username=WHO)
    books.commit()
    fee = _accrual(books, tx, "backward", account="6560")

    (sale,) = open_items.unpaid_at_closing(books, YEAR)
    assert sale.document_id == "s1" and sale.unpaid > Decimal("100")
    assert f"carries accrual {fee}" in sale.blocker and "on 703" in sale.blocker
    assert open_items.book_unpaid(books, YEAR, username=WHO).booked == []
    assert [flagged for flagged, _why in _drift(books, YEAR)] == [fee]

    _accrual(books, tx, "backward", account="703")
    assert _drift(books, YEAR) == []
    assert all(
        "carries accrual" not in (doc.blocker or "")
        for doc in open_items.unpaid_at_closing(books, YEAR)
    )


# ---------------------------------------------------------------------------
# Settling by hand, and undoing it
# ---------------------------------------------------------------------------


def test_settle_moves_a_payment_a_rule_had_booked_on_the_result(books):
    tx = _tx(books, "2026-01-15", "5445.00", CUSTOMER)
    auto_book_bank_to_account(books, year=2026, username=WHO)  # nothing open yet: 703
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "5445.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    (finding,) = open_items.inconsistencies(books)
    assert f"year-end settle {tx} s1" in finding[1] and finding[0] == "2026-01-15"

    open_items.settle(books, tx, "s1", username=WHO)

    assert _lines(books, tx_id=tx)[1][1] == "400"
    assert _balance(books, "703", start="2026-01-01") == 0
    assert open_items.inconsistencies(books) == []


def test_settle_refuses_what_cannot_settle(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    _doc(books, "other", "sale_invoice", CUSTOMER, "2026-01-02", "300.00")
    paid_out = _tx(books, "2026-01-15", "-1000.00", CUSTOMER)
    matched = _tx(books, "2026-01-16", "300.00", CUSTOMER)
    good = _tx(books, "2026-01-17", "1000.00", CUSTOMER)
    manual_match(books, matched, "other", username=WHO)
    books.commit()

    with pytest.raises(ValidationError, match="not an open item"):
        open_items.settle(books, good, "s1", username=WHO)
    open_items.book_unpaid(books, YEAR, username=WHO)
    with pytest.raises(ValidationError, match="money paid"):
        open_items.settle(books, paid_out, "s1", username=WHO)
    with pytest.raises(ValidationError, match="matched to 1 document"):
        open_items.settle(books, matched, "s1", username=WHO)
    with pytest.raises(ValidationError, match="username"):
        open_items.settle(books, good, "s1", username="")
    with pytest.raises(ValidationError, match="does not fit"):
        open_items.settle(books, good, "s1", username=WHO, amount=Decimal("1200"))

    open_items.settle(books, good, "s1", username=WHO)
    with pytest.raises(ValidationError, match="already settled"):
        open_items.settle(books, good, "s1", username=WHO)


def test_unsettle_reopens_the_invoice_with_who_and_why(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "1000.00", CUSTOMER)
    done = open_items.settle(books, tx, "s1", username=WHO)

    with pytest.raises(ValidationError):
        open_items.unsettle(books, done.id, username=WHO, reason=" ")
    open_items.unsettle(books, done.id, username=WHO, reason="paid another invoice")

    (item,) = open_items.open_items(books)
    assert item.open == Decimal("1000.00")
    row = books.execute(
        "SELECT changes FROM audit_log WHERE action = 'open_item_unsettle' "
        "AND entity_type = 'bank_transaction'"
    ).fetchone()
    assert "paid another invoice" in row["changes"]


def test_an_invoice_no_payment_settles_is_closed_with_a_reason(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)

    with pytest.raises(ValidationError):
        open_items.settle_without_payment(
            books, "s1", settled_on="2026-02-01", reason="", username=WHO
        )
    open_items.settle_without_payment(
        books, "s1", settled_on="2026-02-01", reason="set off against credit note", username=WHO
    )

    assert open_items.open_items(books) == []
    assert [i.document_id for i in open_items.open_items(books, at="2026-01-31")] == ["s1"]


def test_a_settlement_whose_payment_left_the_trade_account_is_reported(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "1000.00", CUSTOMER)
    open_items.settle(books, tx, "s1", username=WHO)
    books.execute(
        "UPDATE journal_entry_lines SET account_code = '703' WHERE account_code = '400' "
        "AND entry_id = (SELECT id FROM journal_entries WHERE bank_transaction_id = ?)",
        (tx,),
    )
    books.commit()

    (finding,) = open_items.inconsistencies(books)

    assert f"movement {tx} settles" in finding[1] and "booked on 703" in finding[1]


# ---------------------------------------------------------------------------
# What a settlement, a shared payment and a void may not leave behind
# ---------------------------------------------------------------------------


def test_settling_without_payment_needs_a_real_date_in_an_open_year(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)

    for day in ("soon", "2026-02-30", "2025-12-30"):  # no date, no such day, before it was booked
        with pytest.raises(ValidationError):
            open_items.settle_without_payment(
                books, "s1", settled_on=day, reason="set off against a credit note", username=WHO
            )
    _close(books, 2026)
    with pytest.raises(KomptineError, match="2026"):
        open_items.settle_without_payment(
            books, "s1", settled_on="2026-02-01", reason="set off", username=WHO
        )

    assert open_items.list_settlements(books) == []


def test_a_later_payment_shared_with_an_invoice_left_aside_is_left_too(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "1000.00")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-06", "500.00")
    tx = _tx(books, "2026-01-10", "1500.00", CUSTOMER)
    manual_match(books, tx, "s1", username=WHO)
    manual_match(books, tx, "s2", username=WHO)
    books.commit()

    alone = open_items.book_unpaid(books, YEAR, username=WHO, documents=["s1"])

    assert alone.booked == [] and alone.settled == []
    assert [d.document_id for d in alone.left] == ["s1"]
    assert f"movement {tx}" in alone.left[0].blocker and "also pays" in alone.left[0].blocker
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 2
    preview = open_items.book_unpaid(books, YEAR, username=WHO, documents=["s1"], dry_run=True)
    assert preview.booked == [] and [d.document_id for d in preview.left] == ["s1"]

    # Booked together, the one payment settles both.
    both = open_items.book_unpaid(books, YEAR, username=WHO)

    assert sorted(doc.document_id for doc, _entry in both.booked) == ["s1", "s2"]
    assert both.settled == [(tx, "s1", Decimal("1000.00")), (tx, "s2", Decimal("500.00"))]
    assert open_items.open_items(books) == []
    assert open_items.inconsistencies(books) == []


def test_a_later_payment_for_a_receivable_and_a_payable_is_left_to_the_human(books):
    # One receipt nets a customer's invoice against a credit note owed to us as a supplier's.
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "600.00")
    _doc(books, "c1", "credit_note_purchase_reversal", CUSTOMER, "2025-12-06", "400.00")
    tx = _tx(books, "2026-01-10", "1000.00", CUSTOMER)
    manual_match(books, tx, "s1", username=WHO)
    manual_match(books, tx, "c1", username=WHO)
    books.commit()

    result = open_items.book_unpaid(books, YEAR, username=WHO)

    assert result.booked == [] and result.settled == []
    assert sorted(d.document_id for d in result.left) == ["c1", "s1"]
    assert all("400 and 440" in d.blocker for d in result.left)
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 2


def test_an_invoice_booked_unpaid_is_not_voided_or_excluded_until_undone(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "400.00", CUSTOMER)
    open_items.settle(books, tx, "s1", username=WHO)

    with pytest.raises(ValidationError, match="booked unpaid"):
        void_document(books, "s1", reason="sent twice", username=WHO)
    books.rollback()
    with pytest.raises(ValidationError, match="booked unpaid"):
        set_not_invoice_or_assimilated(
            books, "s1", value=True, username=WHO, reason="a reminder, not an invoice"
        )
    books.rollback()

    flags = books.execute(
        "SELECT is_void, not_invoice_or_assimilated FROM documents WHERE id = 's1'"
    ).fetchone()
    assert tuple(flags) == (0, 0)
    (item,) = open_items.open_items(books)
    assert item.open == Decimal("600.00")

    # Undone in order — the settlement, then the closing entry — the invoice can go.
    (settlement,) = open_items.list_settlements(books, "s1")
    open_items.unsettle(books, settlement["id"], username=WHO, reason="invoice sent twice")
    delete_journal_entry(books, item.entry_ids[0], "invoice sent twice", deleted_by=WHO)
    books.commit()
    assert void_document(books, "s1", reason="sent twice", username=WHO)


def test_the_link_of_a_closing_entry_stays_while_the_entry_does(books):
    """Unlinked, the entry keeps its revenue with no invoice, and the invoice is unpaid again."""
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    (item,) = open_items.open_items(books)
    (entry_id,) = item.entry_ids

    held = open_items.closing_link_hold(books, entry_id, "s1")
    assert held.endswith(
        f"First delete its closing entry {entry_id} (komptine journal delete {entry_id})"
    )

    tx = _tx(books, "2026-01-10", "400.00", CUSTOMER)
    open_items.settle(books, tx, "s1", username=WHO)
    (settlement,) = open_items.list_settlements(books, "s1")
    held = open_items.closing_link_hold(books, entry_id, "s1")
    assert f"remove its settlement {settlement['id']}" in held
    assert held.index("settlement") < held.index("delete its closing entry")


def test_an_invoice_booked_by_hand_is_unlinked_until_something_rests_on_it(books):
    """An OD on 6120 / 440 linked to its invoice: the link is its writer's, until a settlement."""
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-11-10", "121.00")
    entry_id = create_journal_entry(
        books,
        "2025-11-20",
        "OD",
        "Supplier invoice P1",
        [
            JournalEntryLine("6120", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("121.00")),
        ],
    )
    books.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'p1', '121.00', '2025-11-10')",
        (entry_id,),
    )
    books.commit()
    assert open_items.closing_link_hold(books, entry_id, "p1") is None

    tx = _tx(books, "2025-12-15", "-121.00", SUPPLIER)
    open_items.settle(books, tx, "p1", username=WHO)
    assert "remove its settlement" in open_items.closing_link_hold(books, entry_id, "p1")


@pytest.fixture
def served_books(tmp_path, monkeypatch):
    """The books of ``books`` in a file database, reached by the API too."""
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from komptine.db import init_db

    db_file = tmp_path / "books.db"

    def connect():
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    init_db(conn)
    _trade(conn)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for module in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{module}.get_connection", connect)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield conn, client
    conn.close()


def test_the_api_keeps_a_settled_invoice_on_its_closing_entry(served_books):
    """Unlinked, the invoice would be booked unpaid again: 121 of revenue twice."""
    conn, client = served_books
    _doc(conn, "s1", "sale_invoice", CUSTOMER, "2025-11-10", "121.00")
    ((_doc_booked, entry_id),) = open_items.book_unpaid(conn, YEAR, username=WHO).booked
    tx = _tx(conn, "2026-01-15", "121.00", CUSTOMER)
    open_items.settle(conn, tx, "s1", username=WHO)
    conn.commit()

    answer = client.request(
        "DELETE",
        f"/journal/entries/{entry_id}/link-document/s1",
        json={"reason": "wrong document"},
    )
    assert answer.status_code == 409, answer.text
    assert "remove its settlement" in answer.json()["detail"]
    conn.commit()  # end this connection's read, to see what the route left
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM entry_document_links WHERE entry_id = ?", (entry_id,)
        ).fetchone()[0]
        == 1
    )
    assert open_items.book_unpaid(conn, YEAR, username=WHO).booked == []


def test_a_closing_entry_reclassified_keeps_its_invoice(served_books):
    """Moved from 400 to 290 by hand, the entry book_unpaid wrote still holds the revenue."""
    conn, client = served_books
    add_account(conn, "290", "Receivables after one year", "asset")
    _doc(conn, "s1", "sale_invoice", CUSTOMER, "2025-06-10", "121.00")
    ((_booked, entry_id),) = open_items.book_unpaid(conn, YEAR, username=WHO).booked
    conn.commit()
    raw = client.get(f"/journal/entries/{entry_id}?raw=true").json()
    lines = [
        {
            "account_code": "290" if line["account_code"] == "400" else line["account_code"],
            "debit": line["debit"],
            "credit": line["credit"],
        }
        for line in raw["lines"]
    ]
    moved = client.put(
        f"/journal/entries/{entry_id}",
        json={
            "date": raw["entry_date"],
            "journal_code": raw["journal_code"],
            "description": raw["description"],
            "lines": lines,
        },
    )
    assert moved.status_code == 200, moved.text

    answer = client.request(
        "DELETE", f"/journal/entries/{entry_id}/link-document/s1", json={"reason": "moved"}
    )
    assert answer.status_code == 409, answer.text
    conn.commit()
    assert open_items.book_unpaid(conn, YEAR, username=WHO).booked == []


def test_a_voided_or_excluded_invoice_is_no_open_item(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-11", "700.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "400.00", CUSTOMER, text="S1")
    open_items.settle(books, tx, "s1", username=WHO)
    # Books written before the guard, or by another hand.
    books.execute("UPDATE documents SET is_void = 1 WHERE id = 's1'")
    books.execute("UPDATE documents SET not_invoice_or_assimilated = 1 WHERE id = 's2'")
    books.commit()

    assert open_items.open_items(books, include_settled=True) == []
    (finding,) = open_items.inconsistencies(books)
    assert "document s1" in finding[1] and finding[2] == "error"


def test_a_movement_that_settles_on_one_account_is_not_moved_to_another(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "600.00")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-05", "400.00")
    _doc(books, "c1", "credit_note_purchase_reversal", SUPPLIER, "2025-12-06", "400.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    assert {i.document_id: i.account_code for i in open_items.open_items(books)} == {
        "s1": "400",
        "s2": "400",
        "c1": "440",
    }
    tx = _tx(books, "2026-01-10", "1000.00", CUSTOMER)
    open_items.settle(books, tx, "s1", username=WHO)

    with pytest.raises(ValidationError, match="already settles"):
        open_items.settle(books, tx, "c1", username=WHO)
    books.rollback()

    assert _lines(books, tx_id=tx)[1][1] == "400"
    assert [s["document_id"] for s in open_items.list_settlements(books)] == ["s1"]


def test_a_movement_split_by_hand_settles_on_each_account_with_its_own_line(books):
    """One payment for a customer's invoice and a supplier's credit note: 400 and 440."""
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-05", "600.00")
    _doc(books, "c1", "credit_note_purchase_reversal", SUPPLIER, "2025-12-06", "400.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "1000.00", CUSTOMER)
    with pytest.raises(ValidationError, match="400.00 would sit on 400 with no invoice"):
        open_items.settle(books, tx, "s1", username=WHO)

    entry_id = book_bank_transaction(books, tx, "400")
    update_journal_entry(
        books,
        entry_id,
        "2026-01-10",
        "FIN",
        "one payment, two invoices",
        [
            JournalEntryLine("550", Decimal("1000.00"), Decimal("0")),
            JournalEntryLine("400", Decimal("0"), Decimal("600.00")),
            JournalEntryLine("440", Decimal("0"), Decimal("400.00")),
        ],
    )
    books.commit()
    first = open_items.settle(books, tx, "s1", username=WHO)
    second = open_items.settle(books, tx, "c1", username=WHO)

    assert (first.amount, second.amount) == (Decimal("600.00"), Decimal("400.00"))
    assert [line[1] for line in _lines(books, tx_id=tx)] == ["550", "400", "440"]  # kept
    assert open_items.open_items(books) == []
    assert _balance(books, "400") == 0 and _balance(books, "440") == 0
    assert open_items.inconsistencies(books) == []


def test_a_movement_in_another_currency_is_put_to_the_human_dry_run_or_not(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "1000.00", CUSTOMER)
    books.execute("UPDATE bank_transactions SET currency = 'USD' WHERE id = ?", (tx,))
    books.commit()
    rows = books.execute(
        "SELECT id, tx_date, amount, entity_id, structured_comm, free_comm FROM bank_transactions"
    ).fetchall()

    plan = open_items.settlement_plan(books, rows)

    assert [i.document_id for i in plan[tx]] == ["s1"]  # candidates, never a settlement


def test_a_settlement_refused_for_a_closed_year_does_not_stop_the_run(books, monkeypatch):
    from komptine.exceptions import YearClosedError

    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-10", "1000.00", CUSTOMER)

    def closed(*_args, **_kwargs):
        raise YearClosedError(2026)

    monkeypatch.setattr(open_items, "settle", closed)

    result = auto_book_bank_to_account(books, username=WHO)

    assert result.settled == []
    (left,) = result.open_item_candidates
    assert left.bank_tx_id == tx and "2026" in left.reason
    assert _lines(books, tx_id=tx) == []


def test_an_appropriation_account_never_takes_an_unpaid_invoice(books):
    add_account(books, "793", "Loss to be carried forward", "income")
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")

    (doc,) = open_items.unpaid_at_closing(books, YEAR, accounts={"s1": "793"})

    assert "appropriat" in doc.blocker
    assert open_items.book_unpaid(books, YEAR, username=WHO, accounts={"s1": "793"}).booked == []


def test_a_copy_booked_unpaid_is_not_voided_with_the_duplicates(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-10", "1000.00", number="S1")
    open_items.book_unpaid(books, YEAR, username=WHO, documents=["s2"])

    result = dedup_void(books, username=WHO)
    books.commit()

    assert result.voided == 0
    (skipped,) = result.skipped
    assert skipped["id"] == "s2" and "booked unpaid" in skipped["reason"]
    assert [i.document_id for i in open_items.open_items(books)] == ["s2"]


# ---------------------------------------------------------------------------
# Second review: what a settlement must never move
# ---------------------------------------------------------------------------


def _vat(conn, year, quarter):
    return {code: amount for code, amount in compute_vat_return(conn, year, quarter).grids.items()}


def test_a_later_payment_that_lends_its_vat_to_another_movement_is_left_to_the_human(books):
    """Turned into a settlement, the payment carries no document any more: a movement
    that takes its implied VAT from it would lose it, in a closed year too."""
    earlier = _tx(books, "2024-06-10", "-121.00", SUPPLIER)
    book_bank_transaction(books, earlier, "6120")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "121.00")
    later = _tx(books, "2026-01-10", "-121.00", SUPPLIER)
    manual_match(books, later, "p1")
    set_implied_vat(books, earlier, later)
    books.commit()
    _close(books, 2024)
    before = _vat(books, 2024, 2)
    assert before["59"] == Decimal("21.00")

    for dry_run in (True, False):
        result = open_items.book_unpaid(books, YEAR, username=WHO, dry_run=dry_run)
        assert result.booked == [] and result.settled == []
        (left,) = result.left
        assert f"implied VAT of movement {earlier}" in left.blocker

    assert _vat(books, 2024, 2) == before
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1

    # An accrual brings the cost into the year instead, and the match stays.
    book_bank_transaction(books, later, "6120")
    _accrual(books, later, "backward")
    assert open_items.unpaid_at_closing(books, YEAR) == []
    assert _costs(books, 2025, 2026) == [Decimal("100"), Decimal("0")]
    assert _vat(books, 2024, 2) == before


def test_a_movement_that_takes_its_vat_from_another_does_not_settle(books):
    _doc(books, "p0", "purchase_invoice", SUPPLIER, "2026-02-01", "121.00")
    source = _tx(books, "2026-02-05", "-121.00", SUPPLIER)
    manual_match(books, source, "p0")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "121.00")
    open_items.book_unpaid(books, YEAR, username=WHO, documents=["p1"])
    tx = _tx(books, "2026-03-05", "-121.00", SUPPLIER)
    book_bank_transaction(books, tx, "6120")
    set_implied_vat(books, tx, source)
    books.commit()

    with pytest.raises(ValidationError, match="takes its VAT from movement"):
        open_items.settle(books, tx, "p1", username=WHO)
    assert [line[1] for line in _lines(books, tx_id=tx)] == ["6120", "550"]


def test_a_movement_from_before_the_closing_date_never_settles(books):
    """The closing entry states the invoice was unpaid that day: no earlier movement paid it."""
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00")
    open_items.book_unpaid(books, YEAR, username=WHO, documents=["s1"])
    old = _tx(books, "2024-06-10", "121.00", CUSTOMER)
    on_the_day = _tx(books, "2025-12-31", "121.00", CUSTOMER, text="late")

    for dry_run in (True, False):
        result = auto_book_bank_to_account(books, username=WHO, dry_run=dry_run)
        assert result.settled == []
        # From before the invoice, it follows its rule. From the invoice on, it may have
        # paid it — the invoice was then not unpaid — and no rule books it a second time.
        assert [b.bank_tx_id for b in result.booked] == [old]
        (asked,) = result.open_item_candidates
        assert asked.bank_tx_id == on_the_day and [d[0] for d in asked.documents] == ["s1"]

    assert books.execute("SELECT COUNT(*) FROM open_item_settlements").fetchone()[0] == 0
    for tx in (old, on_the_day):
        with pytest.raises(ValidationError, match="was unpaid on 2025-12-31"):
            open_items.settle(books, tx, "s1", username=WHO)
    assert open_items.inconsistencies(books) == []


def test_a_structured_communication_that_names_another_invoice_beats_the_amount(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00", comm="+++000/0000/00101+++")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "121.00", CUSTOMER, comm="123/4567/89002")

    for dry_run in (True, False):
        result = auto_book_bank_to_account(books, year=2026, username=WHO, dry_run=dry_run)
        assert result.settled == [] and result.booked == []
        (asked,) = result.open_item_candidates
        assert asked.bank_tx_id == tx and [d[0] for d in asked.documents] == ["s1"]
    assert _lines(books, tx_id=tx) == []


def test_an_invoice_number_that_is_not_the_invoice_s_own_beats_the_amount(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00", number="20250014")
    open_items.book_unpaid(books, YEAR, username=WHO)
    tx = _tx(books, "2026-01-15", "121.00", CUSTOMER, text="invoice 20250099")

    result = auto_book_bank_to_account(books, year=2026, username=WHO)

    assert result.settled == [] and result.booked == []
    assert [c.bank_tx_id for c in result.open_item_candidates] == [tx]


def test_a_payment_larger_than_what_is_open_does_not_sit_on_the_trade_account(books):
    """242 for an invoice booked unpaid and one of the new year: on 400 in full, the
    second half would be income never booked."""
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00")
    open_items.book_unpaid(books, YEAR, username=WHO)
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2026-01-20", "121.00")
    tx = _tx(books, "2026-02-01", "242.00", CUSTOMER)

    with pytest.raises(ValidationError, match="121.00 would sit on 400 with no invoice"):
        open_items.settle(books, tx, "s1", username=WHO)
    assert _lines(books, tx_id=tx) == []
    result = auto_book_bank_to_account(books, year=2026, username=WHO)
    assert result.settled == [] and [c.bank_tx_id for c in result.open_item_candidates] == [tx]


def test_one_payment_settles_two_invoices_booked_unpaid(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00", number="2025-014")
    _doc(books, "s2", "sale_invoice", CUSTOMER, "2025-12-12", "121.00", number="2025-015")
    open_items.book_unpaid(books, YEAR, username=WHO)
    _doc(books, "s3", "sale_invoice", CUSTOMER, "2026-01-20", "121.00", number="2026-001")
    tx = _tx(books, "2026-02-01", "242.00", CUSTOMER)

    open_items.settle(books, tx, "s1", username=WHO)
    (half,) = open_items.inconsistencies(books)
    assert half[2] == "error"
    assert f"movement {tx}" in half[1] and "242.00 on 400 and settles 121.00" in half[1]
    # What is left of it is on the trade account: no document takes it on the result.
    assert _remaining_bank_amount(books, tx, Decimal("242.00")) == 0
    candidates, _ambiguous, _reverse, _warnings = find_match_candidates(books)
    assert [c for c in candidates if c.bank_tx_id == tx] == []
    with pytest.raises(ValidationError, match="settles an open item"):
        manual_match(books, tx, "s3")

    open_items.settle(books, tx, "s2", username=WHO)
    assert open_items.inconsistencies(books) == []
    assert _balance(books, "400") == 0


def test_a_later_payment_matched_for_part_of_its_amount_is_left_to_the_human(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00")
    tx = _tx(books, "2026-01-10", "242.00", CUSTOMER)
    manual_match(books, tx, "s1")

    for dry_run in (True, False):
        result = open_items.book_unpaid(books, YEAR, username=WHO, dry_run=dry_run)
        assert result.booked == []
        (left,) = result.left
        assert f"movement {tx}" in left.blocker and "121.00 of its 242.00" in left.blocker
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 1


def test_a_closing_entry_is_not_deleted_while_a_settlement_rests_on_it(books):
    _doc(books, "s1", "sale_invoice", CUSTOMER, "2025-12-10", "121.00")
    ((_, entry_id),) = open_items.book_unpaid(books, YEAR, username=WHO).booked
    tx = _tx(books, "2026-01-15", "121.00", CUSTOMER)
    done = open_items.settle(books, tx, "s1", username=WHO)

    with pytest.raises(ValidationError) as refused:
        delete_entry_by_hand(books, entry_id, username=WHO, reason="booked by mistake")
    assert f"remove its settlement {done.id} (komptine year-end unsettle <id>)" in str(
        refused.value
    )
    with pytest.raises(ValidationError, match="books document s1 unpaid"):
        update_journal_entry(
            books,
            entry_id,
            "2025-12-31",
            "VEN",
            "moved off the trade account",
            [
                JournalEntryLine("550", Decimal("121.00"), Decimal("0")),
                JournalEntryLine("703", Decimal("0"), Decimal("121.00")),
            ],
        )
    assert open_items.open_item(books, "s1") is not None

    # Nor is the entry of the payment that settles it.
    payment = books.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (tx,)
    ).fetchone()["id"]
    with pytest.raises(ValidationError, match="is the payment of an invoice booked unpaid"):
        delete_entry_by_hand(books, payment, username=WHO, reason="booked by mistake")

    open_items.unsettle(books, done.id, username=WHO, reason="not its payment")
    delete_entry_by_hand(books, payment, username=WHO, reason="booked by mistake")
    delete_entry_by_hand(books, entry_id, username=WHO, reason="booked by mistake")
    assert open_items.open_item(books, "s1") is None


def test_a_fee_booked_unpaid_is_in_the_slips_of_the_year_it_is_paid(books):
    """281.50 is on what was paid: the settlement is the payment, the closing entry its nature."""
    add_account(books, "6150", "Fees", "expense")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "605.00")
    open_items.book_unpaid(books, YEAR, username=WHO, accounts={"p1": "6150"})
    tx = _tx(books, "2026-01-15", "-605.00", SUPPLIER)
    open_items.settle(books, tx, "p1", username=WHO)

    closing_year = compute_fiches(books, 2025)
    paid_year = compute_fiches(books, 2026)

    assert closing_year.unresolved == [] and closing_year.fiches == []
    (slip,) = paid_year.unresolved  # no identity confirmed for the payee yet
    assert (slip.name, slip.amount_eur, slip.accounts) == ("Beta SRL", Decimal("500.00"), ["6150"])
    assert slip.payments == 1


def test_a_fee_credit_note_settled_later_takes_its_vat_out_of_the_slip(books):
    """605.00 paid (500.00 + VAT), a credit note of 121.00 (100.00 + VAT) refunded: 400.00."""
    add_account(books, "6150", "Fees", "expense")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "605.00")
    _doc(books, "c1", "credit_note_purchase_reversal", SUPPLIER, "2025-12-22", "121.00")
    open_items.book_unpaid(books, YEAR, username=WHO, accounts={"p1": "6150", "c1": "6150"})
    paid = _tx(books, "2026-01-15", "-605.00", SUPPLIER)
    open_items.settle(books, paid, "p1", username=WHO)
    refund = _tx(books, "2026-01-20", "121.00", SUPPLIER)
    open_items.settle(books, refund, "c1", username=WHO)

    (slip,) = compute_fiches(books, 2026).unresolved
    assert slip.amount_eur == Decimal("400.00")


def test_a_fee_closed_without_a_payment_is_named_to_the_human(books):
    add_account(books, "6150", "Fees", "expense")
    _doc(books, "p1", "purchase_invoice", SUPPLIER, "2025-12-20", "605.00")
    open_items.book_unpaid(books, YEAR, username=WHO, accounts={"p1": "6150"})
    open_items.settle_without_payment(
        books, "p1", settled_on="2026-03-01", reason="set off against our own invoice", username=WHO
    )

    result = compute_fiches(books, 2026)

    assert result.unresolved == [] and result.fiches == []
    (warning,) = [w for w in result.warnings if "P1" in w]
    assert "Beta SRL" in warning and "605.00" in warning and "without a bank movement" in warning
