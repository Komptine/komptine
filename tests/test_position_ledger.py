"""Ledger / trial-balance footing to the P&L and balance sheet.

The invariant: for every account, the exported ledger's
movements equal its P&L line and its closing balance equals its balance-sheet
line — including read-time layers (VAT expansion with deductibility caps,
position-register anchors / impairments / realisations / écarts).  Anything
else is a defect.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import _check_ledger_trial_balance_consistency
from komptine.journal import JournalEntryLine, create_journal_entry, vat_expansion_adjustments
from komptine.positions import (
    create_position,
    position_pnl_breakdown,
    position_pnl_details,
)
from komptine.reports import (
    account_ledger,
    balance_sheet,
    ledger_position_reconciliation,
    position_ledger_overlay,
    profit_and_loss,
    trial_balance,
)

D = Decimal


@pytest.fixture
def pos_ledger_db(db_conn):
    """BTC impairment position + anchor income + VAT-expanded purchases.

    2024: buy 2 BTC for €50,000 (cost 25,000/BTC); year-end rate 20,000 →
    LCM write-down of 10,000 on 651.
    2025: earn 0.5 BTC of services (position basis 15,000 = the year-end
    rate, so the anchor is exactly 7,500 on 700 with a zero residual) and the
    held 2 BTC write down a further 10,000 (rate 15,000).
    Plus a fully-deductible purchase (6110), a 0%-capped restaurant purchase
    (6130) and an accrual-skew purchase (document dated 2025,
    paid 2026).
    """
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "5101", "BTC wallet", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "451", "TVA due", "liability")
    add_account(db_conn, "651", "Réductions de valeur", "expense")
    add_account(db_conn, "7562", "Reprises de réductions", "income")
    add_account(db_conn, "655", "Écarts de conversion", "expense")
    add_account(db_conn, "755", "Écarts de conversion", "income")
    add_account(db_conn, "700", "Ventes", "income")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6130", "Restaurant", "expense")

    db_conn.execute(
        "INSERT INTO company_info(key, value) VALUES ('non_monetary_currencies', ?)",
        (json.dumps(["BTC"]),),
    )
    for rate_date, rate in (("2024-12-31", "20000"), ("2025-12-31", "15000")):
        db_conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source) "
            "VALUES ('BTC', 'EUR', ?, ?, 'test')",
            (rate_date, rate),
        )

    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", D("100000"), D("0")),
            JournalEntryLine("100", D("0"), D("100000")),
        ],
    )
    buy = create_journal_entry(
        db_conn,
        "2024-03-01",
        "OD",
        "Buy 2 BTC",
        [
            JournalEntryLine(
                "5101", D("2"), D("0"), original_currency="BTC", original_amount=D("2")
            ),
            JournalEntryLine("550", D("0"), D("50000")),
        ],
    )
    create_position(
        db_conn,
        "5101",
        "BTC",
        "2024-03-01",
        D("2"),
        D("25000"),
        "impairment_only",
        journal_entry_id=buy,
    )
    earn = create_journal_entry(
        db_conn,
        "2025-06-10",
        "OD",
        "Services paid in BTC",
        [
            JournalEntryLine(
                "5101", D("0.5"), D("0"), original_currency="BTC", original_amount=D("0.5")
            ),
            JournalEntryLine(
                "700", D("0"), D("0.5"), original_currency="BTC", original_amount=D("0.5")
            ),
        ],
    )
    create_position(
        db_conn,
        "5101",
        "BTC",
        "2025-06-10",
        D("0.5"),
        D("15000"),
        "impairment_only",
        journal_entry_id=earn,
    )
    db_conn.commit()
    return db_conn


def _book_purchase(conn, doc_id, date, base, vat, *, target_acct, pay_date=None):
    """Fully booked purchase: document + VAT line + bank TX + entry + allocation."""
    total = base + vat
    if pay_date is None:
        pay_date = date
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Supplier', ?, ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", f"N-{doc_id}", date, str(base), str(vat), str(total)),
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
    entry_id = create_journal_entry(
        conn,
        date=pay_date,
        journal_code="ACH",
        description=f"Bank: Supplier {doc_id}",
        lines=[
            JournalEntryLine(target_acct, total, D("0"), "Supplier"),
            JournalEntryLine("550", D("0"), total, "Supplier"),
        ],
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, "
        "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(total), entry_id),
    )
    conn.commit()
    return tx_id, entry_id


def _ledger_net(conn, code, from_date, to_date):
    rows = account_ledger(conn, code, from_date=from_date, to_date=to_date)
    return sum((r.debit - r.credit for r in rows), D("0"))


# ---------------------------------------------------------------------------
# Details ↔ breakdown coherence
# ---------------------------------------------------------------------------


def test_details_aggregate_to_breakdown(pos_ledger_db):
    """position_pnl_breakdown is exactly the per-account sum of the details."""
    for year in ("2024", "2025"):
        details = position_pnl_details(pos_ledger_db, f"{year}-01-01", f"{year}-12-31")
        agg: dict[str, Decimal] = {}
        for d in details:
            agg[d.account_code] = agg.get(d.account_code, D("0")) + d.natural_amount
        agg = {k: v for k, v in agg.items() if v != D("0")}
        assert agg == position_pnl_breakdown(pos_ledger_db, f"{year}-01-01", f"{year}-12-31")


def test_breakdown_values(pos_ledger_db):
    """The fixture's arithmetic: 651 write-downs and the 700 anchor."""
    assert position_pnl_breakdown(pos_ledger_db, "2024-01-01", "2024-12-31") == {
        "651": D("10000.00")
    }
    assert position_pnl_breakdown(pos_ledger_db, "2025-01-01", "2025-12-31") == {
        "651": D("10000.00"),
        "700": D("7500.00"),
    }


# ---------------------------------------------------------------------------
# The invariant: ledger movements == P&L line, closing == B/S
# ---------------------------------------------------------------------------


def test_position_only_account_gets_ledger_rows(pos_ledger_db):
    """651 has zero journal lines yet its ledger shows traceable rows."""
    rows = account_ledger(pos_ledger_db, "651", from_date="2024-01-01", to_date="2024-12-31")
    assert len(rows) == 1
    (row,) = rows
    assert row.source == "position"
    assert row.journal_code == "POS"
    assert row.entry_date == "2024-12-31"
    assert row.position_id is not None
    assert row.debit == D("10000.00")


def test_anchor_replaces_native_amount(pos_ledger_db):
    """The BTC income line shows its EUR anchor, native amount preserved."""
    rows = account_ledger(pos_ledger_db, "700", from_date="2025-01-01", to_date="2025-12-31")
    assert len(rows) == 1
    (row,) = rows
    assert row.source == "position_anchor"
    assert row.credit == D("7500.00")
    assert row.amount_currency is None  # EUR
    assert row.original_currency == "BTC"
    assert row.original_amount == D("0.5")


def test_every_pnl_account_foots(pos_ledger_db):
    """Ledger movements == TB period net == P&L amount, per account (2025)."""
    _book_purchase(pos_ledger_db, "doc1", "2025-02-01", D("1000"), D("210"), target_acct="6110")
    _book_purchase(pos_ledger_db, "doc2", "2025-03-01", D("200"), D("42"), target_acct="6130")

    pnl = profit_and_loss(pos_ledger_db, "2025-01-01", "2025-12-31")
    pnl_map = {r.account_code: r for r in pnl.rows}
    tb = {r.account_code: r for r in trial_balance(pos_ledger_db, "2025-01-01", "2025-12-31")}
    atypes = {
        r["code"]: r["account_type"]
        for r in pos_ledger_db.execute("SELECT code, account_type FROM accounts").fetchall()
    }

    for code, t in atypes.items():
        if t not in ("income", "expense"):
            continue
        ledger_net = _ledger_net(pos_ledger_db, code, "2025-01-01", "2025-12-31")
        tb_row = tb.get(code)
        tb_net = (tb_row.period_debit - tb_row.period_credit) if tb_row else D("0")
        assert ledger_net == tb_net, f"{code}: ledger {ledger_net} != TB {tb_net}"
        pnl_row = pnl_map.get(code)
        pnl_amount = pnl_row.amount if pnl_row else D("0")
        natural = (ledger_net if t == "expense" else -ledger_net).quantize(D("0.01"))
        assert natural == pnl_amount, f"{code}: ledger {natural} != P&L {pnl_amount}"


def test_capped_deductibility_not_subtracted(pos_ledger_db):
    """6130 (0% cap): the ledger keeps the gross 242 like the TB."""
    _book_purchase(pos_ledger_db, "doc2", "2025-03-01", D("200"), D("42"), target_acct="6130")
    assert _ledger_net(pos_ledger_db, "6130", "2025-01-01", "2025-12-31") == D("242")


def test_accrual_skew_vat_row(pos_ledger_db):
    """A document dated 2025 paid 2026 shows its VAT carve-out in the 2025
    ledger as a standalone TVA row, matching the TB's handling."""
    _book_purchase(
        pos_ledger_db,
        "doc3",
        "2025-12-20",
        D("1000"),
        D("210"),
        target_acct="6110",
        pay_date="2026-01-15",
    )
    rows = account_ledger(pos_ledger_db, "6110", from_date="2025-01-01", to_date="2025-12-31")
    assert len(rows) == 1
    (row,) = rows
    assert row.source == "vat_expansion"
    assert row.journal_code == "TVA"
    assert row.entry_date == "2025-12-20"
    assert row.debit == D("-210.00")
    assert row.document_id == "doc3"
    adj, *_ = vat_expansion_adjustments(pos_ledger_db, from_date="2025-01-01", to_date="2025-12-31")
    assert adj["6110"] == (D("210.00"), D("0"))
    tb = {r.account_code: r for r in trial_balance(pos_ledger_db, "2025-01-01", "2025-12-31")}
    assert tb["6110"].period_debit - tb["6110"].period_credit == D("-210.00")


def test_bs_position_account_foots(pos_ledger_db):
    """TB closing == B/S line == EUR reconciliation for the BTC account."""
    tb = {r.account_code: r for r in trial_balance(pos_ledger_db, "2025-01-01", "2025-12-31")}
    closing = tb["5101"].closing_debit - tb["5101"].closing_credit
    assert closing == D("37500.00")

    bs = balance_sheet(pos_ledger_db, "2025-12-31")
    bs_row = next(r for r in bs.assets if r.account_code == "5101")
    assert bs_row.balance == closing

    recon = ledger_position_reconciliation(pos_ledger_db, "5101", "2025-12-31")
    assert recon is not None
    assert recon.signed_eur == closing
    assert sum((d.carrying_value_eur for d in recon.details), D("0")) == closing

    # The native ledger itself stays native (BTC quantities, no conversion).
    rows = account_ledger(pos_ledger_db, "5101", to_date="2025-12-31")
    assert [r.debit for r in rows] == [D("2"), D("0.5")]
    assert all(r.amount_currency == "BTC" for r in rows)


def test_vat_ledger_closes_on_tb(pos_ledger_db):
    """The unified 411 ledger closes on the TB's 411 + 451."""
    _book_purchase(pos_ledger_db, "doc1", "2025-02-01", D("1000"), D("210"), target_acct="6110")
    _book_purchase(pos_ledger_db, "doc2", "2025-03-01", D("200"), D("42"), target_acct="6130")
    tb = {
        r.account_code: r
        for r in trial_balance(pos_ledger_db, from_date=None, to_date="2025-12-31")
    }
    tb411 = tb["411"].closing_debit - tb["411"].closing_credit if "411" in tb else D("0")
    tb451 = tb["451"].closing_debit - tb["451"].closing_credit if "451" in tb else D("0")
    rows = account_ledger(pos_ledger_db, "411", to_date="2025-12-31")
    assert rows, "411 ledger must carry the deductible expansion rows"
    assert rows[-1].balance == tb411 + tb451 == D("210.00")


def test_audit_check_passes(pos_ledger_db):
    """The ledger-vs-TB audit check holds on the mixed fixture."""
    _book_purchase(pos_ledger_db, "doc1", "2025-02-01", D("1000"), D("210"), target_acct="6110")
    _book_purchase(pos_ledger_db, "doc2", "2025-03-01", D("200"), D("42"), target_acct="6130")
    check = _check_ledger_trial_balance_consistency(pos_ledger_db, 2025)
    assert check.passed, check.details


# ---------------------------------------------------------------------------
# No-op guarantee on a position-free database
# ---------------------------------------------------------------------------


def test_position_free_db_is_untouched(db_conn):
    """Without positions the machinery is inert: no synthetic rows, native TB."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    create_journal_entry(
        db_conn,
        "2025-01-15",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", D("500"), D("0")),
            JournalEntryLine("550", D("0"), D("500")),
        ],
    )
    db_conn.commit()

    assert position_ledger_overlay(db_conn, "2025-01-01", "2025-12-31") == {}
    assert ledger_position_reconciliation(db_conn, "550", "2025-12-31") is None
    rows = account_ledger(db_conn, "6110", from_date="2025-01-01", to_date="2025-12-31")
    assert [r.source for r in rows] == [None]
    tb = {r.account_code: r for r in trial_balance(db_conn, "2025-01-01", "2025-12-31")}
    assert tb["6110"].period_debit == D("500")


# ---------------------------------------------------------------------------
# Ledger index == sum of its drill-downs
# ---------------------------------------------------------------------------


def _index_by_code(conn, year):
    from komptine.reports import ledger_index_accounts

    return {a["code"]: a for a in ledger_index_accounts(conn, year)}


def test_index_equals_drilldown_sums(pos_ledger_db):
    """Every index row equals the sums (and count) of its ledger rows —
    VAT-netted, capped, position-derived and unified-411 alike."""
    _book_purchase(pos_ledger_db, "doc1", "2025-02-01", D("1000"), D("210"), target_acct="6110")
    _book_purchase(pos_ledger_db, "doc2", "2025-03-01", D("200"), D("42"), target_acct="6130")
    # a real VAT payment posting on 451 — must fold into the unified 411 row
    create_journal_entry(
        pos_ledger_db,
        "2025-04-20",
        "FIN",
        "Paiement TVA",
        [
            JournalEntryLine("451", D("100"), D("0")),
            JournalEntryLine("550", D("0"), D("100")),
        ],
    )
    pos_ledger_db.commit()

    from komptine.reports import position_ledger_overlay

    idx = _index_by_code(pos_ledger_db, 2025)
    assert "451" not in idx  # folded into the unified 411 row
    overlay = position_ledger_overlay(pos_ledger_db, "2025-01-01", "2025-12-31")
    carry_accounts = {c for c, ov in overlay.items() if ov["carry_close_signed"] is not None}

    for code, row in idx.items():
        if code in carry_accounts:
            continue  # native drill-down, EUR index — bridged by the recon
        rows = account_ledger(pos_ledger_db, code, from_date="2025-01-01", to_date="2025-12-31")
        assert row["debit"] == sum((r.debit for r in rows), D("0")).quantize(D("0.01")), code
        assert row["credit"] == sum((r.credit for r in rows), D("0")).quantize(D("0.01")), code
        assert row["n_lines"] == len(rows), code

    # spot-check the interesting rows
    assert idx["6110"]["debit"] == D("1000.00")  # VAT netted
    assert idx["6130"]["debit"] == D("242.00")  # 0% cap: stays gross
    assert idx["651"]["debit"] == D("10000.00")  # position-derived
    assert idx["411"]["debit"] == D("310.00")  # 210 deductible + 100 real 451 payment
    assert idx["411"]["n_lines"] == 2  # 1 atom (the 0%-capped 6130 emits none) + 1 real posting


def test_index_skew_only_account_materialised(pos_ledger_db):
    """An account whose only in-year activity is an accrual-skew VAT atom
    (document dated 2025, paid 2026) appears with the negative TVA row."""
    _book_purchase(
        pos_ledger_db,
        "doc3",
        "2025-12-20",
        D("1000"),
        D("210"),
        target_acct="6110",
        pay_date="2026-01-15",
    )
    idx = _index_by_code(pos_ledger_db, 2025)
    assert idx["6110"]["debit"] == D("-210.00")
    assert idx["6110"]["n_lines"] == 1  # the standalone TVA row
    rows = account_ledger(pos_ledger_db, "6110", from_date="2025-01-01", to_date="2025-12-31")
    assert len(rows) == 1
    assert idx["6110"]["debit"] == rows[0].debit


def test_index_carry_account_shows_eur_delta(pos_ledger_db):
    """A position-carried B/S account shows its EUR Δcarrying at the index
    (native drill-down bridged by the EUR reconciliation)."""
    idx = _index_by_code(pos_ledger_db, 2025)
    # 2025: carrying 40,000 → 37,500 = Δ −2,500 (credit side)
    assert idx["5101"]["debit"] == D("0.00")
    assert idx["5101"]["credit"] == D("2500.00")
    recon = ledger_position_reconciliation(pos_ledger_db, "5101", "2025-12-31")
    assert recon is not None and recon.signed_eur == D("37500.00")
