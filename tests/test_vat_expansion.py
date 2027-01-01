"""Tests for on-the-fly VAT expansion of journal entries.

Journal entries are stored as 2-line gross (bank ↔ expense/income).
expand_entry_vat() derives the VAT split at read time from
document_vat_lines, producing base amount + 411 VAT lines.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    expand_entries_vat,
    expand_entry_vat,
    get_journal_entry,
    list_journal_entries,
    vat_expansion_adjustments,
)
from komptine.reports import (
    account_ledger,
    balance_sheet,
    profit_and_loss,
    trial_balance,
)
from komptine.vat import (
    compute_vat_accrual_comparison,
    compute_vat_return,
    vat_grid_detail,
)

D = Decimal


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def vat_db(db_conn):
    """DB with accounts, periods, and infrastructure for VAT expansion tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA à payer", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "5501", "Banque BNP", "asset")
    add_account(db_conn, "580", "Virements internes", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6120", "Fournitures", "expense")
    add_account(db_conn, "7000", "Ventes", "income")
    add_account(db_conn, "6560", "Frais bancaires", "expense")
    add_account(db_conn, "6500", "Écarts d'arrondi", "expense")

    # Opening balance
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", D("10000"), D("0")),
            JournalEntryLine("100", D("0"), D("10000")),
        ],
    )
    db_conn.commit()
    return db_conn


def _book_purchase(
    conn,
    doc_id,
    date,
    base,
    vat,
    *,
    vat_rate="0.21",
    grid_code="82",
    bank_acct="550",
    target_acct="6110",
    pay_date=None,
    allocated=None,
):
    """Insert a fully booked purchase: bank tx + entry + allocation + VAT lines.

    ``pay_date`` (default: the document date) dates the bank TX and journal
    entry — accrual-basis VAT stays on the document date.  ``allocated``
    (default: the document total) sizes the bank TX / allocation for partial
    allocations.
    """
    total = base + vat
    if pay_date is None:
        pay_date = date
    if allocated is None:
        allocated = total
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Supplier', 'INV-1', ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", date, str(base), str(vat), str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, vat_rate, str(base), str(vat), grid_code),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Supplier', ?, 'b', ?)",
        (pay_date, pay_date, str(-allocated), f"ref_{doc_id}", bank_acct),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    lines = [
        JournalEntryLine(target_acct, allocated, D("0"), "Supplier"),
        JournalEntryLine(bank_acct, D("0"), allocated, "Supplier"),
    ]

    entry_id = create_journal_entry(
        conn,
        date=pay_date,
        journal_code="ACH",
        description="Bank: Supplier",
        lines=lines,
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, "
        "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(allocated), entry_id),
    )
    conn.commit()
    return tx_id, entry_id


def _book_sale(
    conn, doc_id, date, base, vat, *, vat_rate="0.21", bank_acct="550", target_acct="7000"
):
    """Insert a fully booked sale: bank tx + entry + allocation + VAT lines."""
    total = base + vat
    rate_decimal = D(vat_rate)
    output_grid = {D("0.06"): "01", D("0.12"): "02", D("0.21"): "03"}.get(rate_decimal, "03")
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'sale_invoice', 'Customer', 'S-1', ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", date, str(base), str(vat), str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, vat_rate, str(base), str(vat), output_grid),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Customer', ?, 'b', ?)",
        (date, date, str(total), f"ref_{doc_id}", bank_acct),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    lines = [
        JournalEntryLine(bank_acct, total, D("0"), "Customer"),
        JournalEntryLine(target_acct, D("0"), total, "Customer"),
    ]
    entry_id = create_journal_entry(
        conn,
        date=date,
        journal_code="VEN",
        description="Bank: Customer",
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


def _book_credit_note(
    conn,
    doc_id,
    date,
    base,
    vat,
    *,
    doc_type="credit_note_purchase_reversal",
    vat_rate="0.21",
    bank_acct="550",
    target_acct="6110",
):
    """Insert a booked credit note (purchase reversal or sale reversal)."""
    total = base + vat
    is_purchase_cn = doc_type == "credit_note_purchase_reversal"
    tx_amount = total if is_purchase_cn else -total
    grid = "82" if is_purchase_cn else "03"

    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, 'X', 'CN-1', ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", doc_type, date, str(base), str(vat), str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, ?, ?, ?, ?)",
        (doc_id, vat_rate, str(base), str(vat), grid),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'X', ?, 'b', ?)",
        (date, date, str(tx_amount), f"ref_{doc_id}", bank_acct),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    if tx_amount > 0:
        lines = [
            JournalEntryLine(bank_acct, abs(total), D("0"), "X"),
            JournalEntryLine(target_acct, D("0"), abs(total), "X"),
        ]
    else:
        lines = [
            JournalEntryLine(target_acct, abs(total), D("0"), "X"),
            JournalEntryLine(bank_acct, D("0"), abs(total), "X"),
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


# ---------------------------------------------------------------------------
# expand_entry_vat — single entry expansion
# ---------------------------------------------------------------------------


class TestExpandEntryVat:
    """Tests for the core VAT expansion function."""

    def test_purchase_single_vat_rate(self, vat_db):
        """Purchase with 21% VAT expands to base + 411 line."""
        _, entry_id = _book_purchase(vat_db, "p1", "2025-01-15", D("100"), D("21"))
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        assert len(expanded.lines) == 3
        # Target line: base amount
        target = [ln for ln in expanded.lines if ln.account_code == "6110"]
        assert len(target) == 1
        assert target[0].debit == D("100")
        # VAT line: 411
        vat_lines = [ln for ln in expanded.lines if ln.account_code == "411"]
        assert len(vat_lines) == 1
        assert vat_lines[0].debit == D("21")
        # Bank line: unchanged gross
        bank = [ln for ln in expanded.lines if ln.account_code == "550"]
        assert len(bank) == 1
        assert bank[0].credit == D("121")

    def test_purchase_multiple_vat_rates(self, vat_db):
        """Purchase with two VAT rates produces two 411 lines."""
        doc_id = "p_multi"
        conn = vat_db
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES (?, ?, 'purchase_invoice', 'Supplier', 'INV-2', "
            "'2025-01-20', '150', '13.50', '163.50', 'f.pdf')",
            (doc_id, f"ch_{doc_id}"),
        )
        # 100 at 6% = 6 VAT, 50 at 21% = 10.50 VAT → total base=150, vat=16.50
        # Corrected: 100*1.06=106, 50*1.21=60.50 → gross=166.50
        # Let's use simpler numbers: base 100 at 21% and 50 at 6%
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.21', '100', '21', '82')",
            (doc_id,),
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.06', '50', '3', '81')",
            (doc_id,),
        )
        # Total: base=150, vat=24, gross=174
        conn.execute(
            "UPDATE documents SET amount_excl_vat='150', vat_amount='24', "
            "amount_incl_vat='174' WHERE id = ?",
            (doc_id,),
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES ('BE', '2025-01-20', '2025-01-20', '-174', 'Supplier', "
            "'ref_multi', 'b', '550')",
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        entry_id = create_journal_entry(
            conn,
            "2025-01-20",
            "ACH",
            "Bank: Supplier",
            [
                JournalEntryLine("6110", D("174"), D("0"), "Supplier"),
                JournalEntryLine("550", D("0"), D("174"), "Supplier"),
            ],
            bank_transaction_id=tx_id,
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, ?, '174', ?)",
            (tx_id, doc_id, entry_id),
        )
        conn.commit()

        entry = get_journal_entry(conn, entry_id)
        expanded = expand_entry_vat(conn, entry)

        assert len(expanded.lines) == 4  # base + 2 VAT + bank
        target = [ln for ln in expanded.lines if ln.account_code == "6110"]
        assert target[0].debit == D("150")  # sum of base amounts
        vat_lines = [ln for ln in expanded.lines if ln.account_code == "411"]
        assert len(vat_lines) == 2
        vat_amounts = sorted(ln.debit for ln in vat_lines)
        assert vat_amounts == [D("3"), D("21")]
        # Check balance: 150 + 21 + 3 = 174
        total_d = sum(ln.debit for ln in expanded.lines)
        total_c = sum(ln.credit for ln in expanded.lines)
        assert total_d == total_c == D("174")

    def test_sale_uses_451(self, vat_db):
        """Sale invoice expansion routes output VAT to 451 'TVA à payer'."""
        _, entry_id = _book_sale(vat_db, "s1", "2025-02-10", D("1000"), D("210"))
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        assert len(expanded.lines) == 3
        income = [ln for ln in expanded.lines if ln.account_code == "7000"]
        assert income[0].credit == D("1000")
        vat = [ln for ln in expanded.lines if ln.account_code == "451"]
        assert len(vat) == 1
        assert vat[0].credit == D("210")
        bank = [ln for ln in expanded.lines if ln.account_code == "550"]
        assert bank[0].debit == D("1210")

    def test_credit_note_purchase_reversal(self, vat_db):
        """Purchase credit note: positive bank tx, credit to 411."""
        _, entry_id = _book_credit_note(
            vat_db,
            "cn1",
            "2025-02-01",
            D("50"),
            D("10.50"),
            doc_type="credit_note_purchase_reversal",
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        # Bank debit (money in), target credit, VAT credit (reduces 411)
        vat = [ln for ln in expanded.lines if ln.account_code == "411"]
        assert len(vat) == 1
        assert vat[0].credit == D("10.50")
        target = [ln for ln in expanded.lines if ln.account_code == "6110"]
        assert target[0].credit == D("50")

    def test_credit_note_sale_reversal(self, vat_db):
        """Sale credit note: negative bank tx, debit to 451 (reverses output VAT)."""
        _, entry_id = _book_credit_note(
            vat_db,
            "cn2",
            "2025-03-01",
            D("200"),
            D("42"),
            doc_type="credit_note_sale_reversal",
            target_acct="7000",
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        vat = [ln for ln in expanded.lines if ln.account_code == "451"]
        assert len(vat) == 1
        assert vat[0].debit == D("42")
        target = [ln for ln in expanded.lines if ln.account_code == "7000"]
        assert target[0].debit == D("200")

    def test_no_document_stays_gross(self, vat_db):
        """Entry with no linked document stays 2-line gross."""
        vat_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES ('BE', '2025-01-20', '2025-01-20', '-50', 'Bank', "
            "'ref_fee', 'b', '550')",
        )
        tx_id = vat_db.execute("SELECT last_insert_rowid()").fetchone()[0]
        entry_id = create_journal_entry(
            vat_db,
            "2025-01-20",
            "FIN",
            "Bank: fees",
            [
                JournalEntryLine("6560", D("50"), D("0"), "Bank"),
                JournalEntryLine("550", D("0"), D("50"), "Bank"),
            ],
            bank_transaction_id=tx_id,
        )
        vat_db.commit()

        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        assert len(expanded.lines) == 2
        assert expanded.lines[0].debit == D("50")
        assert expanded.lines[1].credit == D("50")

    def test_document_without_vat_lines_stays_gross(self, vat_db):
        """Document with vat_amount but no document_vat_lines → no expansion."""
        vat_db.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES ('no_dvl', 'ch_nodvl', 'purchase_invoice', 'X', 'N', "
            "'2025-01-25', '100', '21', '121', 'f.pdf')",
        )
        vat_db.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES ('BE', '2025-01-25', '2025-01-25', '-121', 'X', "
            "'ref_nodvl', 'b', '550')",
        )
        tx_id = vat_db.execute("SELECT last_insert_rowid()").fetchone()[0]
        entry_id = create_journal_entry(
            vat_db,
            "2025-01-25",
            "ACH",
            "Bank: X",
            [
                JournalEntryLine("6110", D("121"), D("0"), "X"),
                JournalEntryLine("550", D("0"), D("121"), "X"),
            ],
            bank_transaction_id=tx_id,
        )
        vat_db.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, 'no_dvl', '121', ?)",
            (tx_id, entry_id),
        )
        vat_db.commit()

        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)

        assert len(expanded.lines) == 2  # No expansion
        assert expanded.lines[0].debit == D("121")

    def test_entry_without_bank_tx_unchanged(self, vat_db):
        """Manual journal entry (no bank_transaction_id) is never expanded."""
        entry_id = create_journal_entry(
            vat_db,
            "2025-01-15",
            "OD",
            "Manual",
            [
                JournalEntryLine("6110", D("500"), D("0")),
                JournalEntryLine("550", D("0"), D("500")),
            ],
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)
        assert expanded is entry  # Same object, no change

    def test_expanded_entry_balances(self, vat_db):
        """Expanded entries must always have debits = credits."""
        _book_purchase(vat_db, "bal1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "bal2", "2025-02-10", D("500"), D("105"))
        _book_credit_note(
            vat_db,
            "bal3",
            "2025-03-01",
            D("25"),
            D("5.25"),
            doc_type="credit_note_purchase_reversal",
        )

        from komptine.journal import list_journal_entries

        entries = list_journal_entries(vat_db, from_date="2025-01-01", to_date="2025-12-31")
        for entry in entries:
            expanded = expand_entry_vat(vat_db, entry)
            total_d = sum(ln.debit for ln in expanded.lines)
            total_c = sum(ln.credit for ln in expanded.lines)
            assert total_d == total_c, (
                f"Entry {entry.id} unbalanced after expansion: D={total_d} C={total_c}"
            )

    def test_expand_entries_vat_batch(self, vat_db):
        """expand_entries_vat expands a list of entries."""
        _book_purchase(vat_db, "b1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "b2", "2025-02-10", D("500"), D("105"))

        from komptine.journal import list_journal_entries

        entries = list_journal_entries(vat_db, from_date="2025-01-01", to_date="2025-12-31")
        expanded = expand_entries_vat(vat_db, entries)
        assert len(expanded) == len(entries)
        for e in expanded:
            if e.bank_transaction_id is not None:
                has_vat = any(ln.account_code in ("411", "451") for ln in e.lines)
                assert has_vat


def test_year_list_matches_individual_entries_in_bounded_reads(vat_db):
    # Invoice dates can precede the period that selects the payments.
    for n in range(401):
        _book_purchase(
            vat_db,
            f"year-{n}",
            "2024-12-29",
            D("100"),
            D("21"),
            pay_date=f"2025-{n % 12 + 1:02}-15",
        )
    _book_split_purchase(
        vat_db,
        [("split-a", D("100"), D("21")), ("split-b", D("50"), D("10.50"))],
        [("6120", D("60.50")), ("6110", D("121"))],
    )
    _book_sale(vat_db, "in-year", "2025-11-04", D("50"), D("10.50"))
    _book_sale(vat_db, "outside", "2026-01-01", D("50"), D("10.50"))

    raw_expected = [
        get_journal_entry(vat_db, row["id"])
        for row in vat_db.execute(
            "SELECT id FROM journal_entries WHERE entry_date >= '2025-01-01' "
            "AND entry_date <= '2025-12-31' ORDER BY entry_date, id"
        )
    ]
    expanded_expected = [expand_entry_vat(vat_db, entry) for entry in raw_expected]
    queries = []
    vat_db.set_trace_callback(queries.append)
    try:
        raw = list_journal_entries(vat_db, from_date="2025-01-01", to_date="2025-12-31")
        raw_reads = len(queries)
        expanded = expand_entries_vat(vat_db, raw)
    finally:
        vat_db.set_trace_callback(None)
    assert raw == raw_expected
    assert expanded == expanded_expected
    assert len(expanded) == 404
    assert sum(any(ln.account_code == "411" for ln in e.lines) for e in expanded) == 402
    assert raw_reads <= 3
    assert len(queries) <= 39


# ---------------------------------------------------------------------------
# vat_expansion_adjustments — batch adjustments for reports
# ---------------------------------------------------------------------------


class TestVatExpansionAdjustments:
    """Tests for the batch adjustment helper used by reports."""

    def test_single_purchase_adjustments(self, vat_db):
        _book_purchase(vat_db, "adj1", "2025-01-15", D("100"), D("21"))

        adj, d411, c411, *_ = vat_expansion_adjustments(
            vat_db,
            from_date="2025-01-01",
            to_date="2025-12-31",
        )
        assert adj["6110"] == (D("21"), D("0"))
        assert d411 == D("21")
        assert c411 == D("0")

    def test_sale_adjustments(self, vat_db):
        _book_sale(vat_db, "adj2", "2025-02-10", D("1000"), D("210"))

        adj, d411, c411, *_ = vat_expansion_adjustments(
            vat_db,
            from_date="2025-01-01",
            to_date="2025-12-31",
        )
        assert adj["7000"] == (D("0"), D("210"))
        assert c411 == D("210")

    def test_mixed_purchase_and_sale(self, vat_db):
        _book_purchase(vat_db, "mix1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "mix2", "2025-02-10", D("500"), D("105"))

        adj, d411, c411, *_ = vat_expansion_adjustments(
            vat_db,
            from_date="2025-01-01",
            to_date="2025-12-31",
        )
        assert d411 == D("21")
        assert c411 == D("105")


# ---------------------------------------------------------------------------
# Reports integration
# ---------------------------------------------------------------------------


class TestReportsWithExpansion:
    """Test that financial reports reflect VAT-expanded amounts."""

    def test_trial_balance_shows_unified_411(self, vat_db):
        """Trial balance consolidates all VAT into 411 (no separate 451)."""
        _book_purchase(vat_db, "tb1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "tb2", "2025-02-10", D("500"), D("105"))

        rows = trial_balance(vat_db, from_date="2025-01-01", to_date="2025-12-31")

        # 411 carries both purchase debit (21) and sale credit (105)
        r411 = [r for r in rows if r.account_code == "411"]
        assert len(r411) == 1
        assert r411[0].period_debit == D("21")
        assert r411[0].period_credit == D("105")

        # No separate 451 row from expansion
        r451 = [r for r in rows if r.account_code == "451"]
        assert len(r451) == 0

        # 6110 should show base (100), not gross (121)
        r6110 = [r for r in rows if r.account_code == "6110"]
        assert len(r6110) == 1
        assert r6110[0].period_debit == D("100")

        # 7000 should show base (500), not gross (605)
        r7000 = [r for r in rows if r.account_code == "7000"]
        assert len(r7000) == 1
        assert r7000[0].period_credit == D("500")

        # Trial balance must still balance
        total_d = sum(r.closing_debit for r in rows)
        total_c = sum(r.closing_credit for r in rows)
        assert total_d == total_c

    def test_pnl_shows_base_amounts(self, vat_db):
        """P&L shows base amounts (not gross) for expenses and income."""
        _book_purchase(vat_db, "pnl1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "pnl2", "2025-02-10", D("500"), D("105"))

        pnl = profit_and_loss(vat_db, "2025-01-01", "2025-12-31")
        assert pnl.result_before_tax == D("400")
        assert pnl.total_income == D("500")  # base, not 605
        assert pnl.tax_provision == D("100")  # 25% of 400
        assert pnl.total_expenses == D("200")  # 100 base + 100 tax
        assert pnl.net_result == D("300")

    def test_balance_sheet_shows_net_vat(self, vat_db):
        """Balance sheet shows net VAT as 411 (asset) or 451 (liability)."""
        _book_purchase(vat_db, "bs1", "2025-01-15", D("100"), D("21"))

        bs = balance_sheet(vat_db, "2025-12-31")

        # Only purchases → net receivable → 411 on asset side
        vat411 = [r for r in bs.assets if r.account_code == "411"]
        assert len(vat411) == 1
        assert vat411[0].balance == D("21")
        assert bs.total_assets == bs.total_liabilities_equity

    def test_balance_sheet_net_payable_shows_451(self, vat_db):
        """When output VAT > input VAT, net shows as 451 on liability side."""
        _book_purchase(vat_db, "bsm1", "2025-01-15", D("100"), D("21"))
        _book_sale(vat_db, "bsm2", "2025-02-10", D("500"), D("105"))

        bs = balance_sheet(vat_db, "2025-12-31")

        # Net = 21 - 105 = -84 → payable → 451 on liability side
        vat411 = [r for r in bs.assets if r.account_code == "411"]
        assert len(vat411) == 0
        vat451 = [r for r in bs.liabilities_equity if r.account_code == "451"]
        assert len(vat451) == 1
        assert vat451[0].balance == D("84")
        assert bs.total_assets == bs.total_liabilities_equity

    def test_account_ledger_expense_shows_base(self, vat_db):
        """Expense account ledger shows base amount, not gross."""
        _book_purchase(vat_db, "led1", "2025-01-15", D("100"), D("21"))

        rows = account_ledger(vat_db, "6110", to_date="2025-12-31")
        assert len(rows) == 1
        assert rows[0].debit == D("100")  # base, not 121

    def test_account_ledger_411(self, vat_db):
        """411 account ledger shows expansion-derived VAT rows."""
        _book_purchase(vat_db, "led411", "2025-01-15", D("100"), D("21"))

        rows = account_ledger(vat_db, "411", to_date="2025-12-31")
        assert len(rows) == 1
        assert rows[0].debit == D("21")
        assert rows[0].balance == D("21")

    def test_account_ledger_451_redirects_to_411(self, vat_db):
        """Requesting 451 ledger returns the unified 411 ledger."""
        _book_sale(vat_db, "led451", "2025-02-10", D("500"), D("105"))

        rows = account_ledger(vat_db, "451", to_date="2025-12-31")
        assert len(rows) == 1
        assert rows[0].credit == D("105")
        assert rows[0].balance == D("-105")

    def test_compute_vat_return_unchanged(self, vat_db):
        """compute_vat_return() produces same results — it reads document_vat_lines directly."""
        from komptine.vat import compute_vat_return

        _book_purchase(vat_db, "vr1", "2025-01-15", D("100"), D("21"), grid_code="82")
        _book_sale(vat_db, "vr2", "2025-02-10", D("1000"), D("210"))

        vr = compute_vat_return(vat_db, 2025, 1, "quarter")
        assert vr.grids["82"] == D("100")
        assert vr.grids["59"] == D("21")
        assert vr.grids["03"] == D("1000")
        assert vr.grids["54"] == D("210")


# ---------------------------------------------------------------------------
# Account re-class invariance
# ---------------------------------------------------------------------------


class TestReclassInvariance:
    """A pure presentation re-class (journal_entry_lines.account_code UPDATE)
    must never change the net result or break the balance-sheet equation.

    The dataset is deliberately rounding-sensitive: partial allocations at
    exactly 50% scale the document VAT to a half cent (34.77 × 0.5 = 17.385),
    and one document straddles a year boundary (invoice dated December 2025,
    paid January 2026) so its accrual-basis VAT is recognised in a period
    where the receiving account may have no gross journal rows at all.
    """

    @staticmethod
    def _snapshot(conn):
        """Per-year net result; asserts BS equation + trial balance hold."""
        cents = D("0.01")
        out = {}
        for yr in (2025, 2026):
            pnl = profit_and_loss(conn, f"{yr}-01-01", f"{yr}-12-31")
            bs = balance_sheet(conn, f"{yr}-12-31")
            assert bs.total_assets.quantize(cents) == bs.total_liabilities_equity.quantize(cents), (
                f"BS equation broken for {yr}"
            )
            tb = trial_balance(conn, from_date=f"{yr}-01-01", to_date=f"{yr}-12-31")
            tb_d = sum((r.closing_debit for r in tb), D("0"))
            tb_c = sum((r.closing_credit for r in tb), D("0"))
            assert tb_d.quantize(cents) == tb_c.quantize(cents), (
                f"Trial balance unbalanced for {yr}"
            )
            out[yr] = pnl.net_result.quantize(cents)
        return out

    def test_expense_reclass_is_result_neutral(self, vat_db):
        # Anchor: 2025 activity on 6110 so the pre-move state is clean.
        _book_purchase(vat_db, "rc0", "2025-06-01", D("100.00"), D("21.00"))
        # Year-boundary doc: invoiced Dec 2025, paid Jan 2026, allocated at
        # exactly 50% → VAT contribution 34.77 × 0.5 = 17.385 (half cent).
        _book_purchase(
            vat_db,
            "rc1",
            "2025-12-20",
            D("165.53"),
            D("34.77"),
            pay_date="2026-01-10",
            allocated=D("100.15"),
        )
        # Second TX of the same vendor, fully inside 2026, same half-cent VAT.
        _book_purchase(
            vat_db,
            "rc2",
            "2026-02-01",
            D("165.53"),
            D("34.77"),
            pay_date="2026-02-05",
            allocated=D("100.15"),
        )

        before = self._snapshot(vat_db)

        # Pure presentation re-class: move rc1's expense line to the sibling
        # expense account 6120, which has no other journal activity.
        vat_db.execute(
            "UPDATE journal_entry_lines SET account_code = '6120' "
            "WHERE account_code = '6110' AND entry_id = "
            "(SELECT journal_entry_id FROM allocations WHERE document_id = 'rc1')"
        )
        vat_db.commit()

        after = self._snapshot(vat_db)
        assert after == before


# ---------------------------------------------------------------------------
# Audit check
# ---------------------------------------------------------------------------


class TestVatExpansionAudit:
    """Tests for the VAT expansion consistency audit check."""

    def test_audit_passes_with_consistent_expansion(self, vat_db):
        from komptine.audit import _check_vat_expansion_consistency

        _book_purchase(vat_db, "aud1", "2025-01-15", D("100"), D("21"))

        result = _check_vat_expansion_consistency(vat_db)
        assert result.passed

    def test_audit_reports_no_entries(self, vat_db):
        from komptine.audit import _check_vat_expansion_consistency

        result = _check_vat_expansion_consistency(vat_db)
        assert result.passed
        assert "No entries" in result.details


# ---------------------------------------------------------------------------
# DNA (Dépenses Non Admises) — non-deductible VAT
# ---------------------------------------------------------------------------


def _record_rate(conn, code, since, rate):
    from komptine.accounts import set_vat_deductibility

    set_vat_deductibility(
        conn, code, D(rate), effective_from=since, basis="Documented business use", username="agent"
    )


def test_dated_mixed_use_matches_ledger_detail_and_return(vat_db):
    from komptine.vat import document_deductibility_rates

    add_account(vat_db, "612900", "Services", "expense")
    _, early = _book_purchase(
        vat_db, "before", "2025-03-31", D(100), D(21), target_acct="612900", pay_date="2025-04-04"
    )
    _, mixed = _book_purchase(vat_db, "mixed", "2025-04-01", D(100), D(21), target_acct="612900")
    _book_purchase(vat_db, "later", "2025-07-01", D(100), D(21), target_acct="612900")
    _record_rate(vat_db, "612900", "2025-04-01", "0.5")
    _record_rate(vat_db, "612900", "2025-07-01", "0.25")

    cache = {}
    assert [compute_vat_return(vat_db, 2025, q, _cache=cache).grids["59"] for q in (2, 1, 3)] == [
        D("10.50"),
        D(21),
        D("5.25"),
    ]
    assert [item.grid_contribution for item in vat_grid_detail(vat_db, 2025, 2, "59")] == [
        D("10.50")
    ]
    rates = document_deductibility_rates(vat_db)
    assert rates[early, "before"] == D(1)
    assert rates[mixed, "mixed"] == D("0.5")
    entry = expand_entry_vat(vat_db, get_journal_entry(vat_db, mixed))
    debits = {line.account_code: line.debit for line in entry.lines if line.debit}
    assert debits == {"612900": D("110.50"), "411": D("10.50")}
    assert vat_expansion_adjustments(vat_db)[1] == D("36.75")
    comparison = compute_vat_accrual_comparison(vat_db)
    assert comparison.accrual_total == D("-36.75")
    assert comparison.cash_total == D("-26.25")


def test_future_confirmation_cannot_hide_a_late_paid_invoice(vat_db):
    from komptine.audit import _check_vat_cap_inheritance

    add_account(vat_db, "613190", "Services", "expense")
    _book_purchase(
        vat_db, "before", "2025-03-31", D(100), D(21), target_acct="613190", pay_date="2025-04-04"
    )
    _record_rate(vat_db, "613190", "2025-04-01", "0.5")
    assert not _check_vat_cap_inheritance(vat_db, year=2025).passed
    _record_rate(vat_db, "613190", "2025-03-31", "0")
    assert _check_vat_cap_inheritance(vat_db, year=2025).passed


def test_mixed_use_does_not_change_income_tax_deductibility(vat_db):
    from komptine.reports import dna_report

    _book_purchase(vat_db, "invoice", "2025-04-02", D("100"), D("21"))
    _record_rate(vat_db, "6110", "2025-04-01", "0.5")
    report = dna_report(vat_db, 2025, include_tax_provision=False)
    row = next(r for r in report.rows if r.account_code == "6110")
    assert row.vat_deductibility_pct == D("0.5")
    assert row.expense_amount == row.deductible_amount == D("110.50")
    assert row.income_deductibility_pct == D("1")


def test_dated_mixed_use_reverse_charge_keeps_the_unrecovered_tax_in_cost(vat_db):
    _, entry_id = _book_purchase(
        vat_db, "service", "2025-04-02", D("100"), D("0"), vat_rate="0", grid_code="88"
    )
    _record_rate(vat_db, "6110", "2025-04-01", "0.5")
    grids = compute_vat_return(vat_db, 2025, 2).grids
    assert (grids["55"], grids["59"], grids["71"]) == (D(21), D("10.50"), D("10.50"))
    entry = expand_entry_vat(vat_db, get_journal_entry(vat_db, entry_id))
    amounts = {line.account_code: line.debit - line.credit for line in entry.lines}
    assert amounts == {"6110": D("110.50"), "451": D("-10.50"), "550": D("-100")}
    assert vat_expansion_adjustments(vat_db)[2] == D("10.50")


def test_dated_mixed_use_scales_only_its_share_of_a_split(vat_db):
    _record_rate(vat_db, "6110", "2025-01-01", "0.50")
    _book_split_purchase(
        vat_db,
        [("mixed", D("100"), D("21")), ("other", D("200"), D("42"))],
        [("6110", D("121")), ("6120", D("242"))],
    )
    assert compute_vat_return(vat_db, 2025, 2).grids["59"] == D("52.50")
    assert vat_expansion_adjustments(vat_db)[1] == D("52.50")


class TestDnaVatNonDeductible:
    """DNA accounts (6130-6133, 6135) should not have VAT expanded into 411."""

    def test_expand_entry_vat_skips_dna_account(self, vat_db):
        """expand_entry_vat returns entry unchanged for DNA expense accounts."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _, entry_id = _book_purchase(
            vat_db, "dna1", "2025-01-15", D("100"), D("21"), target_acct="6130"
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)
        # Should be unchanged — no 411 line added
        assert len(expanded.lines) == 2
        acct_codes = {ln.account_code for ln in expanded.lines}
        assert "411" not in acct_codes
        # Full gross (121) stays on 6130
        dna_line = [ln for ln in expanded.lines if ln.account_code == "6130"][0]
        assert dna_line.debit == D("121")

    def test_expand_entry_vat_normal_for_6134(self, vat_db):
        """6134 (transport) has full VAT deductibility — expansion works normally."""
        add_account(vat_db, "6134", "Frais de déplacement", "expense")
        _, entry_id = _book_purchase(
            vat_db, "t6134", "2025-01-15", D("200"), D("42"), target_acct="6134"
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)
        # Should be expanded — 411 line present
        acct_codes = {ln.account_code for ln in expanded.lines}
        assert "411" in acct_codes
        vat_line = [ln for ln in expanded.lines if ln.account_code == "411"][0]
        assert vat_line.debit == D("42")

    def test_vat_expansion_adjustments_excludes_dna(self, vat_db):
        """vat_expansion_adjustments produces no 411 for DNA accounts."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_purchase(vat_db, "dna_adj", "2025-01-15", D("100"), D("21"), target_acct="6130")
        adj, d411, c411, *_ = vat_expansion_adjustments(vat_db)
        # No 411 adjustment for DNA
        assert d411 == D("0")
        assert c411 == D("0")
        # No debit reduction on 6130 either
        assert "6130" not in adj

    def test_expand_entry_vat_partial_deductibility_6140(self, vat_db):
        """6140 (gas) has 35% VAT deductibility — only 35% goes to 411."""
        add_account(vat_db, "6140", "Carburant", "expense")
        _, entry_id = _book_purchase(
            vat_db, "gas1", "2025-01-15", D("100"), D("21"), target_acct="6140"
        )
        entry = get_journal_entry(vat_db, entry_id)
        expanded = expand_entry_vat(vat_db, entry)
        acct_codes = {ln.account_code for ln in expanded.lines}
        assert "411" in acct_codes
        # 411 line: 21 * 0.35 = 7.35
        vat_line = [ln for ln in expanded.lines if ln.account_code == "411"][0]
        assert vat_line.debit == D("7.35")
        # Expense line: 100 (base) + 13.65 (non-deductible VAT) = 113.65
        exp_line = [ln for ln in expanded.lines if ln.account_code == "6140"][0]
        assert exp_line.debit == D("113.65")

    def test_vat_expansion_adjustments_partial_6140(self, vat_db):
        """vat_expansion_adjustments applies 35% deductibility for 6140."""
        add_account(vat_db, "6140", "Carburant", "expense")
        _book_purchase(vat_db, "gas_adj", "2025-01-15", D("100"), D("21"), target_acct="6140")
        adj, d411, c411, *_ = vat_expansion_adjustments(vat_db)
        # 411 should be 35% of 21 = 7.35
        assert d411 == D("7.35")
        # Expense debit reduction is also 7.35 (only the deductible portion split out)
        assert adj["6140"] == (D("7.35"), D("0"))

    def test_dna_report(self, vat_db):
        """dna_report computes income deductibility breakdown per DNA account."""
        from komptine.reports import dna_report

        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        add_account(vat_db, "6140", "Carburant", "expense")

        # Restaurant: base 100, VAT 21, total 121 → 0% VAT ded, 69% income ded
        _book_purchase(vat_db, "dna_r", "2025-01-15", D("100"), D("21"), target_acct="6130")
        # Gas: base 100, VAT 21, total 121 → 35% VAT ded, 50% income ded
        _book_purchase(vat_db, "dna_g", "2025-02-10", D("100"), D("21"), target_acct="6140")

        report = dna_report(vat_db, 2025)
        assert report.year == 2025
        assert len(report.rows) == 2

        r6130 = next(r for r in report.rows if r.account_code == "6130")
        # 6130: 0% VAT ded → full 121 stays on expense
        assert r6130.expense_amount == D("121.00")
        assert r6130.income_deductibility_pct == D("0.69")
        assert r6130.deductible_amount == D("83.49")
        assert r6130.non_deductible_amount == D("37.51")

        r6140 = next(r for r in report.rows if r.account_code == "6140")
        # 6140: 35% VAT ded → 121 - 7.35 = 113.65 on expense
        assert r6140.expense_amount == D("113.65")
        assert r6140.income_deductibility_pct == D("0.50")
        assert r6140.deductible_amount == D("56.82")  # 113.65 * 0.50 = 56.825 → 56.82
        assert r6140.non_deductible_amount == D("56.83")

        assert report.total_non_deductible == D("94.34")

    def test_dna_report_6134_third_party_transport_fully_deductible(self, vat_db):
        """6134 (air/rail/transit/taxi) is 100% income- AND VAT-deductible.

        Art. 66 CIR92 caps the cost of *using* a passenger car the taxpayer
        disposes of; buying a transport service from a carrier is not such a
        cost. The account stays listed in DNA_INCOME_DEDUCTIBILITY (at 1) so it
        still surfaces in the report for review, with a zero add-back.
        """
        from komptine.reports import dna_report

        add_account(vat_db, "6134", "Frais de déplacement / transports", "expense")
        _book_purchase(vat_db, "dna_t", "2025-03-05", D("100"), D("21"), target_acct="6134")

        report = dna_report(vat_db, 2025)
        row = next(r for r in report.rows if r.account_code == "6134")
        # 100% VAT deductible → the whole 21 splits out to 411, expense is the base
        assert row.expense_amount == D("100.00")
        assert row.vat_deductibility_pct == D("1")
        assert row.income_deductibility_pct == D("1")
        assert row.deductible_amount == D("100.00")
        assert row.non_deductible_amount == D("0.00")

    def test_dna_report_6145_hire_car_capped(self, vat_db):
        """6145 (short-term passenger-car rental) takes the art. 66 floor: 50%/35%."""
        from komptine.reports import dna_report

        add_account(vat_db, "6145", "Location de voitures court terme", "expense")
        _book_purchase(vat_db, "dna_hire", "2025-04-01", D("100"), D("21"), target_acct="6145")

        report = dna_report(vat_db, 2025)
        row = next(r for r in report.rows if r.account_code == "6145")
        # 35% VAT deductible → 121 - 7.35 = 113.65 stays on the expense
        assert row.expense_amount == D("113.65")
        assert row.vat_deductibility_pct == D("0.35")
        assert row.income_deductibility_pct == D("0.50")
        assert row.non_deductible_amount == D("56.83")


# ---------------------------------------------------------------------------
# Split entries — apportioning documents across several counterpart lines
#
# ---------------------------------------------------------------------------


def _book_split_purchase(
    conn,
    doc_specs,
    line_specs,
    *,
    date="2025-06-01",
    bank_acct="550",
    grid_code="82",
):
    """Book one bank TX whose counterpart is split over several accounts.

    *doc_specs* is ``[(doc_id, base, vat)]`` — each becomes a document with a
    single 21% VAT line on *grid_code*, allocated in full to the transaction.
    *line_specs* is ``[(account_code, gross debit)]`` — the entry's counterpart
    lines, stored gross the way komptine books them.
    """
    total = sum(gross for _acct, gross in line_specs)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Supplier', ?, 'b', ?)",
        (date, date, str(-total), f"ref_split_{date}_{total}", bank_acct),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    lines = [JournalEntryLine(acct, gross, D("0"), "Supplier") for acct, gross in line_specs]
    lines.append(JournalEntryLine(bank_acct, D("0"), total, "Supplier"))
    entry_id = create_journal_entry(
        conn,
        date=date,
        journal_code="ACH",
        description="Bank: Supplier (split)",
        lines=lines,
        bank_transaction_id=tx_id,
    )

    for doc_id, base, vat in doc_specs:
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES (?, ?, 'purchase_invoice', 'Supplier', ?, ?, ?, ?, ?, 'f.pdf')",
            (doc_id, f"ch_{doc_id}", doc_id, date, str(base), str(vat), str(base + vat)),
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.21', ?, ?, ?)",
            (doc_id, str(base), str(vat), grid_code),
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
            (tx_id, doc_id, str(base + vat), entry_id),
        )
    conn.commit()
    return tx_id, entry_id


class TestApportionDocumentWeights:
    """Unit tests for the apportionment rule itself."""

    def test_single_line_returns_empty(self):
        """One expandable line takes every document whole — no weights needed."""
        from komptine.journal import apportion_document_weights

        assert apportion_document_weights([("a", D("121"))], [("d1", D("121"))]) == {}

    def test_pro_rata_when_nothing_binds(self):
        """No amount equality: every line carries its share of every document."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights(
            [("a", D("75")), ("b", D("25"))], [("d1", D("60")), ("d2", D("40"))]
        )
        assert weights[("a", "d1")] == D("0.75")
        assert weights[("b", "d1")] == D("0.25")
        assert weights[("a", "d2")] == D("0.75")
        assert weights[("b", "d2")] == D("0.25")

    def test_exact_amount_binds_document_to_line(self):
        """A document equal to exactly one line funds that line alone."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights([("a", D("100")), ("b", D("40"))], [("d1", D("100"))])
        assert weights[("a", "d1")] == D("1")
        assert weights[("b", "d1")] == D("0")

    def test_ambiguous_amount_does_not_bind(self):
        """Two lines share the document's amount — a coincidence never decides."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights([("a", D("50")), ("b", D("50"))], [("d1", D("50"))])
        assert weights[("a", "d1")] == D("0.5")
        assert weights[("b", "d1")] == D("0.5")

    def test_bound_line_is_excluded_from_the_pro_rata_remainder(self):
        """Once bound, a line shares in no other document."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights(
            [("a", D("100")), ("b", D("60")), ("c", D("40"))],
            [("d1", D("100")), ("d2", D("100"))],
        )
        assert weights[("a", "d1")] == D("1")
        assert weights[("a", "d2")] == D("0")
        assert weights[("b", "d2")] == D("0.6")
        assert weights[("c", "d2")] == D("0.4")

    def test_zero_valued_lines_split_equally(self):
        """Pro rata is undefined at zero — split rather than drop the document."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights([("a", D("0")), ("b", D("0"))], [("d1", D("121"))])
        assert weights[("a", "d1")] + weights[("b", "d1")] == D("1")

    def test_every_document_is_distributed_in_full(self):
        """Whatever the shape, each document's weights sum to exactly 1."""
        from komptine.journal import apportion_document_weights

        lines = [("a", D("28000.00")), ("b", D("2200.00")), ("c", D("4300.00"))]
        docs = [("d1", D("26500.00")), ("d2", D("8000.00"))]
        weights = apportion_document_weights(lines, docs)
        for doc_id, _amount in docs:
            assert sum(weights[(key, doc_id)] for key, _ in lines) == D("1")


class TestSplitEntryExpansion:
    """A bank entry splitting its counterpart over several accounts."""

    def test_split_entry_still_nets_to_the_cash_leg(self, vat_db):
        """The whole point: expansion must not multiply base and VAT by n."""
        _, entry_id = _book_split_purchase(
            vat_db,
            [("sp_a", D("100"), D("21")), ("sp_b", D("200"), D("42"))],
            [("6110", D("121")), ("6120", D("242"))],
        )
        expanded = expand_entry_vat(vat_db, get_journal_entry(vat_db, entry_id))

        total_d = sum(ln.debit for ln in expanded.lines)
        total_c = sum(ln.credit for ln in expanded.lines)
        assert total_d == total_c == D("363")

        # Both documents are 21%, so each gross line simply loses its own VAT.
        by_acct = {}
        for ln in expanded.lines:
            by_acct.setdefault(ln.account_code, D("0"))
            by_acct[ln.account_code] += ln.debit
        assert by_acct["6110"] == D("100")
        assert by_acct["6120"] == D("200")
        assert by_acct["411"] == D("63")  # 21 + 42, counted ONCE

    def test_document_matching_a_line_exactly_is_bound_to_it(self, vat_db):
        """The invoice funds its own account; the carved-out extra stays gross."""
        _, entry_id = _book_split_purchase(
            vat_db,
            [("sp_bind", D("1000"), D("210"))],
            [("6110", D("1210")), ("6120", D("50"))],
        )
        expanded = expand_entry_vat(vat_db, get_journal_entry(vat_db, entry_id))

        by_acct = {}
        for ln in expanded.lines:
            by_acct.setdefault(ln.account_code, D("0"))
            by_acct[ln.account_code] += ln.debit
        assert by_acct["6110"] == D("1000")
        assert by_acct["411"] == D("210")
        # Undocumented remainder — no VAT smeared onto it.
        assert by_acct["6120"] == D("50")
        assert sum(ln.debit for ln in expanded.lines) == D("1260")

    def test_per_line_deductibility(self, vat_db):
        """A split entry may mix a deductible line with a fully capped one."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _, entry_id = _book_split_purchase(
            vat_db,
            [("sp_dna", D("100"), D("21")), ("sp_ok", D("100"), D("21"))],
            [("6110", D("121")), ("6130", D("121"))],
        )
        expanded = expand_entry_vat(vat_db, get_journal_entry(vat_db, entry_id))

        by_acct = {}
        for ln in expanded.lines:
            by_acct.setdefault(ln.account_code, D("0"))
            by_acct[ln.account_code] += ln.debit
        # 6110 expands; 6130 (0% deductible) keeps its gross and derives no VAT.
        assert by_acct["6110"] == D("100")
        assert by_acct["6130"] == D("121")
        assert by_acct["411"] == D("21")
        assert sum(ln.debit for ln in expanded.lines) == D("242")

    def test_aggregate_adjustments_count_the_vat_once(self, vat_db):
        """vat_expansion_adjustments must not fan out over the split lines."""
        _book_split_purchase(
            vat_db,
            [("sp_agg", D("300"), D("63"))],
            [("6110", D("242")), ("6120", D("121"))],
        )
        adj, d411, c411, *_ = vat_expansion_adjustments(vat_db)

        assert d411 == D("63")
        assert c411 == D("0")
        # Each account is reduced by its own share only — never by the whole VAT.
        assert adj["6110"][0] == D("42")
        assert adj["6120"][0] == D("21")

    def test_trial_balance_keeps_split_lines_positive(self, vat_db):
        """Over-deduction must not drive split accounts negative."""
        _book_split_purchase(
            vat_db,
            [("sp_tb", D("300"), D("63"))],
            [("6110", D("242")), ("6120", D("121"))],
        )
        rows = {r.account_code: r for r in trial_balance(vat_db, "2025-01-01", "2025-12-31")}
        assert rows["6110"].closing_debit == D("200")
        assert rows["6120"].closing_debit == D("100")

    def test_account_ledger_uses_the_line_share(self, vat_db):
        """The per-account ledger sees one line — it must still net only its own VAT."""
        _book_split_purchase(
            vat_db,
            [("sp_led", D("300"), D("63"))],
            [("6110", D("242")), ("6120", D("121"))],
        )
        rows = account_ledger(vat_db, "6120", "2025-01-01", "2025-12-31")
        assert sum(r.debit for r in rows) == D("100")

    def test_single_line_entries_are_untouched(self, vat_db):
        """Ordinary entries must expand exactly as before apportionment existed."""
        from komptine.journal import split_entry_document_weights

        _book_purchase(vat_db, "sp_plain", "2025-03-01", D("100"), D("21"))
        assert split_entry_document_weights(vat_db) == {}
        adj, d411, _c411, *_ = vat_expansion_adjustments(vat_db)
        assert d411 == D("21")
        assert adj["6110"][0] == D("21")

    def test_accrual_net_base_uses_the_line_share(self, vat_db):
        """year_close sizes accruals from the expanded line — the one money path.

        On a split entry the net base of an account must be its line's own net, not
        the whole transaction's documented base.
        """
        from komptine.year_close import preview_accrual

        tx_id, _entry_id = _book_split_purchase(
            vat_db,
            [("sp_accr", D("300"), D("63"))],
            [("6110", D("242")), ("6120", D("121"))],
        )
        for account, net in (("6110", "200.00"), ("6120", "100.00")):
            preview = preview_accrual(vat_db, tx_id, "forward", D("100"), account)
            assert (preview["net_base"], preview["deferred_amount"]) == (net, net)


class TestSubsetBinding:
    """A document may fund several lines at once.

    A payment to one supplier can carry an interest+penalty invoice whose total
    equals 650 + 657 combined but no single line: single-line matching alone
    would leave it to pro rata, which smears the *other* invoices' VAT onto the two
    VAT-free financial-charge lines.
    """

    def test_document_binds_to_an_exact_subset(self):
        """6,200.00 = 2,700.00 + 3,500.00 binds to exactly those two lines."""
        from komptine.journal import apportion_document_weights

        lines = [
            ("611", D("28000.00")),
            ("220", D("2200.00")),
            ("221", D("4300.00")),
            ("650", D("2700.00")),
            ("657", D("3500.00")),
        ]
        docs = [("A", D("26500.00")), ("B", D("8000.00")), ("C", D("6200.00"))]
        weights = apportion_document_weights(lines, docs)

        # C funds only the interest/penalty pair, split by their own amounts.
        assert weights[("650", "C")] == D("2700.00") / D("6200.00")
        assert weights[("657", "C")] == D("3500.00") / D("6200.00")
        for acct in ("611", "220", "221"):
            assert weights[(acct, "C")] == D("0")
        # A and B then split only the three works lines.
        for doc in ("A", "B"):
            assert weights[("650", doc)] == D("0")
            assert weights[("657", doc)] == D("0")
            assert sum(weights[(a, doc)] for a in ("611", "220", "221")) == D("1")

    def test_single_line_match_wins_over_a_larger_combination(self):
        """Smallest set first — a line-sized document never binds to a pair."""
        from komptine.journal import apportion_document_weights

        weights = apportion_document_weights(
            [("a", D("100")), ("b", D("60")), ("c", D("40"))], [("d1", D("100"))]
        )
        assert weights[("a", "d1")] == D("1")
        assert weights[("b", "d1")] == D("0")
        assert weights[("c", "d1")] == D("0")

    def test_ambiguous_subset_falls_back_to_pro_rata(self):
        """Two different pairs reach the total — no binding, pro rata decides."""
        from komptine.journal import apportion_document_weights

        lines = [("a", D("30")), ("b", D("70")), ("c", D("40")), ("d", D("60"))]
        weights = apportion_document_weights(lines, [("d1", D("100"))])
        # 30+70 and 40+60 both make 100 → ambiguous.
        assert weights[("a", "d1")] == D("30") / D("200")
        assert weights[("b", "d1")] == D("70") / D("200")

    def test_vat_free_document_keeps_its_lines_gross(self, vat_db):
        """That shape end to end: no VAT bleeds onto the charge lines."""
        add_account(vat_db, "650", "Charges des dettes", "expense")
        add_account(vat_db, "657", "Indemnités", "expense")
        _, entry_id = _book_split_purchase(
            vat_db,
            [("m_works", D("1000"), D("210")), ("m_interest", D("500"), D("0"))],
            [("6110", D("1210")), ("650", D("200")), ("657", D("300"))],
        )
        expanded = expand_entry_vat(vat_db, get_journal_entry(vat_db, entry_id))

        by_acct = {}
        for ln in expanded.lines:
            by_acct.setdefault(ln.account_code, D("0"))
            by_acct[ln.account_code] += ln.debit
        # 500 = 200 + 300 → the VAT-free document binds to the two charge lines.
        assert by_acct["650"] == D("200")
        assert by_acct["657"] == D("300")
        assert by_acct["6110"] == D("1000")
        assert by_acct["411"] == D("210")
        assert sum(ln.debit for ln in expanded.lines) == D("1710")


class TestReturnDeductibilityPerLine:
    """The VAT return resolves deductibility per line, like the ledger.

    ``compute_vat_return`` does not read one ``dna_account`` per *entry* — the
    first counterpart line whose 4-character prefix is capped — or a split
    entry would declare one line's rate for every document on it, and the computed
    return would drift from the trial balance of the same books.
    """

    def test_return_matches_the_expansion_on_a_split_entry(self, vat_db):
        """Grid 59 must equal the 411 the accounts derive from the same entry."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_split_purchase(
            vat_db,
            [("sp_dna", D("100"), D("21")), ("sp_ok", D("100"), D("21"))],
            [("6110", D("121")), ("6130", D("121"))],
        )
        grids = compute_vat_return(vat_db, 2025, 2).grids
        _adj, d411, _c411, *_ = vat_expansion_adjustments(vat_db)

        # Both bases are declared. The two invoices are indistinguishable (same
        # amount, same-sized lines) so each is apportioned half to each line,
        # and the deductible halves add up to the maintenance line's own 21.
        assert grids["82"] == D("200")
        assert grids["59"] == D("21")
        assert grids["59"] == d411

    def test_each_line_deducts_at_its_own_rate(self, vat_db):
        """Two differently capped lines: neither rate may swallow the other."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")  # 0%
        add_account(vat_db, "6141", "Entretien véhicules", "expense")  # 35%
        _book_split_purchase(
            vat_db,
            [("cap_a", D("100"), D("21")), ("cap_b", D("200"), D("42"))],
            [("6130", D("121")), ("6141", D("242"))],
        )
        grids = compute_vat_return(vat_db, 2025, 2).grids
        _adj, d411, _c411, *_ = vat_expansion_adjustments(vat_db)

        # 0% of 21 (restaurant) + 35% of 42 (car maintenance).
        assert grids["59"] == D("14.70")
        assert grids["59"] == d411

    def test_capped_prefix_reaches_its_sub_accounts(self, vat_db):
        """A car booked on 241000 deducts 35%, not 100%.

        The cap table is matched by greedy prefix, so a three-character prefix (241
        matériel roulant) reaches its sub-accounts, not only a chart using the bare code.
        """
        add_account(vat_db, "241000", "Matériel roulant", "asset")
        _book_split_purchase(
            vat_db,
            [("car", D("10000"), D("2100"))],
            [("241000", D("12100"))],
            grid_code="83",
        )
        grids = compute_vat_return(vat_db, 2025, 2).grids
        _adj, d411, _c411, *_ = vat_expansion_adjustments(vat_db)

        assert grids["83"] == D("10000")
        assert grids["59"] == D("735.00")
        assert grids["59"] == d411

    def test_grid_detail_agrees_with_the_return(self, vat_db):
        """The drill-down must foot to the grid it explains.

        Line-sized documents bind to their own line, so the restaurant invoice
        drops out of grid 59 entirely rather than being half-deducted.
        """
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_split_purchase(
            vat_db,
            [("gd_dna", D("100"), D("21")), ("gd_ok", D("200"), D("42"))],
            [("6130", D("121")), ("6110", D("242"))],
        )
        grids = compute_vat_return(vat_db, 2025, 2).grids
        items = vat_grid_detail(vat_db, 2025, 2, "59")

        assert grids["59"] == D("42")
        assert sum(i.grid_contribution for i in items) == grids["59"]
        assert [i.document_id for i in items] == ["gd_ok"]

    def test_accrual_comparison_uses_the_same_rates(self, vat_db):
        """The cash/accrual view reads deductibility from the same resolver."""
        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_split_purchase(
            vat_db,
            [("ac_dna", D("100"), D("21")), ("ac_ok", D("100"), D("21"))],
            [("6110", D("121")), ("6130", D("121"))],
        )
        grids = compute_vat_return(vat_db, 2025, 2).grids
        comparison = compute_vat_accrual_comparison(vat_db)
        quarter = next(q for q in comparison.quarters if q.quarter == "2025-Q2")

        # No sales in the fixture, so grid 71 is exactly minus the deduction.
        assert quarter.accrual_71 == grids["71"] == -D("21")

    def test_ordinary_entries_resolve_their_own_account(self, vat_db):
        """A single counterpart line is the document's account — unchanged."""
        from komptine.journal import split_entry_document_weights
        from komptine.vat import document_deductibility_rates

        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _, entry_id = _book_purchase(
            vat_db, "plain_dna", "2025-03-01", D("100"), D("21"), target_acct="6130"
        )
        rates = document_deductibility_rates(vat_db)

        assert split_entry_document_weights(vat_db) == {}
        assert rates[(entry_id, "plain_dna")] == D("0")
        assert compute_vat_return(vat_db, 2025, 1).grids["59"] == D("0")

    def test_only_capped_entries_are_resolved(self, vat_db):
        """Uncapped entries stay out of the map — their default rate is 1."""
        from komptine.vat import document_deductibility_rates

        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_purchase(vat_db, "plain_full", "2025-03-01", D("100"), D("21"))
        _, capped_entry = _book_purchase(
            vat_db, "plain_dna", "2025-03-02", D("100"), D("21"), target_acct="6130"
        )
        rates = document_deductibility_rates(vat_db)

        assert list(rates) == [(capped_entry, "plain_dna")]
        # The uncapped invoice still deducts in full through the default.
        assert compute_vat_return(vat_db, 2025, 1).grids["59"] == D("21")

    def test_cache_is_reused_across_periods(self, vat_db):
        """The map does not depend on the period, so it is resolved once."""
        import komptine.vat as vat_mod

        add_account(vat_db, "6130", "Frais de restaurant", "expense")
        _book_purchase(vat_db, "q1_dna", "2025-03-01", D("100"), D("21"), target_acct="6130")
        _book_purchase(vat_db, "q2_dna", "2025-06-01", D("200"), D("42"), target_acct="6130")

        calls = 0
        real = vat_mod._capped_entry_ids

        def _counting(conn, overrides):
            nonlocal calls
            calls += 1
            return real(conn, overrides)

        vat_mod._capped_entry_ids = _counting
        try:
            cache: dict = {}
            grids = [compute_vat_return(vat_db, 2025, q, _cache=cache).grids for q in (1, 2)]
        finally:
            vat_mod._capped_entry_ids = real

        assert calls == 1
        assert [g["59"] for g in grids] == [D("0"), D("0")]


# ---------------------------------------------------------------------------
# One ledger row per posting, documents as an attribute
# ---------------------------------------------------------------------------


def _book_multi_document_purchase(
    conn, doc_specs, line_specs, *, date="2025-07-01", bank_acct="550"
):
    """One bank TX settling several invoices, booked to *line_specs*."""
    total = sum(gross for _acct, gross in line_specs)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Supplier', ?, 'b', ?)",
        (date, date, str(-total), f"ref_multi_{date}_{total}", bank_acct),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    lines = [JournalEntryLine(acct, gross, D("0"), "Supplier") for acct, gross in line_specs]
    lines.append(JournalEntryLine(bank_acct, D("0"), total, "Supplier"))
    entry_id = create_journal_entry(
        conn,
        date=date,
        journal_code="ACH",
        description="Bank: Supplier (several invoices)",
        lines=lines,
        bank_transaction_id=tx_id,
    )
    for doc_id, base, vat in doc_specs:
        conn.execute(
            "INSERT INTO documents "
            "(id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, source_file) "
            "VALUES (?, ?, 'purchase_invoice', 'Supplier', ?, ?, ?, ?, ?, 'f.pdf')",
            (doc_id, f"ch_{doc_id}", doc_id, date, str(base), str(vat), str(base + vat)),
        )
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '0.21', ?, ?, '82')",
            (doc_id, str(base), str(vat)),
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, "
            "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
            (tx_id, doc_id, str(base + vat), entry_id),
        )
    conn.commit()
    return tx_id, entry_id


class TestLedgerRowPerPosting:
    """A posting settling several invoices is one row, not one row per invoice."""

    def test_multi_document_line_is_one_row(self, vat_db):
        """Three invoices on one payment print the line once."""
        _book_multi_document_purchase(
            vat_db,
            [("md_a", D("100"), D("21")), ("md_b", D("200"), D("42")), ("md_c", D("300"), D("63"))],
            [("6110", D("726"))],
        )
        rows = account_ledger(vat_db, "6110", "2025-01-01", "2025-12-31")
        assert len(rows) == 1
        assert rows[0].debit == D("600")  # net of all three invoices' VAT
        assert rows[0].balance == D("600")

    def test_row_carries_every_supporting_document(self, vat_db):
        """No document is dropped — they move from rows to an attribute."""
        _book_multi_document_purchase(
            vat_db,
            [("mc_a", D("100"), D("21")), ("mc_b", D("200"), D("42"))],
            [("6110", D("363"))],
        )
        row = account_ledger(vat_db, "6110", "2025-01-01", "2025-12-31")[0]
        assert set(row.document_ids) == {"mc_a", "mc_b"}
        # document_id stays the single-document shorthand; None when several.
        assert row.document_id is None

    def test_single_document_keeps_the_scalar_field(self, vat_db):
        """The one-document case is unchanged for existing callers."""
        _book_purchase(vat_db, "one_doc", "2025-02-01", D("100"), D("21"))
        row = account_ledger(vat_db, "6110", "2025-01-01", "2025-12-31")[0]
        assert row.document_id == "one_doc"
        assert row.document_ids == ("one_doc",)

    def test_split_entry_line_shows_only_its_own_documents(self, vat_db):
        """A charge line is not credited with the invoice funding its neighbour."""
        add_account(vat_db, "650", "Charges des dettes", "expense")
        _book_split_purchase(
            vat_db,
            [("lr_works", D("1000"), D("210")), ("lr_interest", D("500"), D("0"))],
            [("6110", D("1210")), ("650", D("500"))],
        )
        charge_row = account_ledger(vat_db, "650", "2025-01-01", "2025-12-31")[0]
        works_row = account_ledger(vat_db, "6110", "2025-01-01", "2025-12-31")[0]
        assert charge_row.document_ids == ("lr_interest",)
        assert works_row.document_ids == ("lr_works",)
        assert charge_row.debit == D("500")  # VAT-free, stays gross
        assert works_row.debit == D("1000")

    def test_vat_adjustment_is_keyed_by_line_not_entry(self, vat_db):
        """An entry posting twice to one account must not net the VAT twice."""
        _book_split_purchase(
            vat_db,
            [("two_line", D("300"), D("63"))],
            [("6110", D("121")), ("6110", D("242"))],
        )
        rows = account_ledger(vat_db, "6110", "2025-01-01", "2025-12-31")
        assert len(rows) == 2
        assert sorted(r.debit for r in rows) == [D("100"), D("200")]
        assert rows[-1].balance == D("300")


class TestJournalExportRowPerPosting:
    """The journal exports carried the same duplication."""

    def test_journal_rows_are_one_per_line(self, vat_db):
        from komptine.excel import _journal_rows

        _book_multi_document_purchase(
            vat_db,
            [("jx_a", D("100"), D("21")), ("jx_b", D("200"), D("42"))],
            [("6110", D("363"))],
        )
        rows = _journal_rows(vat_db, "2025-01-01", "2025-12-31")
        expense = [r for r in rows if r["account_code"] == "6110"]
        assert len(expense) == 1
        assert set(expense[0]["document_ids"]) == {"jx_a", "jx_b"}
