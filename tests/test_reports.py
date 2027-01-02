"""Tests for financial reports."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import (
    _apply_loss_carryforward,
    account_ledger,
    balance_sheet,
    compute_tax_provision,
    detect_account_currency,
    net_realized_current_asset_result,
    profit_and_loss,
    trial_balance,
    unmatched_report,
)


@pytest.fixture
def report_db(db_conn):
    """DB with accounts, periods, and sample entries for report tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "499", "Compte d'attente", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Opening balance
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )

    # Purchase
    create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("500"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("500")),
        ],
    )

    # Sale
    create_journal_entry(
        db_conn,
        "2025-02-10",
        "VEN",
        "Consulting",
        [
            JournalEntryLine("400", Decimal("2000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("2000")),
        ],
    )

    # Payment received
    create_journal_entry(
        db_conn,
        "2025-02-15",
        "FIN",
        "Payment from client",
        [
            JournalEntryLine("550", Decimal("2000"), Decimal("0")),
            JournalEntryLine("400", Decimal("0"), Decimal("2000")),
        ],
    )

    db_conn.commit()
    return db_conn


# --- trial_balance ---


def test_trial_balance(report_db):
    rows = trial_balance(report_db)
    assert len(rows) > 0

    # Find bank account
    bank = [r for r in rows if r.account_code == "550"][0]
    assert bank.opening_debit == Decimal("10000")
    assert bank.period_debit == Decimal("2000")  # Payment received
    assert bank.closing_debit == Decimal("12000")

    # Total debits = total credits
    total_closing_d = sum(r.closing_debit for r in rows)
    total_closing_c = sum(r.closing_credit for r in rows)
    assert total_closing_d == total_closing_c


def test_trial_balance_date_filter(report_db):
    rows = trial_balance(report_db, from_date="2025-02-01", to_date="2025-02-28")
    # Only period movements in Feb should appear
    bank = [r for r in rows if r.account_code == "550"]
    if bank:
        assert bank[0].period_debit == Decimal("2000")


def test_trial_balance_window_ending_before_the_opening_is_empty(report_db):
    """An OUV entry dated after the window end is not that window's opening.

    An XBRL opening dated the first day of the first booked year
    must not carry its 451 credit — or any other opening account — into a
    trial balance through the year before, a year with zero journal entries,
    or the TB contradicts the (empty) ledger and balance sheet.
    """
    rows = trial_balance(report_db, from_date=None, to_date="2024-12-31")
    assert rows == []


def test_trial_balance_opening_still_counts_from_its_own_date(report_db):
    """From the opening's own day onward it is part of every window."""
    rows = trial_balance(report_db, from_date=None, to_date="2025-01-01")
    bank = [r for r in rows if r.account_code == "550"][0]
    assert bank.opening_debit == Decimal("10000")
    assert bank.closing_debit == Decimal("10000")
    # A later from_date does not evict the opening either.
    rows = trial_balance(report_db, from_date="2025-02-01", to_date="2025-12-31")
    bank = [r for r in rows if r.account_code == "550"][0]
    assert bank.opening_debit == Decimal("10000")


def test_a_later_year_opens_at_the_previous_years_closing(report_db):
    """Every balance-sheet account opens at its closing of the year before.

    The opening is not the takeover OUV alone, or every year after the first
    would lose the movements of the years before it: a bank account would open 2026 at its
    1 January 2025 balance whatever 2025 had paid in. report_db: takeover OUV on
    1 January 2025 (bank 10 000), a 2 000 sale paid in, a 500 charge still owed.
    """
    for day, debit, credit, amount in (
        ("2026-03-01", "400", "700", "300"),
        ("2026-03-20", "550", "400", "300"),
    ):
        create_journal_entry(
            report_db,
            day,
            "OD",
            f"{debit} / {credit}",
            [
                JournalEntryLine(debit, Decimal(amount), Decimal("0")),
                JournalEntryLine(credit, Decimal("0"), Decimal(amount)),
            ],
        )
    report_db.commit()

    tb_2025 = {r.account_code: r for r in trial_balance(report_db, "2025-01-01", "2025-12-31")}
    tb_2026 = {r.account_code: r for r in trial_balance(report_db, "2026-01-01", "2026-12-31")}

    for code in ("550", "440", "100"):
        closed = tb_2025[code].closing_debit - tb_2025[code].closing_credit
        opened = tb_2026[code].opening_debit - tb_2026[code].opening_credit
        assert opened == closed, code
    bank = tb_2026["550"]
    assert (bank.opening_debit, bank.closing_debit) == (Decimal("12000"), Decimal("12300"))
    sheet = {r.account_code: r.balance for r in balance_sheet(report_db, "2026-12-31").assets}
    assert bank.closing_debit - bank.closing_credit == sheet["550"]

    # Result accounts restart at zero; 2025's profit (2 000 - 500) opens on 141,
    # where the balance sheet carries it, so the opening balances.
    assert (tb_2026["700"].opening_credit, tb_2026["700"].closing_credit) == (0, Decimal("300"))
    assert "6110" not in tb_2026
    assert (tb_2026["141"].opening_credit, tb_2026["141"].opening_debit) == (Decimal("1500"), 0)
    assert sum(r.opening_debit for r in tb_2026.values()) == sum(
        r.opening_credit for r in tb_2026.values()
    )
    assert sum(r.closing_debit for r in tb_2026.values()) == sum(
        r.closing_credit for r in tb_2026.values()
    )


# --- profit_and_loss ---


def test_profit_and_loss(report_db):
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    assert pnl.total_income == Decimal("2000")
    assert pnl.result_before_tax == Decimal("1500")
    assert pnl.tax_provision == Decimal("375")  # 25% of 1500
    assert pnl.total_expenses == Decimal("875")  # 500 + 375 tax
    assert pnl.net_result == Decimal("1125")  # 1500 - 375


def test_profit_and_loss_empty_period(report_db):
    pnl = profit_and_loss(report_db, "2025-07-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("0")
    assert pnl.tax_provision == Decimal("0")
    assert pnl.net_result == Decimal("0")


# --- realised current-asset result netted (752 ↔ 652) ---


def test_net_realized_current_asset_result_helper():
    # Net plus-value lands on 752, 652 zero.
    assert net_realized_current_asset_result(Decimal("1000"), Decimal("300")) == (
        Decimal("700"),
        Decimal("0"),
    )
    # Net moins-value lands on 652, 752 zero.
    assert net_realized_current_asset_result(Decimal("300"), Decimal("1000")) == (
        Decimal("0"),
        Decimal("700"),
    )
    # Exact wash -> nothing on either side.
    assert net_realized_current_asset_result(Decimal("500"), Decimal("500")) == (
        Decimal("0"),
        Decimal("0"),
    )
    # One-sided inputs pass through.
    assert net_realized_current_asset_result(Decimal("400"), Decimal("0")) == (
        Decimal("400"),
        Decimal("0"),
    )
    assert net_realized_current_asset_result(Decimal("0"), Decimal("400")) == (
        Decimal("0"),
        Decimal("400"),
    )


@pytest.fixture
def realized_db(db_conn):
    """DB with the 752/752 realised gain/loss accounts and a bank account."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "652", "Moins-values sur réalisations d'actifs circulants", "expense")
    add_account(db_conn, "752", "Plus-values sur réalisations d'actifs circulants", "income")
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("100000")),
        ],
    )
    db_conn.commit()
    return db_conn


def _book_gain(conn, amount: str):
    create_journal_entry(
        conn,
        "2025-03-01",
        "OD",
        "Plus-value réalisée",
        [
            JournalEntryLine("550", Decimal(amount), Decimal("0")),
            JournalEntryLine("752", Decimal("0"), Decimal(amount)),
        ],
    )


def _book_loss(conn, amount: str):
    create_journal_entry(
        conn,
        "2025-03-02",
        "OD",
        "Moins-value réalisée",
        [
            JournalEntryLine("652", Decimal(amount), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal(amount)),
        ],
    )


def _deposit(conn, year: int) -> None:
    """The annual accounts of ``year`` are deposited at the BNB."""
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at) VALUES (?, ?)", (year, f"{year + 1}-06-30")
    )
    conn.commit()


def test_realised_gains_and_losses_are_shown_gross(realized_db):
    """Charges and income are not netted (royal decree of 29 April 2019, art. 3:2 §2): the
    gains on 752 and the losses on 652 each show in full."""
    _book_gain(realized_db, "1000")
    _book_loss(realized_db, "300")
    realized_db.commit()

    pnl = profit_and_loss(realized_db, "2025-01-01", "2025-12-31")

    assert [r.amount for r in pnl.rows if r.account_code == "752"] == [Decimal("1000")]
    assert [r.amount for r in pnl.rows if r.account_code == "652"] == [Decimal("300")]
    assert pnl.result_before_tax == Decimal("700")
    assert pnl.total_income == Decimal("1000")
    assert pnl.total_expenses == Decimal("300") + pnl.tax_provision


def test_an_exact_wash_still_shows_both_sides(realized_db):
    _book_gain(realized_db, "500")
    _book_loss(realized_db, "500")
    realized_db.commit()

    pnl = profit_and_loss(realized_db, "2025-01-01", "2025-12-31")

    assert sorted(r.account_code for r in pnl.rows if r.account_code in ("752", "652")) == [
        "652",
        "752",
    ]
    assert pnl.result_before_tax == Decimal("0")
    assert pnl.net_result == Decimal("0")


def test_a_deposited_year_keeps_the_net_line_it_was_deposited_with(realized_db):
    """Until this rule the two were shown as one net line, and the deposits carry it: a
    year already at the BNB keeps that form, on whichever side the net falls."""
    _book_gain(realized_db, "1000")
    _book_loss(realized_db, "300")
    _deposit(realized_db, 2025)

    pnl = profit_and_loss(realized_db, "2025-01-01", "2025-12-31")

    assert [r.amount for r in pnl.rows if r.account_code == "752"] == [Decimal("700")]
    assert [r for r in pnl.rows if r.account_code == "652"] == []
    assert pnl.result_before_tax == Decimal("700")
    assert pnl.total_income == Decimal("700")


def test_a_deposited_year_with_a_net_loss_keeps_it_on_652(realized_db):
    _book_gain(realized_db, "300")
    _book_loss(realized_db, "1000")
    _deposit(realized_db, 2025)

    pnl = profit_and_loss(realized_db, "2025-01-01", "2025-12-31")

    assert [r for r in pnl.rows if r.account_code == "752"] == []
    assert [r.amount for r in pnl.rows if r.account_code == "652"] == [Decimal("700")]
    assert pnl.result_before_tax == Decimal("-700")
    assert pnl.total_income == Decimal("0")
    assert pnl.total_expenses == Decimal("700")


# --- balance_sheet ---


def test_balance_sheet(report_db):
    bs = balance_sheet(report_db, "2025-12-31")

    # Bank should have 12000 (10000 opening + 2000 payment)
    bank = [r for r in bs.assets if r.account_code == "550"]
    assert len(bank) == 1
    assert bank[0].balance == Decimal("12000")

    # Capital should be 10000
    capital = [r for r in bs.liabilities_equity if r.account_code == "100"]
    assert len(capital) == 1
    assert capital[0].balance == Decimal("10000")


def test_balance_sheet_includes_net_result(report_db):
    """Assets must equal liabilities + equity (including current-period P&L)."""
    bs = balance_sheet(report_db, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity

    # Net result grouped under 141: after-tax = 1500 - 375 = 1125
    row_141 = [r for r in bs.liabilities_equity if r.account_code == "141"]
    assert len(row_141) == 1
    assert row_141[0].balance == Decimal("1125")
    assert row_141[0].subrows is not None
    assert any("2025" in s.account_label for s in row_141[0].subrows)

    # Tax liability in 450
    row_450 = [r for r in bs.liabilities_equity if r.account_code == "450"]
    assert len(row_450) == 1
    assert row_450[0].balance == Decimal("375")


# --- account_ledger ---


def test_account_ledger(report_db):
    rows = account_ledger(report_db, "550")
    assert len(rows) >= 2  # Opening + payment

    # Running balance should be correct
    assert rows[0].debit == Decimal("10000")
    assert rows[0].balance == Decimal("10000")

    # Last row balance should be net position
    last = rows[-1]
    assert last.balance == Decimal("12000")


def test_account_ledger_date_filter(report_db):
    rows = account_ledger(report_db, "550", from_date="2025-02-01")
    assert len(rows) == 1  # Only the payment
    assert rows[0].debit == Decimal("2000")


def test_account_ledger_empty(report_db):
    rows = account_ledger(report_db, "499")
    assert len(rows) == 0


# --- unmatched_report ---


def test_unmatched_report_empty(report_db):
    result = unmatched_report(report_db)
    assert len(result.unmatched_bank_txns) == 0  # No bank txns in fixture
    assert len(result.unmatched_documents) == 0  # No documents in fixture


def test_unmatched_report_with_data(report_db):
    # Add an unmatched bank transaction
    report_db.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("BE123", "2025-03-01", "2025-03-01", "-200.00", "Random", "REF999", "b1"),
    )
    # Add an unmatched document
    report_db.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "doc_unmatched",
            "ch99",
            "purchase_invoice",
            "Vendor",
            "V-001",
            "2025-03-01",
            "165.29",
            "34.71",
            "200.00",
            "v001.pdf",
        ),
    )
    report_db.commit()

    result = unmatched_report(report_db)
    assert len(result.unmatched_bank_txns) == 1
    assert len(result.unmatched_documents) == 1


def test_report_unmatched_says_what_it_lists(report_db, monkeypatch):
    """It lists the movements not booked, never the booked ones without their document."""
    from click.testing import CliRunner

    from komptine.cli import main

    class Kept:  # the command closes its connection: the fixture's must stay open
        def __getattr__(self, name):
            return getattr(report_db, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli.get_connection", lambda *a, **k: Kept())
    run = CliRunner().invoke(main, ["report", "unmatched"])
    assert run.exit_code == 0, run.output
    assert "Bank transactions not booked: 0" in run.output
    assert "Documents allocated to no payment: 0" in run.output
    assert "not booked yet" in CliRunner().invoke(main, ["report", "unmatched", "--help"]).output


# --- Derived VAT balances (issue #6) ---


def _insert_doc(conn, doc_id, doc_type, date, excl, vat, allocated=True, tx_date=None):
    """Insert a document and optionally an allocated bank transaction.

    ``tx_date`` defaults to ``date`` (the document date) when not given.
    Bank transaction sign follows real-world conventions: purchases are
    negative (money out), sales positive (money in); credit notes reverse.
    """
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"ch_{doc_id}",
            doc_type,
            "X",
            "N",
            date,
            str(excl),
            str(vat),
            str(excl + vat),
            "f.pdf",
        ),
    )
    if allocated:
        total = excl + vat
        if doc_type in ("purchase_invoice", "credit_note_sale_reversal", "other"):
            tx_amount = -total
        else:
            tx_amount = total
        effective_tx_date = tx_date or date
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "BE",
                effective_tx_date,
                effective_tx_date,
                str(tx_amount),
                "X",
                f"bref_{doc_id}",
                "b",
            ),
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, ?)",
            (tx_id, doc_id, str(total)),
        )


def _book_purchase_for_vat(conn, doc_id, date, base, vat, *, pay_date=None, target="6110"):
    """Fully booked purchase so VAT expansion atoms feed the 411 ledger."""
    import contextlib

    from komptine.accounts import add_account

    for code, label, atype in (
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
        ("550", "Banque", "asset"),
        (target, "Charge", "expense"),
    ):
        with contextlib.suppress(Exception):
            add_account(conn, code, label, atype)
    total = base + vat
    pay_date = pay_date or date
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Supplier', 'INV', ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", date, str(base), str(vat), str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '0.21', ?, ?, '82')",
        (doc_id, str(base), str(vat)),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Supplier', ?, 'b', '550')",
        (pay_date, pay_date, str(-total), f"ref_{doc_id}"),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    create_journal_entry(
        conn,
        pay_date,
        "FIN",
        f"Bank: Supplier {doc_id}",
        [
            JournalEntryLine(target, total, Decimal("0")),
            JournalEntryLine("550", Decimal("0"), total),
        ],
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, ?)",
        (tx_id, doc_id, str(total)),
    )


def test_computed_vat_detail_foots_to_account_ledger(report_db):
    """Panel/detail total is the same figure as account_ledger (and its export)."""
    from komptine.reports import computed_vat_detail

    _book_purchase_for_vat(report_db, "p1", "2025-01-15", Decimal("100"), Decimal("21"))
    _book_purchase_for_vat(report_db, "p2", "2025-02-10", Decimal("200"), Decimal("42"))
    report_db.commit()

    detail = computed_vat_detail(report_db, "411", from_date="2025-01-01", to_date="2025-12-31")
    ledger = account_ledger(report_db, "411", from_date="2025-01-01", to_date="2025-12-31")
    assert len(detail) == len(ledger)
    assert detail[-1].running_balance == ledger[-1].balance
    assert sum(r.vat_amount for r in detail) == sum(
        (r.debit - r.credit for r in ledger), Decimal("0")
    )


def test_vat_ledger_ignores_unallocated(report_db):
    """No journal / no expansion atoms → zero balance (allocations alone are not enough)."""
    _insert_doc(
        report_db,
        "p1",
        "purchase_invoice",
        "2025-01-15",
        Decimal("100"),
        Decimal("21"),
        allocated=False,
    )
    report_db.commit()
    assert account_ledger(report_db, "411") == []


def test_vat_ledger_as_of_date(report_db):
    """The VAT ledger uses the recognition dates for its reporting window."""
    _book_purchase_for_vat(report_db, "p1", "2025-01-15", Decimal("100"), Decimal("21"))
    _book_purchase_for_vat(report_db, "p2", "2025-06-10", Decimal("200"), Decimal("42"))
    report_db.commit()

    early = account_ledger(report_db, "411", to_date="2025-03-31")
    full = account_ledger(report_db, "411", to_date="2025-12-31")
    assert early[-1].balance == Decimal("21")
    assert full[-1].balance == Decimal("63")  # 21 + 42 fully deductible on 6110


def test_computed_vat_detail_carries_document_identity(report_db):
    """Document-centric columns are filled from the pièce linked on the atom."""
    from komptine.reports import computed_vat_detail

    # p0 makes 2024 a year of the books: an invoice dated before them is counted with
    # its payment.
    _book_purchase_for_vat(report_db, "p0", "2024-02-01", Decimal("10"), Decimal("0"))
    _book_purchase_for_vat(
        report_db,
        "p1",
        "2024-12-20",
        Decimal("100"),
        Decimal("21"),
        pay_date="2025-01-05",
    )
    report_db.commit()

    # Accrual recognition stays on the document date — window must include it.
    rows = computed_vat_detail(report_db, "411", from_date="2024-01-01", to_date="2025-03-31")
    assert len(rows) == 1
    assert rows[0].tx_date == "2024-12-20"
    assert rows[0].document_date == "2024-12-20"
    assert rows[0].document_id == "p1"
    assert rows[0].supplier_or_customer == "Supplier"
    assert rows[0].source == "vat_expansion"
    assert rows[0].vat_amount == Decimal("21")
    assert rows[0].running_balance == Decimal("21")


def _seed_fx(conn):
    """Insert a USD→EUR rate and a USD-denominated, position-covered entry.

    The USD bank is covered by a mark-to-market position (positions are the
    sole source of non-EUR value): the EUR value of the USD income flows
    through the position's carrying movement (1000 USD × 0.85 = 850), not a
    year-end conversion of the journal line.
    """
    from komptine.positions import create_position

    conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source) "
        "VALUES ('USD', 'EUR', '2025-12-31', '0.85', 'test')"
    )
    add_account(conn, "512", "Banque USD", "asset")
    eid = create_journal_entry(
        conn,
        "2025-03-01",
        "FIN",
        "USD deposit",
        [
            JournalEntryLine(
                "512",
                Decimal("1000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("1000"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("1000"),
                original_currency="USD",
                original_amount=Decimal("1000"),
            ),
        ],
    )
    create_position(
        conn,
        "512",
        "USD",
        "2025-03-01",
        Decimal("1000"),
        Decimal("0.85"),
        "mark_to_market",
        journal_entry_id=eid,
    )
    conn.commit()


def test_trial_balance_position_eur(report_db):
    """TB values position-covered accounts in EUR.

    The USD bank closes at its position carrying (1000 × 0.85 = 850) — the
    balance-sheet figure — and the USD income shows its settlement-anchor
    value (850), matching the P&L.  No euro column carries a USD nominal.
    """
    _seed_fx(report_db)
    rows = trial_balance(report_db, from_date="2025-01-01", to_date="2025-12-31")
    usd_bank = [r for r in rows if r.account_code == "512"]
    assert len(usd_bank) == 1
    assert usd_bank[0].period_debit == Decimal("850.00")
    assert usd_bank[0].closing_debit - usd_bank[0].closing_credit == Decimal("850.00")
    # 700 = 2000 EUR sale + 850 USD anchor — the exact P&L figure.
    income = [r for r in rows if r.account_code == "700"]
    assert len(income) == 1
    assert income[0].period_credit - income[0].period_debit == Decimal("2850.00")


def test_profit_and_loss_fx_anchor(report_db):
    """Non-EUR income is recognised at its position-anchor value, not FXJ.

    EUR sale (2000) + USD income via the 512 position's carrying movement
    (1000 USD × 0.85 = 850) = 2850 — same figure, sourced from the register.
    """
    _seed_fx(report_db)
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    assert pnl.total_income == Decimal("2850")


def test_balance_sheet_position_carrying(report_db):
    """Balance sheet sources non-EUR accounts from position carrying (850)."""
    _seed_fx(report_db)
    bs = balance_sheet(report_db, "2025-12-31")
    usd_bank = [r for r in bs.assets if r.account_code == "512"]
    assert len(usd_bank) == 1
    assert usd_bank[0].balance == Decimal("850")


def test_pnl_cross_currency_gain(db_conn):
    """Cross-currency entry (BTC vs USD) with MtM positions produces FX gain.

    Under the position-based FX system, cross-currency gains come from the
    interplay of position carrying values and EUR cross-currency deltas.
    """
    from komptine.fx import set_yearly_reporting_rates
    from komptine.positions import create_position

    add_account(db_conn, "510", "Crypto wallet", "asset")
    add_account(db_conn, "550", "Bank USD", "asset")
    add_account(db_conn, "655", "FX loss", "expense")
    add_account(db_conn, "755", "FX gain", "income")
    # The year-end rates the company records: EUR/USD and a synthetic BTC price.
    set_yearly_reporting_rates(db_conn, 2021, Decimal("1.1326"), Decimal("50000"))

    create_journal_entry(
        db_conn,
        "2021-05-10",
        "OD",
        "Buy BTC with USD",
        [
            JournalEntryLine(
                "510",
                Decimal("0.5"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("0.5"),
            ),
            JournalEntryLine(
                "550",
                Decimal("0"),
                Decimal("20000.00"),
                original_currency="USD",
                original_amount=Decimal("20000.00"),
            ),
        ],
    )

    # MtM positions on both sides (no EUR side → ΔEUR_cross = 0).
    create_position(
        db_conn, "510", "BTC", "2021-05-10", Decimal("0.5"), Decimal("32000.00"), "mark_to_market"
    )
    create_position(
        db_conn,
        "550",
        "USD",
        "2021-05-10",
        Decimal("20000.00"),
        Decimal("0.85"),
        "mark_to_market",
    )
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2021-01-01", "2021-12-31")
    fx_rows = [r for r in pnl.rows if r.account_code in ("655", "755")]
    # With MtM: both sides revalue at year-end.  The net FX effect is the
    # EUR imbalance from converting both sides at different year-end rates.
    assert len(fx_rows) == 1


def test_pnl_same_currency_no_spurious_fx(report_db):
    """A same-year MtM position with no rate change yields no 655/755 line.

    The USD income is recognised at its anchor value (on 700); there is no
    revaluation, so no écart de conversion is emitted.
    """
    _seed_fx(report_db)
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    fx_rows = [r for r in pnl.rows if r.account_code in ("655", "755")]
    assert fx_rows == []


def test_bs_balanced_with_cross_currency(db_conn):
    """Balance sheet balances when cross-currency entries have positions."""
    from komptine.fx import set_yearly_reporting_rates
    from komptine.positions import create_position

    add_account(db_conn, "510", "Crypto wallet", "asset")
    add_account(db_conn, "550", "Bank USD", "asset")
    add_account(db_conn, "655", "FX loss", "expense")
    add_account(db_conn, "755", "FX gain", "income")
    # The year-end rates the company records: EUR/USD and a synthetic BTC price.
    set_yearly_reporting_rates(db_conn, 2021, Decimal("1.1326"), Decimal("50000"))

    create_journal_entry(
        db_conn,
        "2021-05-10",
        "OD",
        "Buy BTC with USD",
        [
            JournalEntryLine(
                "510",
                Decimal("0.5"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("0.5"),
            ),
            JournalEntryLine(
                "550",
                Decimal("0"),
                Decimal("20000.00"),
                original_currency="USD",
                original_amount=Decimal("20000.00"),
            ),
        ],
    )

    create_position(
        db_conn, "510", "BTC", "2021-05-10", Decimal("0.5"), Decimal("32000.00"), "mark_to_market"
    )
    create_position(
        db_conn,
        "550",
        "USD",
        "2021-05-10",
        Decimal("20000.00"),
        Decimal("0.85"),
        "mark_to_market",
    )
    db_conn.commit()

    bs = balance_sheet(db_conn, "2021-12-31")
    assert abs(bs.total_assets - bs.total_liabilities_equity) <= Decimal("0.01")


def test_account_ledger_native_currency(report_db):
    """Account ledger shows native currency for FX accounts (no conversion)."""
    _seed_fx(report_db)
    rows = account_ledger(report_db, "512", to_date="2025-12-31")
    assert len(rows) == 1
    assert rows[0].debit == Decimal("1000")
    assert rows[0].balance == Decimal("1000")


def test_bs_balanced_same_currency_multi_year(db_conn):
    """B/S balances when same-currency non-EUR entries span multiple years.

    Year 1: earn $10,000 (credit 700, debit 512) at rate 1.0 with MtM position.
    Year 2: no new entries, rate drops to 0.9.
    The position carrying change (1000 EUR) appears as FX loss in P&L.
    """
    from komptine.fx import set_rate
    from komptine.positions import create_position

    add_account(db_conn, "512", "Bank USD", "asset")
    add_account(db_conn, "700", "Revenue", "income")
    add_account(db_conn, "655", "FX loss", "expense")
    add_account(db_conn, "755", "FX gain", "income")

    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("1.00"), "test")
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"), "test")

    create_journal_entry(
        db_conn,
        "2024-06-01",
        "OD",
        "USD revenue",
        [
            JournalEntryLine(
                "512",
                Decimal("10000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("10000"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("10000"),
                original_currency="USD",
                original_amount=Decimal("10000"),
            ),
        ],
    )

    create_position(
        db_conn, "512", "USD", "2024-06-01", Decimal("10000"), Decimal("1.00"), "mark_to_market"
    )
    db_conn.commit()

    bs_2024 = balance_sheet(db_conn, "2024-12-31")
    assert abs(bs_2024.total_assets - bs_2024.total_liabilities_equity) <= Decimal("0.01")

    pnl_2025 = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    fx_rows = [r for r in pnl_2025.rows if r.account_code in ("655", "755")]
    assert len(fx_rows) == 1
    assert fx_rows[0].account_code == "655"
    assert fx_rows[0].amount == Decimal("1000.00")

    bs_2025 = balance_sheet(db_conn, "2025-12-31")
    assert abs(bs_2025.total_assets - bs_2025.total_liabilities_equity) <= Decimal("0.01")


def test_bs_balanced_same_currency_with_position(db_conn):
    """Position-linked entries are excluded from MtM FX revaluation.

    Ensures no double-counting when a position already handles the FX effect.
    """
    from komptine.fx import set_rate
    from komptine.positions import create_position

    add_account(db_conn, "4162", "Accrued USD interest", "asset")
    add_account(db_conn, "7500", "Interest income", "income")
    add_account(db_conn, "651", "Impairment", "expense")
    add_account(db_conn, "7562", "Reversal", "income")
    add_account(db_conn, "655", "FX loss", "expense")
    add_account(db_conn, "755", "FX gain", "income")

    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.96256"), "test")
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90000"), "test")

    entry_id = create_journal_entry(
        db_conn,
        "2024-06-30",
        "OD",
        "Interest accrual",
        [
            JournalEntryLine(
                "4162",
                Decimal("10000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("10000"),
            ),
            JournalEntryLine(
                "7500",
                Decimal("0"),
                Decimal("10000"),
                original_currency="USD",
                original_amount=Decimal("10000"),
            ),
        ],
    )

    create_position(
        db_conn,
        "4162",
        "USD",
        "2024-06-30",
        Decimal("10000"),
        Decimal("0.92"),
        "mark_to_market",
        journal_entry_id=entry_id,
    )
    db_conn.commit()

    # Position P&L handles the FX effect — MtM reval should NOT also inject.
    # 2025 P&L: position injects carrying delta (10000 × (0.90 - 0.96256) = -625.60)
    # MtM reval should NOT inject another -625.60 (would double-count).
    bs_2025 = balance_sheet(db_conn, "2025-12-31")
    assert bs_2025.total_assets == bs_2025.total_liabilities_equity


def test_detect_account_currency_single_fx(report_db):
    """Detect single non-EUR currency on an account."""
    _seed_fx(report_db)
    assert detect_account_currency(report_db, "512") == "USD"


def test_detect_account_currency_eur(report_db):
    """EUR-only accounts return None."""
    assert detect_account_currency(report_db, "550") is None


def test_detect_account_currency_empty(report_db):
    """Accounts with no entries return None."""
    add_account(report_db, "599", "Empty", "asset")
    assert detect_account_currency(report_db, "599") is None


def test_detect_account_currency_mixed(report_db):
    """I/S accounts with mixed currencies return None."""
    _seed_fx(report_db)
    # 700 already has a USD entry from _seed_fx; add a EUR entry
    create_journal_entry(
        report_db,
        "2025-04-01",
        "OD",
        "EUR adjustment",
        [
            JournalEntryLine("700", Decimal("0"), Decimal("50")),
            JournalEntryLine("550", Decimal("50"), Decimal("0")),
        ],
    )
    report_db.commit()
    assert detect_account_currency(report_db, "700") is None


def test_account_ledger_native_currency_no_convert(report_db):
    """With fx_convert=False, ledger returns native currency amounts."""
    _seed_fx(report_db)
    rows = account_ledger(report_db, "512", to_date="2025-12-31", fx_convert=False)
    assert len(rows) == 1
    # Should return the raw stored amount (1000 USD), not 850 EUR
    assert rows[0].debit == Decimal("1000")
    assert rows[0].balance == Decimal("1000")


def _insert_booked_doc(
    conn,
    doc_id,
    doc_type,
    date,
    excl,
    vat,
    vat_rate="0.21",
    vat_grid_code="82",
    bank_account_code="550",
    target_account="6110",
):
    """Insert a fully booked document: bank tx + journal entry + allocation + VAT lines."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    total = excl + vat
    is_purchase = doc_type in ("purchase_invoice", "credit_note_purchase_reversal")
    tx_amount = -total if is_purchase else total

    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            doc_id,
            f"ch_{doc_id}",
            doc_type,
            "X",
            "N",
            date,
            str(excl),
            str(vat),
            str(total),
            "f.pdf",
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, str(vat_rate), str(excl), str(vat), vat_grid_code),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("BE", date, date, str(tx_amount), "X", f"bref_{doc_id}", "b", bank_account_code),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    if float(tx_amount) > 0:
        lines = [
            JournalEntryLine(bank_account_code, abs(total), Decimal("0"), "X"),
            JournalEntryLine(target_account, Decimal("0"), abs(total), "X"),
        ]
    else:
        lines = [
            JournalEntryLine(target_account, abs(total), Decimal("0"), "X"),
            JournalEntryLine(bank_account_code, Decimal("0"), abs(total), "X"),
        ]
    entry_id = create_journal_entry(
        conn,
        date=date,
        journal_code="ACH",
        description="Bank: X",
        lines=lines,
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, "
        "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(total), entry_id),
    )
    conn.commit()
    return tx_id, entry_id


def test_bs_balanced_with_depreciation_in_year_without_pnl(db_conn):
    """B/S stays balanced when depreciation continues in years without P&L entries."""
    from komptine.fixed_assets import add_asset

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "221", "Constructions", "asset")
    add_account(db_conn, "2219", "Amort. constructions", "asset")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6302", "Dotations constructions", "expense")

    create_journal_entry(
        db_conn,
        "2021-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("100000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2021-06-01",
        "ACH",
        "Buy building",
        [
            JournalEntryLine("221", Decimal("30000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("30000")),
        ],
    )
    db_conn.commit()

    add_asset(
        db_conn,
        label="Constructions",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2021-06-01",
        acquisition_cost=Decimal("30000"),
        useful_life_years=10,
    )
    db_conn.commit()

    # 2021 has a P&L entry (purchase expense is booked).
    # 2022 and 2023 have NO P&L entries but depreciation continues.
    bs_2023 = balance_sheet(db_conn, "2023-12-31")
    assert bs_2023.total_assets == bs_2023.total_liabilities_equity


def test_bs_balanced_with_depreciation_before_first_pnl_year(db_conn):
    """B/S stays balanced when derived depreciation predates the first P&L entry year.

    2020 touches only balance-sheet accounts (opening + acquisition), yet the
    register injects a derived 2020 charge; the first journal P&L line is in
    2021. The 2020 charge must still surface as a per-year result row.
    """
    from komptine.fixed_assets import add_asset

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "221", "Constructions", "asset")
    add_account(db_conn, "2219", "Amort. constructions", "asset")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6302", "Dotations constructions", "expense")
    add_account(db_conn, "656", "Frais bancaires", "expense")

    create_journal_entry(
        db_conn,
        "2020-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("100000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2020-06-15",
        "ACH",
        "Buy building",
        [
            JournalEntryLine("221", Decimal("30000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("30000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2021-03-01",
        "OD",
        "Bank fees",
        [
            JournalEntryLine("656", Decimal("50"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("50")),
        ],
    )
    db_conn.commit()

    add_asset(
        db_conn,
        label="Constructions",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2020-06-15",
        acquisition_cost=Decimal("30000"),
        useful_life_years=10,
    )
    db_conn.commit()

    bs = balance_sheet(db_conn, "2021-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    row_141 = next(r for r in bs.liabilities_equity if r.account_code == "141")
    assert any("2020" in s.account_label for s in row_141.subrows)


def test_carried_losses_include_pre_pnl_derived_year(db_conn):
    """Losses from a derived-depreciation-only year enter the carryforward.

    2020 has journal activity on balance-sheet accounts only; its loss is
    purely the derived depreciation charge and must still be carried into
    later years' tax computation.
    """
    from komptine.fixed_assets import add_asset

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "221", "Constructions", "asset")
    add_account(db_conn, "2219", "Amort. constructions", "asset")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6302", "Dotations constructions", "expense")
    add_account(db_conn, "656", "Frais bancaires", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    create_journal_entry(
        db_conn,
        "2020-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("100000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2020-06-15",
        "ACH",
        "Buy building",
        [
            JournalEntryLine("221", Decimal("30000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("30000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2021-03-01",
        "OD",
        "Bank fees",
        [
            JournalEntryLine("656", Decimal("50"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("50")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2022-05-01",
        "VEN",
        "Revenue",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("10000")),
        ],
    )
    db_conn.commit()

    add_asset(
        db_conn,
        label="Constructions",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2020-06-15",
        acquisition_cost=Decimal("30000"),
        useful_life_years=10,
    )
    db_conn.commit()

    pnl_2022 = profit_and_loss(db_conn, "2022-01-01", "2022-12-31")
    # 2020 = derived charge only (-1639.34); 2021 = fees 50 + charge 3000.
    assert pnl_2022.carried_losses == Decimal("4689.34")


def test_bs_totals_cent_exact_despite_float_sum_tails(db_conn):
    """REAL-cast SUM tails (e.g. 0.1 + 0.2) must not show in B/S rows or totals."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "656", "Frais bancaires", "expense")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("100000")),
        ],
    )
    for month, amount in (("02", "0.10"), ("03", "0.20")):
        create_journal_entry(
            db_conn,
            f"2025-{month}-01",
            "OD",
            f"Fee {amount}",
            [
                JournalEntryLine("656", Decimal(amount), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal(amount)),
            ],
        )
    db_conn.commit()

    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    row_141 = next(r for r in bs.liabilities_equity if r.account_code == "141")
    resultat = next(s for s in row_141.subrows if "2025" in s.account_label)
    assert resultat.balance == Decimal("-0.30")
    assert resultat.balance.as_tuple().exponent == -2


def test_balance_sheet_injects_derived_vat(report_db):
    add_account(report_db, "411", "TVA à récupérer", "asset")
    _insert_booked_doc(
        report_db, "p1", "purchase_invoice", "2025-01-15", Decimal("100"), Decimal("21")
    )

    bs = balance_sheet(report_db, "2025-12-31")
    vat_row = [r for r in bs.assets if r.account_code == "411"]
    assert len(vat_row) == 1
    assert vat_row[0].balance == Decimal("21")


# --- Corporate income tax provision ---


def test_compute_tax_provision_standard():
    from komptine.reports import compute_tax_provision

    assert compute_tax_provision(Decimal("200000")) == Decimal("50000")
    assert compute_tax_provision(Decimal("1500")) == Decimal("375")


def test_compute_tax_provision_sme():
    from komptine.reports import compute_tax_provision

    # 20% on first 100k = 20000, 25% on next 100k = 25000
    assert compute_tax_provision(Decimal("200000"), is_sme=True) == Decimal("45000")
    # Under threshold: 20% flat
    assert compute_tax_provision(Decimal("80000"), is_sme=True) == Decimal("16000")
    # At threshold
    assert compute_tax_provision(Decimal("100000"), is_sme=True) == Decimal("20000")


def test_compute_tax_provision_zero_on_loss():
    from komptine.reports import compute_tax_provision

    assert compute_tax_provision(Decimal("-5000")) == Decimal("0")
    assert compute_tax_provision(Decimal("0")) == Decimal("0")
    assert compute_tax_provision(Decimal("-5000"), is_sme=True) == Decimal("0")


def test_profit_and_loss_sme(report_db):
    report_db.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('is_sme', 'true')")
    report_db.commit()
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("1500")
    assert pnl.tax_provision == Decimal("300")  # 20% of 1500
    assert pnl.net_result == Decimal("1200")


def test_profit_and_loss_loss_no_tax(report_db):
    create_journal_entry(
        report_db,
        "2025-03-01",
        "ACH",
        "Big expense",
        [
            JournalEntryLine("6110", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )
    report_db.commit()
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax < Decimal("0")
    assert pnl.tax_provision == Decimal("0")
    assert pnl.net_result == pnl.result_before_tax


def test_balance_sheet_balanced_with_tax(report_db):
    bs = balance_sheet(report_db, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


# --- loss carryforward ---


def test_apply_loss_carryforward_basic():
    taxable, consumed = _apply_loss_carryforward(Decimal("300000"), Decimal("200000"))
    assert consumed == Decimal("200000")
    assert taxable == Decimal("100000")


def test_apply_loss_carryforward_fully_shielded():
    taxable, consumed = _apply_loss_carryforward(Decimal("50000"), Decimal("200000"))
    assert consumed == Decimal("50000")
    assert taxable == Decimal("0")


def test_apply_loss_carryforward_no_losses():
    taxable, consumed = _apply_loss_carryforward(Decimal("100000"), Decimal("0"))
    assert consumed == Decimal("0")
    assert taxable == Decimal("100000")


def test_apply_loss_carryforward_loss_year():
    taxable, consumed = _apply_loss_carryforward(Decimal("-50000"), Decimal("100000"))
    assert consumed == Decimal("0")
    assert taxable == Decimal("0")


def test_apply_loss_carryforward_basketing():
    """Above EUR 1M profit, only 70% can be offset by losses."""
    taxable, consumed = _apply_loss_carryforward(Decimal("2000000"), Decimal("5000000"))
    # Max offset = 1M + 70% of (2M - 1M) = 1M + 700k = 1.7M
    assert consumed == Decimal("1700000")
    assert taxable == Decimal("300000")


def test_the_loss_limit_takes_the_rate_of_its_period():
    """40 % above EUR 1M for a period started in 2023 (art. 207 al. 5 CIR92)."""
    taxable, consumed = _apply_loss_carryforward(
        Decimal("2000000"), Decimal("5000000"), rate_above=Decimal("0.40")
    )
    assert consumed == Decimal("1400000")
    assert taxable == Decimal("600000")


def test_no_loss_limit_once_it_is_lifted():
    """A small company's first four periods (art. 207 al. 6): the whole profit is offset."""
    taxable, consumed = _apply_loss_carryforward(
        Decimal("2000000"), Decimal("5000000"), limited=False
    )
    assert consumed == Decimal("2000000")
    assert taxable == Decimal("0")


def test_apply_loss_carryforward_basketing_limited_by_available():
    """Basketing allows 1.7M offset but only 1.2M losses available."""
    taxable, consumed = _apply_loss_carryforward(Decimal("2000000"), Decimal("1200000"))
    assert consumed == Decimal("1200000")
    assert taxable == Decimal("800000")


def test_compute_tax_provision_with_carried_losses():
    # 200k profit, 200k losses → fully shielded → 0 tax
    result = compute_tax_provision(Decimal("200000"), carried_losses=Decimal("200000"))
    assert result == Decimal("0")

    # 200k profit, 100k losses → taxable = 100k → 25k tax
    result = compute_tax_provision(Decimal("200000"), carried_losses=Decimal("100000"))
    assert result == Decimal("25000")


def test_compute_tax_provision_sme_with_carried_losses():
    # 200k profit, 50k losses → taxable = 150k
    # SME: 20% on 100k + 25% on 50k = 20k + 12.5k = 32.5k
    assert compute_tax_provision(
        Decimal("200000"),
        is_sme=True,
        carried_losses=Decimal("50000"),
    ) == Decimal("32500")


@pytest.fixture
def loss_carryforward_db(db_conn):
    """DB with accumulated losses from prior years, then a profitable year."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141", "Résultat reporté", "equity")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Opening balance: company has accumulated losses of 200k
    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("250000")),
            JournalEntryLine("141", Decimal("200000"), Decimal("0")),  # debit = losses
        ],
    )

    # 2024: loss year — 80k expenses, 30k income → net = -50k
    create_journal_entry(
        db_conn,
        "2024-06-01",
        "ACH",
        "Expenses",
        [
            JournalEntryLine("6110", Decimal("80000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("80000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2024-09-01",
        "VEN",
        "Revenue",
        [
            JournalEntryLine("550", Decimal("30000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("30000")),
        ],
    )

    # 2025: profitable year — 10k expenses, 300k income → net = 290k
    create_journal_entry(
        db_conn,
        "2025-03-01",
        "ACH",
        "Small expense",
        [
            JournalEntryLine("6110", Decimal("10000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("10000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2025-06-01",
        "VEN",
        "Big revenue",
        [
            JournalEntryLine("550", Decimal("300000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("300000")),
        ],
    )

    db_conn.commit()
    return db_conn


def test_pnl_loss_carryforward_shields_tax(loss_carryforward_db):
    """2025 profit (290k) should be partially shielded by 250k carried losses."""
    pnl = profit_and_loss(loss_carryforward_db, "2025-01-01", "2025-12-31")

    # OUV 141 = -200k, 2024 loss = -50k → carried losses entering 2025 = 250k
    assert pnl.carried_losses == Decimal("250000")
    assert pnl.result_before_tax == Decimal("290000")

    # Taxable = 290k - 250k = 40k; tax = 40k * 25% = 10k
    assert pnl.tax_provision == Decimal("10000")
    assert pnl.net_result == Decimal("280000")


def test_pnl_no_loss_carryforward_when_no_prior_losses(report_db):
    """Normal case: no carried losses, tax computed on full profit."""
    pnl = profit_and_loss(report_db, "2025-01-01", "2025-12-31")
    assert pnl.carried_losses == Decimal("0")
    assert pnl.result_before_tax == Decimal("1500")
    assert pnl.tax_provision == Decimal("375")


def test_pnl_fully_shielded_by_large_losses(loss_carryforward_db):
    """2024 has a loss of 50k — carried losses (200k) fully shield it, no tax."""
    pnl = profit_and_loss(loss_carryforward_db, "2024-01-01", "2024-12-31")
    assert pnl.result_before_tax == Decimal("-50000")
    assert pnl.tax_provision == Decimal("0")


def test_balance_sheet_balanced_with_loss_carryforward(loss_carryforward_db):
    bs = balance_sheet(loss_carryforward_db, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


# --- wage breakdown adjustments ---


@pytest.fixture
def wage_db(db_conn):
    """DB with 62x entries for wage breakdown tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6200", "Rémunérations employés", "expense")
    add_account(db_conn, "6180", "Tantièmes", "expense")
    add_account(db_conn, "6210", "Cotisations ONSS patronales", "expense")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("50000")),
        ],
    )
    # Lump sum payroll booked to 6200
    create_journal_entry(
        db_conn,
        "2025-03-15",
        "FIN",
        "Exemple March",
        [
            JournalEntryLine("6200", Decimal("10000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("10000")),
        ],
    )
    db_conn.commit()
    return db_conn


def test_wage_pnl_without_redistribution(wage_db):
    """Without redistribution, P&L uses raw GL amounts."""
    pnl = profit_and_loss(wage_db, "2025-01-01", "2025-12-31")
    row_6200 = [r for r in pnl.rows if r.account_code == "6200"]
    assert len(row_6200) == 1
    assert row_6200[0].amount == Decimal("10000")


# --- pnl_by_entity ---


@pytest.fixture
def entity_pnl_db(db_conn):
    """DB with entities, bank transactions and entity-linked journal entries."""
    from komptine.entities import create_entity
    from komptine.reports import pnl_by_entity  # noqa: F401 (import sanity)

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    acme = create_entity(db_conn, "ACME Supplies", entity_type="supplier")
    globex = create_entity(db_conn, "Globex Corp", entity_type="customer")

    def _bank_tx(amount: str, entity_id: int | None) -> int:
        cur = db_conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, currency, "
            "import_batch, entity_id, account_code) "
            "VALUES ('BE00', '2025-03-01', '2025-03-01', ?, 'EUR', 'b', ?, '550')",
            (amount, entity_id),
        )
        return cur.lastrowid

    # ACME: two expense entries (300 + 200 = 500)
    for amt in ("300", "200"):
        tx = _bank_tx(f"-{amt}", acme.id)
        create_journal_entry(
            db_conn,
            "2025-03-01",
            "ACH",
            "Buy",
            [
                JournalEntryLine("6110", Decimal(amt), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal(amt)),
            ],
            bank_transaction_id=tx,
        )

    # Globex: one income entry (2000)
    tx = _bank_tx("2000", globex.id)
    create_journal_entry(
        db_conn,
        "2025-03-02",
        "VEN",
        "Sell",
        [
            JournalEntryLine("550", Decimal("2000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("2000")),
        ],
        bank_transaction_id=tx,
    )

    # Unattributed: bank tx with no entity (100 expense)
    tx = _bank_tx("-100", None)
    create_journal_entry(
        db_conn,
        "2025-03-03",
        "ACH",
        "Misc",
        [
            JournalEntryLine("6110", Decimal("100"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100")),
        ],
        bank_transaction_id=tx,
    )

    db_conn.commit()
    return db_conn


def test_pnl_by_entity_grouping(entity_pnl_db):
    from komptine.reports import pnl_by_entity

    report = pnl_by_entity(entity_pnl_db, "2025-01-01", "2025-12-31")
    by_name = {r.entity_name: r for r in report.rows}

    assert by_name["Globex Corp"].income == Decimal("2000")
    assert by_name["Globex Corp"].net == Decimal("2000")
    assert by_name["ACME Supplies"].expense == Decimal("500")
    assert by_name["ACME Supplies"].net == Decimal("-500")
    assert by_name["(unattributed)"].expense == Decimal("100")


def test_pnl_by_entity_sorted_by_abs_net(entity_pnl_db):
    from komptine.reports import pnl_by_entity

    report = pnl_by_entity(entity_pnl_db, "2025-01-01", "2025-12-31")
    abs_nets = [abs(r.net) for r in report.rows]
    assert abs_nets == sorted(abs_nets, reverse=True)
    # Globex (2000) first, then ACME (500), then unattributed (100)
    assert report.rows[0].entity_name == "Globex Corp"


def test_pnl_by_entity_reconciles_to_net_result(entity_pnl_db):
    from komptine.reports import pnl_by_entity

    report = pnl_by_entity(entity_pnl_db, "2025-01-01", "2025-12-31")
    pnl = profit_and_loss(entity_pnl_db, "2025-01-01", "2025-12-31")
    assert report.net_result == pnl.net_result
    assert report.entity_net + report.derived_adjustment == report.net_result
    # Derived adjustment here = the tax provision (no entity).
    assert report.derived_adjustment == -pnl.tax_provision


def test_pnl_by_entity_empty_period(entity_pnl_db):
    from komptine.reports import pnl_by_entity

    report = pnl_by_entity(entity_pnl_db, "2025-07-01", "2025-12-31")
    assert report.rows == []
    assert report.entity_net == Decimal("0")
    assert report.net_result == Decimal("0")


def test_pnl_by_entity_nets_out_vat(db_conn):
    """A documented expense is attributed to its entity net of recoverable VAT."""
    from komptine.entities import create_entity
    from komptine.reports import pnl_by_entity

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")

    acme = create_entity(db_conn, "ACME Supplies", entity_type="supplier")

    # Gross expense of 242 (base 200 + 21% VAT 42).
    tx = db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, currency, import_batch, "
        "entity_id, account_code, bank_ref) "
        "VALUES ('BE00', '2025-04-01', '2025-04-01', '-242', 'EUR', 'b', ?, '550', 'r1')",
        (acme.id,),
    ).lastrowid
    create_journal_entry(
        db_conn,
        "2025-04-01",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("242"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("242")),
        ],
        bank_transaction_id=tx,
    )
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
        "VALUES ('d1', 'ch1', 'purchase_invoice', 'ACME', 'N1', '2025-04-01', "
        "'200', '42', '242', 'f.pdf', ?)",
        (acme.id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('d1', '21', '200', '42', '82')"
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'd1', '242')",
        (tx,),
    )
    db_conn.commit()

    report = pnl_by_entity(db_conn, "2025-01-01", "2025-12-31")
    acme_row = next(r for r in report.rows if r.entity_name == "ACME Supplies")
    # Gross 242 less recoverable VAT 42 = 200 net expense.
    assert acme_row.expense == Decimal("200")
    assert acme_row.net == Decimal("-200")


#: Ten amounts whose SQLite REAL sum is 5499999.649999999, not 5,499,999.65.
_DRIFTING_AMOUNTS = [
    "100000.01",
    "200000.00",
    "299999.99",
    "399999.98",
    "499999.97",
    "599999.96",
    "699999.95",
    "799999.94",
    "899999.93",
    "999999.92",
]


def test_trial_balance_sums_are_exact_to_the_cent(db_conn):
    """A REAL sum drifts below the cent; the trial balance must not."""
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    for i, amount in enumerate(_DRIFTING_AMOUNTS, start=1):
        create_journal_entry(
            db_conn,
            f"2025-03-{i:02d}",
            "ACH",
            f"Purchase {i}",
            [
                JournalEntryLine("6110", Decimal(amount), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal(amount)),
            ],
        )
    db_conn.commit()
    expected = sum((Decimal(a) for a in _DRIFTING_AMOUNTS), Decimal("0"))
    (row,) = [r for r in trial_balance(db_conn) if r.account_code == "6110"]
    assert str(row.period_debit) == str(expected)
