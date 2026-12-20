"""Tests for the position register, partial closures, and B/S balance.

The core invariant: B/S must balance (assets == liabilities + equity)
across all scenarios: frozen, impairment, MtM, partial closures, and
cross-currency entries.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.exceptions import KomptineError, MissingRateError, ValidationError
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.positions import (
    IMPAIRMENT_REVERSAL_ACCOUNT,
    all_position_carrying,
    close_position,
    coverage_check,
    create_closure,
    create_position,
    delete_closure,
    get_position,
    list_closures,
    list_positions,
    net_position_carrying,
    position_carrying_value,
    position_yearly_pnl,
    unit_carrying_rate,
    void_position,
)


@pytest.fixture
def pos_db(db_conn):
    """DB with accounts and exchange rates for position tests."""
    add_account(db_conn, "4898", "Dette en BTC", "liability")
    add_account(db_conn, "4892", "Dette en USD", "liability")
    add_account(db_conn, "5110", "Crypto-actifs", "asset")
    add_account(db_conn, "5111", "Crypto-actifs empruntés", "asset")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "141", "Résultat reporté", "equity")
    add_account(db_conn, "700", "Ventes", "income")
    add_account(db_conn, "610", "Services", "expense")
    add_account(db_conn, "651", "Dépréciation de positions", "expense")
    add_account(db_conn, "655", "Écarts de conversion des devises", "expense")
    add_account(db_conn, "755", "Écarts de conversion des devises", "income")
    add_account(db_conn, "7562", "Reprises de réductions de valeur", "income")

    # BTC rates
    set_rate(db_conn, "BTC", "EUR", "2023-12-31", Decimal("38000.00"), "test")
    set_rate(db_conn, "BTC", "EUR", "2024-12-31", Decimal("89938.80"), "test")
    set_rate(db_conn, "BTC", "EUR", "2025-12-31", Decimal("75000.00"), "test")
    set_rate(db_conn, "BTC", "EUR", "2026-12-31", Decimal("78000.00"), "test")

    # USD rates
    set_rate(db_conn, "USD", "EUR", "2023-12-31", Decimal("0.90500"), "test")
    set_rate(db_conn, "USD", "EUR", "2024-12-31", Decimal("0.96256"), "test")
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.85106"), "test")
    set_rate(db_conn, "USD", "EUR", "2026-12-31", Decimal("0.90000"), "test")

    db_conn.commit()
    return db_conn


# ---------------------------------------------------------------------------
# Pure function tests
# ---------------------------------------------------------------------------


class TestUnitCarryingRate:
    def test_frozen_returns_cost(self):
        assert unit_carrying_rate("frozen", Decimal("50000"), Decimal("80000")) == Decimal("50000")

    def test_impairment_capped_at_cost(self):
        rate = unit_carrying_rate("impairment_only", Decimal("50000"), Decimal("80000"))
        assert rate == Decimal("50000")

    def test_impairment_market_below_cost(self):
        rate = unit_carrying_rate("impairment_only", Decimal("50000"), Decimal("30000"))
        assert rate == Decimal("30000")

    def test_mtm_returns_market(self):
        rate = unit_carrying_rate("mark_to_market", Decimal("50000"), Decimal("80000"))
        assert rate == Decimal("80000")


class TestPositionCarryingValue:
    def test_frozen(self):
        assert position_carrying_value(
            Decimal("1"), "frozen", Decimal("50000"), Decimal("80000")
        ) == Decimal("50000.00")

    def test_impairment_below_cost(self):
        assert position_carrying_value(
            Decimal("0.5"), "impairment_only", Decimal("60000"), Decimal("25000")
        ) == Decimal("12500.00")

    def test_mtm(self):
        assert position_carrying_value(
            Decimal("2"), "mark_to_market", Decimal("50000"), Decimal("70000")
        ) == Decimal("140000.00")


# ---------------------------------------------------------------------------
# CRUD tests
# ---------------------------------------------------------------------------


def test_create_position(pos_db):
    pid = create_position(
        pos_db,
        "5110",
        "BTC",
        "2024-06-15",
        Decimal("0.5"),
        Decimal("60000"),
        "impairment_only",
        description="BTC lot 1",
    )
    pos = get_position(pos_db, pid)
    assert pos.quantity == Decimal("0.5")
    assert pos.remaining_quantity == Decimal("0.5")
    assert pos.cost_eur == Decimal("30000.00")
    assert pos.closed_date is None


def test_create_position_invalid_rule(pos_db):
    with pytest.raises(ValidationError, match="Invalid revaluation_rule"):
        create_position(
            pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("60000"), "bad_rule"
        )


def test_create_position_invalid_account(pos_db):
    with pytest.raises(ValidationError, match="does not exist"):
        create_position(
            pos_db, "9999", "BTC", "2024-06-15", Decimal("1"), Decimal("60000"), "frozen"
        )


def test_create_position_requires_original_currency(pos_db):
    entry_id = pos_db.execute(
        "INSERT INTO journal_entries (journal_code, entry_date, description) "
        "VALUES ('OD', '2024-06-15', 'BTC purchase') RETURNING id"
    ).fetchone()["id"]
    pos_db.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '5110', '60000', '0')",
        (entry_id,),
    )
    pos_db.commit()

    with pytest.raises(ValidationError, match="original_currency"):
        create_position(
            pos_db,
            "5110",
            "BTC",
            "2024-06-15",
            Decimal("1"),
            Decimal("60000"),
            "frozen",
            journal_entry_id=entry_id,
        )


def test_create_position_original_currency_ok(pos_db):
    entry_id = pos_db.execute(
        "INSERT INTO journal_entries (journal_code, entry_date, description) "
        "VALUES ('OD', '2024-06-15', 'BTC purchase') RETURNING id"
    ).fetchone()["id"]
    pos_db.execute(
        "INSERT INTO journal_entry_lines "
        "(entry_id, account_code, debit, credit, original_currency, original_amount) "
        "VALUES (?, '5110', '1', '0', 'BTC', '1')",
        (entry_id,),
    )
    pos_db.commit()

    pid = create_position(
        pos_db,
        "5110",
        "BTC",
        "2024-06-15",
        Decimal("1"),
        Decimal("60000"),
        "frozen",
        journal_entry_id=entry_id,
    )
    assert pid is not None


def test_list_positions_filters(pos_db):
    create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "impairment_only"
    )
    create_position(
        pos_db, "4892", "USD", "2024-01-01", Decimal("10000"), Decimal("0.96"), "mark_to_market"
    )
    pos_db.commit()

    assert len(list_positions(pos_db)) == 2
    assert len(list_positions(pos_db, account_code="5110")) == 1


# ---------------------------------------------------------------------------
# Closure tests
# ---------------------------------------------------------------------------


def test_full_closure(pos_db):
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "frozen"
    )
    pos_db.commit()

    create_closure(pos_db, pid, "2025-06-15", Decimal("1"))
    pos_db.commit()

    pos = get_position(pos_db, pid)
    assert pos.remaining_quantity == Decimal("0")
    assert pos.closed_date == "2025-06-15"

    closures = list_closures(pos_db, pid)
    assert len(closures) == 1
    assert closures[0].quantity_consumed == Decimal("1")


def test_partial_closure(pos_db):
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("10"), Decimal("50000"), "frozen"
    )
    pos_db.commit()

    create_closure(pos_db, pid, "2025-03-01", Decimal("3"))
    pos_db.commit()

    pos = get_position(pos_db, pid)
    assert pos.remaining_quantity == Decimal("7")
    assert pos.closed_date is None

    create_closure(pos_db, pid, "2025-06-01", Decimal("7"))
    pos_db.commit()

    pos = get_position(pos_db, pid)
    assert pos.remaining_quantity == Decimal("0")
    assert pos.closed_date == "2025-06-01"


def test_delete_closure_restores_quantity(pos_db):
    """A closure sized from the wrong figure is removed, not patched in place."""
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("10"), Decimal("50000"), "frozen"
    )
    cid = create_closure(pos_db, pid, "2025-03-01", Decimal("3"))
    pos_db.commit()

    delete_closure(pos_db, cid)
    pos_db.commit()

    pos = get_position(pos_db, pid)
    assert pos.remaining_quantity == Decimal("10")
    assert pos.closed_date is None
    assert list_closures(pos_db, pid) == []


def test_delete_closure_reopens_a_closed_position(pos_db):
    """Deleting the closure that emptied a position clears its closed_date."""
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "frozen"
    )
    cid = create_closure(pos_db, pid, "2025-06-15", Decimal("1"))
    pos_db.commit()
    assert get_position(pos_db, pid).closed_date == "2025-06-15"

    delete_closure(pos_db, cid)
    pos_db.commit()

    pos = get_position(pos_db, pid)
    assert pos.remaining_quantity == Decimal("1")
    assert pos.closed_date is None

    # And the position takes a correctly-sized closure afterwards.
    create_closure(pos_db, pid, "2025-06-15", Decimal("1"))
    pos_db.commit()
    assert get_position(pos_db, pid).remaining_quantity == Decimal("0")


def test_delete_closure_unknown_id_raises(pos_db):
    with pytest.raises(KomptineError, match="Closure 999 not found"):
        delete_closure(pos_db, 999)


def test_closure_exceeds_remaining_raises(pos_db):
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "frozen"
    )
    pos_db.commit()

    with pytest.raises(ValidationError, match="Cannot consume"):
        create_closure(pos_db, pid, "2025-06-15", Decimal("2"))


def test_closure_on_closed_position_raises(pos_db):
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "frozen"
    )
    create_closure(pos_db, pid, "2025-06-15", Decimal("1"))
    pos_db.commit()

    with pytest.raises(ValidationError, match="already fully closed"):
        create_closure(pos_db, pid, "2025-07-01", Decimal("0.5"))


def test_closure_cascades_to_pair(pos_db):
    p1 = create_position(
        pos_db, "4898", "BTC", "2024-01-01", Decimal("2"), Decimal("55000"), "frozen"
    )
    p2 = create_position(
        pos_db,
        "5111",
        "BTC",
        "2024-01-01",
        Decimal("2"),
        Decimal("55000"),
        "frozen",
        paired_position_id=p1,
    )
    pos_db.commit()

    create_closure(pos_db, p1, "2025-06-30", Decimal("1"))
    pos_db.commit()

    assert get_position(pos_db, p1).remaining_quantity == Decimal("1")
    assert get_position(pos_db, p2).remaining_quantity == Decimal("1")


def test_legacy_close_position(pos_db):
    """Legacy close_position() wrapper still works."""
    pid = create_position(
        pos_db, "5110", "BTC", "2024-01-01", Decimal("1"), Decimal("50000"), "frozen"
    )
    pos_db.commit()

    close_position(pos_db, pid, "2025-06-15")
    pos_db.commit()

    assert get_position(pos_db, pid).closed_date == "2025-06-15"
    assert get_position(pos_db, pid).remaining_quantity == Decimal("0")


def test_void_position(pos_db):
    p1 = create_position(
        pos_db, "4898", "BTC", "2024-01-01", Decimal("1"), Decimal("55000"), "frozen"
    )
    p2 = create_position(
        pos_db,
        "5111",
        "BTC",
        "2024-01-01",
        Decimal("1"),
        Decimal("55000"),
        "frozen",
        paired_position_id=p1,
    )
    pos_db.commit()

    void_position(pos_db, p2)
    pos_db.commit()

    assert get_position(pos_db, p1).is_void is True
    assert get_position(pos_db, p2).is_void is True


# ---------------------------------------------------------------------------
# P&L tests — impairment_only
# ---------------------------------------------------------------------------


def test_impairment_pnl_via_reports(pos_db):
    """Cost 80k, market drops to 75k in 2025 → total FX effect = -5k."""
    from komptine.reports import profit_and_loss

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )
    entry_id = create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("80000")),
        ],
    )
    create_position(
        pos_db,
        "5110",
        "BTC",
        "2024-06-15",
        Decimal("1"),
        Decimal("80000"),
        "impairment_only",
        journal_entry_id=entry_id,
    )
    pos_db.commit()

    pnl = profit_and_loss(pos_db, "2025-01-01", "2025-12-31")
    fx_rows = [r for r in pnl.rows if r.account_code in ("651", "655", "755", "7562")]
    total_fx = sum(r.amount if r.account_code in ("755", "7562") else -r.amount for r in fx_rows)
    # Carrying went from 80k to 75k = -5k impairment.
    assert abs(total_fx - Decimal("-5000.00")) <= Decimal("0.01")


def test_impairment_reversal_is_a_financial_product_not_76a(pos_db):
    """A recovery credits a 75x account, so it lands in BNB rubric 75.

    The reversal does not go to 760, whose PCMN meaning is immobilisations and
    which the BNB mapping folds into rubric 76A — produits d'EXPLOITATION non
    récurrents, i.e. inside the gross margin — while the matching write-down is
    the financial charge 651.  The same movement on the same placement de
    trésorerie would land on opposite halves of the income statement: on a
    deposit that folds turnover, a recovery would sit in 9900, the only
    revenue-side figure its reader sees, and could turn a loss on 9901 into a
    profit.

    Netting it as a credit on 651 is what the FULL scheme's signed «dotations
    (reprises) (+)/(-) 651» line does, but the micro model has no such line —
    it folds 651 into the aggregate 65, which the model does not mark (+)/(-).
    So the reversal is presented gross as a financial product, the way every
    other position movement already pairs (655/755, 652/752).
    """
    from komptine.reports import profit_and_loss

    assert IMPAIRMENT_REVERSAL_ACCOUNT.startswith("75"), IMPAIRMENT_REVERSAL_ACCOUNT
    assert not IMPAIRMENT_REVERSAL_ACCOUNT.startswith("76")

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )
    entry_id = create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("80000")),
        ],
    )
    create_position(
        pos_db,
        "5110",
        "BTC",
        "2024-06-15",
        Decimal("1"),
        Decimal("80000"),
        "impairment_only",
        journal_entry_id=entry_id,
    )
    pos_db.commit()

    # 2025 closes at 75,000 (below the 80,000 cost) → réduction de valeur;
    # 2026 recovers to 78,000 → reprise of 3,000, capped at cost.
    codes = {
        r.account_code: r.amount
        for r in profit_and_loss(pos_db, "2026-01-01", "2026-12-31").rows
        if r.account_code in (IMPAIRMENT_REVERSAL_ACCOUNT, "760", "651")
    }
    assert abs(codes[IMPAIRMENT_REVERSAL_ACCOUNT] - Decimal("3000.00")) <= Decimal("0.01")
    assert "760" not in codes


def test_frozen_no_net_pnl(pos_db):
    """Frozen positions produce zero net FX P&L (reval + Δadj cancel)."""
    from komptine.reports import profit_and_loss

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )
    entry_id = create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5111",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("55000")),
        ],
    )
    create_position(
        pos_db,
        "5111",
        "BTC",
        "2024-06-15",
        Decimal("1"),
        Decimal("55000"),
        "frozen",
        journal_entry_id=entry_id,
    )
    pos_db.commit()

    pnl = profit_and_loss(pos_db, "2025-01-01", "2025-12-31")
    fx_rows = [r for r in pnl.rows if r.account_code in ("651", "655", "755", "7562")]
    total_fx = sum(r.amount if r.account_code in ("755", "7562") else -r.amount for r in fx_rows)
    assert abs(total_fx) <= Decimal("0.01")


# ---------------------------------------------------------------------------
# P&L with partial closure
# ---------------------------------------------------------------------------


def test_pnl_partial_closure_bs_balanced(pos_db):
    """B/S stays balanced through impairment + partial closure."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("200000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("200000")),
        ],
    )
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("2"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("2"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("160000")),
        ],
    )
    pid = create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("2"), Decimal("80000"), "impairment_only"
    )

    # Sell 1 BTC at year end.
    entry_id = create_journal_entry(
        pos_db,
        "2025-06-15",
        "OD",
        "Sell BTC",
        [
            JournalEntryLine("550", Decimal("75000"), Decimal("0")),
            JournalEntryLine(
                "5110",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )
    create_closure(pos_db, pid, "2025-06-15", Decimal("1"), journal_entry_id=entry_id)
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "before closure")
    _assert_bs_balanced(pos_db, "2025-12-31", "after partial closure")


# ---------------------------------------------------------------------------
# B/S balance tests — the core invariant
# ---------------------------------------------------------------------------


def _assert_bs_balanced(conn, as_of_date: str, msg: str = ""):
    from komptine.reports import balance_sheet

    bs = balance_sheet(conn, as_of_date)
    diff = abs(bs.total_assets - bs.total_liabilities_equity)
    assert diff <= Decimal("0.01"), (
        f"B/S imbalance at {as_of_date}: A={bs.total_assets} "
        f"L+E={bs.total_liabilities_equity} diff={diff} {msg}"
    )


def test_bs_frozen_cross_currency(pos_db):
    """B/S balances with a frozen position from cross-currency entry."""
    add_account(pos_db, "512", "Bank USD", "asset")
    pos_db.commit()

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    # Buy USD with EUR (cross-currency: EUR B/S + non-EUR B/S).
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy USD",
        [
            JournalEntryLine(
                "512",
                Decimal("10000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("10000"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("9200")),
        ],
    )

    create_position(pos_db, "512", "USD", "2024-06-15", Decimal("10000"), Decimal("0.92"), "frozen")
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "frozen year 1")
    _assert_bs_balanced(pos_db, "2025-12-31", "frozen year 2")


def test_bs_mtm_same_currency(pos_db):
    """B/S balances with a MtM USD position (same-currency entry)."""
    add_account(pos_db, "512", "Bank USD", "asset")
    pos_db.commit()

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("50000")),
        ],
    )

    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "USD income",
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
        pos_db, "512", "USD", "2024-06-15", Decimal("10000"), Decimal("0.92"), "mark_to_market"
    )
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "MtM year 1")
    _assert_bs_balanced(pos_db, "2025-12-31", "MtM year 2")


def test_bs_impairment_same_currency(pos_db):
    """B/S balances with an impairment BTC position across impairment + reversal."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine(
                "700",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )

    create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("80000"), "impairment_only"
    )
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "impairment year 1 (above cost)")
    _assert_bs_balanced(pos_db, "2025-12-31", "impairment year 2 (below cost)")
    _assert_bs_balanced(pos_db, "2026-12-31", "impairment year 3 (partial recovery)")


def test_bs_cross_currency_frozen(pos_db):
    """B/S balances with frozen position from cross-currency entry (BTC vs EUR)."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    # Buy 1 BTC with EUR.
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("60000")),
        ],
    )

    create_position(pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("60000"), "frozen")
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "cross-ccy frozen year 1")
    _assert_bs_balanced(pos_db, "2025-12-31", "cross-ccy frozen year 2")


def test_bs_cross_currency_mtm(pos_db):
    """B/S balances with MtM position from cross-currency entry (BTC vs EUR)."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("60000")),
        ],
    )

    create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("60000"), "mark_to_market"
    )
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "cross-ccy MtM year 1")
    _assert_bs_balanced(pos_db, "2025-12-31", "cross-ccy MtM year 2")


def test_bs_frozen_pair(pos_db):
    """B/S balances with frozen paired positions (both sides adjust)."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    # Cross-currency: BTC borrowed.
    create_journal_entry(
        pos_db,
        "2024-03-01",
        "OD",
        "BTC borrow",
        [
            JournalEntryLine(
                "5111",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine(
                "4898",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )

    p1 = create_position(
        pos_db, "4898", "BTC", "2024-03-01", Decimal("1"), Decimal("55000"), "frozen"
    )
    create_position(
        pos_db,
        "5111",
        "BTC",
        "2024-03-01",
        Decimal("1"),
        Decimal("55000"),
        "frozen",
        paired_position_id=p1,
    )
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "pair year 1")
    _assert_bs_balanced(pos_db, "2025-12-31", "pair year 2")


def test_bs_partial_closure(pos_db):
    """B/S stays balanced through partial closure."""
    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("2"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("2"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("120000")),
        ],
    )

    pid = create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("2"), Decimal("60000"), "frozen"
    )
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2024-12-31", "before closure")

    # Sell 1 BTC.
    entry_id = create_journal_entry(
        pos_db,
        "2025-06-01",
        "OD",
        "Sell 1 BTC",
        [
            JournalEntryLine("550", Decimal("75000"), Decimal("0")),
            JournalEntryLine(
                "5110",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )

    create_closure(pos_db, pid, "2025-06-01", Decimal("1"), journal_entry_id=entry_id)
    pos_db.commit()

    _assert_bs_balanced(pos_db, "2025-12-31", "after partial closure")


def test_bs_multi_year_retained_earnings(pos_db):
    """Retained earnings = sum of per-year P&L (3 years)."""
    from komptine.reports import balance_sheet, profit_and_loss

    create_journal_entry(
        pos_db,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )

    # Year 1: buy BTC with EUR.
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "Buy BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("60000")),
        ],
    )
    create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("60000"), "impairment_only"
    )
    pos_db.commit()

    for year in [2024, 2025, 2026]:
        _assert_bs_balanced(pos_db, f"{year}-12-31", f"year {year}")

    # Verify retained earnings = sum of P&L.
    total_pnl = Decimal("0")
    for year in [2024, 2025, 2026]:
        pnl = profit_and_loss(pos_db, f"{year}-01-01", f"{year}-12-31")
        total_pnl += pnl.net_result

    bs = balance_sheet(pos_db, "2026-12-31")
    retained = bs.total_liabilities_equity - Decimal("100000")
    assert abs(total_pnl - retained) <= Decimal("0.01"), (
        f"Retained earnings mismatch: sum(P&L)={total_pnl} vs B/S retained={retained}"
    )


# ---------------------------------------------------------------------------
# Coverage check
# ---------------------------------------------------------------------------


def test_coverage_check_pass(pos_db):
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "USD entry",
        [
            JournalEntryLine(
                "4892",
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
    create_position(pos_db, "4892", "USD", "2024-06-15", Decimal("1000"), Decimal("0.92"), "frozen")
    pos_db.commit()

    mismatches = coverage_check(pos_db, "2024-12-31")
    assert mismatches == []


def test_coverage_check_missing_position(pos_db):
    create_journal_entry(
        pos_db,
        "2024-06-15",
        "OD",
        "USD entry",
        [
            JournalEntryLine(
                "4892",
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
    pos_db.commit()

    mismatches = coverage_check(pos_db, "2024-12-31")
    assert len(mismatches) == 1
    assert mismatches[0]["account_code"] == "4892"
    assert mismatches[0]["currency"] == "USD"


# ---------------------------------------------------------------------------
# Yearly detail
# ---------------------------------------------------------------------------


def test_position_yearly_pnl_detail(pos_db):
    create_position(
        pos_db, "5110", "BTC", "2024-06-15", Decimal("1"), Decimal("80000"), "impairment_only"
    )
    pos_db.commit()

    yearly = position_yearly_pnl(pos_db, 1)
    assert len(yearly) >= 2

    y2024 = [y for y in yearly if y.year == 2024][0]
    assert y2024.carrying_value_eur == Decimal("80000.00")

    y2025 = [y for y in yearly if y.year == 2025][0]
    assert y2025.carrying_value_eur == Decimal("75000.00")
    assert y2025.period_pnl == Decimal("-5000.00")


# ---------------------------------------------------------------------------
# Missing year-end rate must fail loud, never silently blank a position
# ---------------------------------------------------------------------------


class TestMissingRateFailsLoud:
    """A missing year-end rate must not silently drop a position to zero —
    that manufactures a phantom écart de conversion.
    Frozen positions carry at cost and don't need a market rate."""

    def _setup(self, conn, rule):
        add_account(conn, "512", "Banque USD", "asset")
        add_account(conn, "700", "Ventes", "income")
        set_rate(conn, "USD", "EUR", "2025-12-31", Decimal("0.90"), "test")
        # deliberately NO 2026-12-31 rate
        eid = create_journal_entry(
            conn,
            "2025-06-01",
            "OD",
            "USD income",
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
            "2025-06-01",
            Decimal("1000"),
            Decimal("0.90"),
            rule,
            journal_entry_id=eid,
        )
        conn.commit()

    def test_mtm_missing_rate_raises(self, db_conn):
        self._setup(db_conn, "mark_to_market")
        # 2025 has a rate — values fine
        assert net_position_carrying(db_conn, "2025-12-31") == Decimal("900.00")
        # 2026 has none — fail loud rather than silently return 0
        with pytest.raises(MissingRateError, match=r"USD.*2026-12-31"):
            net_position_carrying(db_conn, "2026-12-31")
        with pytest.raises(MissingRateError):
            all_position_carrying(db_conn, "2026-12-31")

    def test_frozen_values_at_cost_without_rate(self, db_conn):
        self._setup(db_conn, "frozen")
        # frozen carries at cost (0.90) regardless of any year-end rate
        assert net_position_carrying(db_conn, "2026-12-31") == Decimal("900.00")
        totals, _ = all_position_carrying(db_conn, "2026-12-31")
        assert totals["512"] == Decimal("900.00")


# ---------------------------------------------------------------------------
# Moving non-EUR journal lines between expense accounts must
# be result-neutral and keep the balance sheet balanced to the cent.
# ---------------------------------------------------------------------------


def test_gbp_reclass_between_expense_accounts_is_result_neutral(db_conn):
    """Non-EUR (GBP) bank transactions booked to one expense account, with the
    per-line EUR anchor attributions engineered to land on fractional cents.
    Moving a subset of those journal lines to a second expense account (a pure
    ``account_code`` UPDATE — entries stay balanced, no VAT anywhere) must not
    change any year's net result nor break assets == liabilities + equity.

    ``position_pnl_breakdown`` quantizes the per-line EUR attributions the way the
    balance-sheet side (position carrying) does, per position: if it quantized per
    ACCOUNT aggregate, regrouping lines across accounts would change the sum of rounded
    parts by ±0.01 per year and unbalance the B/S cumulatively via the carried result.
    """
    from komptine.reports import balance_sheet, profit_and_loss

    conn = db_conn
    add_account(conn, "550", "Banque EUR", "asset")
    add_account(conn, "5501", "Banque GBP", "asset")
    add_account(conn, "141", "Résultat reporté", "equity")
    add_account(conn, "61910", "Frais hosting", "expense")
    add_account(conn, "612410", "Télécommunications", "expense")
    add_account(conn, "655", "Écarts de conversion des devises", "expense")
    add_account(conn, "755", "Écarts de conversion des devises", "income")

    set_rate(conn, "GBP", "EUR", "2025-12-31", Decimal("1.115"), "test")
    set_rate(conn, "GBP", "EUR", "2026-12-31", Decimal("1.023"), "test")

    create_journal_entry(
        conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("141", Decimal("0"), Decimal("100000")),
        ],
    )
    fund_id = create_journal_entry(
        conn,
        "2025-01-05",
        "OD",
        "Fund GBP account",
        [
            JournalEntryLine(
                "5501",
                Decimal("10000"),
                Decimal("0"),
                original_currency="GBP",
                original_amount=Decimal("10000"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("11500")),
        ],
    )
    pid = create_position(
        conn,
        "5501",
        "GBP",
        "2025-01-05",
        Decimal("10000"),
        Decimal("1.15"),
        "mark_to_market",
        journal_entry_id=fund_id,
    )

    def spend(date: str, amount: str) -> int:
        eid = create_journal_entry(
            conn,
            date,
            "FIN",
            f"GBP card spend {amount}",
            [
                JournalEntryLine(
                    "61910",
                    Decimal(amount),
                    Decimal("0"),
                    original_currency="GBP",
                    original_amount=Decimal(amount),
                ),
                JournalEntryLine(
                    "5501",
                    Decimal("0"),
                    Decimal(amount),
                    original_currency="GBP",
                    original_amount=Decimal(amount),
                ),
            ],
        )
        create_closure(conn, pid, date, Decimal(amount), journal_entry_id=eid)
        return eid

    # Amounts engineered so each line's EUR anchor attribution has a
    # fractional-cent part that rounds DOWN alone but UP when the two lines of
    # a year are summed first (e.g. 2025 @1.115: 10.02→11.1723, 10.04→11.1946,
    # together 22.3669) — the shape that exposes per-account-aggregate rounding.
    spend("2025-03-10", "10.02")
    moved_2025 = spend("2025-08-20", "10.04")
    spend("2026-02-15", "10.13")
    moved_2026 = spend("2026-09-05", "10.14")
    conn.commit()

    result_2025 = profit_and_loss(conn, "2025-01-01", "2025-12-31").result_before_tax
    result_2026 = profit_and_loss(conn, "2026-01-01", "2026-12-31").result_before_tax
    assert result_2025 == Decimal("-372.37")
    assert result_2026 == Decimal("-938.89")

    bs_2025 = balance_sheet(conn, "2025-12-31")
    bs_2026 = balance_sheet(conn, "2026-12-31")
    assert bs_2025.total_assets == bs_2025.total_liabilities_equity
    assert bs_2026.total_assets == bs_2026.total_liabilities_equity

    # Re-class: move one GBP line per year to a sibling expense account —
    # the operation that exposes the drift.
    conn.execute(
        "UPDATE journal_entry_lines SET account_code = '612410' "
        "WHERE entry_id IN (?, ?) AND account_code = '61910'",
        (moved_2025, moved_2026),
    )
    conn.commit()

    pnl_2025_after = profit_and_loss(conn, "2025-01-01", "2025-12-31")
    pnl_2026_after = profit_and_loss(conn, "2026-01-01", "2026-12-31")
    assert pnl_2025_after.result_before_tax == result_2025
    assert pnl_2026_after.result_before_tax == result_2026

    bs_2025_after = balance_sheet(conn, "2025-12-31")
    bs_2026_after = balance_sheet(conn, "2026-12-31")
    assert bs_2025_after.total_assets == bs_2025_after.total_liabilities_equity
    assert bs_2026_after.total_assets == bs_2026_after.total_liabilities_equity
    assert bs_2025_after.total_assets == bs_2025.total_assets
    assert bs_2026_after.total_assets == bs_2026.total_assets
