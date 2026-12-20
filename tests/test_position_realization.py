"""Realisation-on-close: a closure recognises ``consideration - carrying``
once (752/652 non-monetary, 655/755 monetary) and its settlement entry is
dropped from the perpetual cross-currency gap.  The recognition is a pure
reclassification within the year — result before tax is unchanged."""

from __future__ import annotations

import json
from decimal import Decimal

from komptine.accounts import add_account
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.positions import create_closure, create_position
from komptine.reports import profit_and_loss


def _accounts(conn):
    for code, label, typ in [
        ("5110", "Crypto-actifs", "asset"),
        ("5120", "Avoirs en USD", "asset"),
        ("550", "Bank EUR", "asset"),
        ("752", "Plus-values sur realisations", "income"),
        ("652", "Moins-values sur realisations", "expense"),
        ("655", "Ecarts de conversion (charge)", "expense"),
        ("755", "Ecarts de conversion (produit)", "income"),
    ]:
        add_account(conn, code, label, typ)


def _set_non_monetary(conn, currencies):
    """Configure which currencies realise to plus/moins-value (752/652)."""
    conn.execute(
        "INSERT INTO company_info(key, value) VALUES ('non_monetary_currencies', ?)",
        (json.dumps(currencies),),
    )
    conn.commit()


def _btc_buy_sell_same_year(conn):
    """Buy 1 BTC for 40,000 EUR, sell it for 60,000 USD, both in 2024."""
    set_rate(conn, "BTC", "EUR", "2024-12-31", Decimal("50000"))
    set_rate(conn, "USD", "EUR", "2024-12-31", Decimal("0.95"))
    _accounts(conn)
    acq = create_journal_entry(
        conn,
        "2024-06-01",
        "OD",
        "Buy 1 BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("40000")),
        ],
    )
    pos = create_position(
        conn,
        "5110",
        "BTC",
        "2024-06-01",
        Decimal("1"),
        Decimal("40000"),
        "impairment_only",
        journal_entry_id=acq,
    )
    sale = create_journal_entry(
        conn,
        "2024-12-31",
        "OD",
        "Sell 1 BTC",
        [
            JournalEntryLine(
                "5120",
                Decimal("60000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("60000"),
            ),
            JournalEntryLine(
                "5110",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )
    create_closure(conn, pos, "2024-12-31", Decimal("1"), journal_entry_id=sale)
    # The USD proceeds must be position-covered too (sole-source requires it).
    create_position(
        conn,
        "5120",
        "USD",
        "2024-12-31",
        Decimal("60000"),
        Decimal("0.95"),
        "mark_to_market",
        journal_entry_id=sale,
    )
    return pos


def _rows(pnl):
    return {r.account_code: r.amount for r in pnl.rows}


def test_monetary_routing_when_not_configured(db_conn):
    """No non_monetary config: a realised result lands on 655/755 (écart)."""
    _btc_buy_sell_same_year(db_conn)
    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    rows = _rows(pnl)
    # realised 57,000 − 40,000 = +17,000, routed to 755 (monetary default).
    assert rows.get("755") == Decimal("17000.00")
    assert "752" not in rows
    assert pnl.result_before_tax == Decimal("17000.00")


def test_non_monetary_single_752_line_net_neutral(db_conn):
    """non_monetary=['BTC']: one 752 line = 57,000 − 40,000; result unchanged."""
    _btc_buy_sell_same_year(db_conn)
    _set_non_monetary(db_conn, ["BTC"])
    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    rows = _rows(pnl)
    assert rows.get("752") == Decimal("17000.00")
    assert "755" not in rows
    assert "655" not in rows
    assert pnl.result_before_tax == Decimal("17000.00")


def _btc_held_across_years(conn, link_closure_to_acq=False):
    """Buy 1 BTC for 40,000 EUR in 2023 (impaired to 30,000 at year-end),
    sell it for 60,000 USD in 2024 (BTC recovered to 50,000).

    ``link_closure_to_acq`` reproduces a data defect: the
    closure's ``journal_entry_id`` points at the entry that OPENED the
    position instead of the settlement."""
    set_rate(conn, "BTC", "EUR", "2023-12-31", Decimal("30000"))
    set_rate(conn, "BTC", "EUR", "2024-12-31", Decimal("50000"))
    set_rate(conn, "USD", "EUR", "2024-12-31", Decimal("0.95"))
    _accounts(conn)
    add_account(conn, "651", "Reductions de valeur", "expense")
    acq = create_journal_entry(
        conn,
        "2023-06-01",
        "OD",
        "Buy 1 BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("40000")),
        ],
    )
    pos = create_position(
        conn,
        "5110",
        "BTC",
        "2023-06-01",
        Decimal("1"),
        Decimal("40000"),
        "impairment_only",
        journal_entry_id=acq,
    )
    sale = create_journal_entry(
        conn,
        "2024-12-31",
        "OD",
        "Sell 1 BTC",
        [
            JournalEntryLine(
                "5120",
                Decimal("60000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("60000"),
            ),
            JournalEntryLine(
                "5110",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )
    create_closure(
        conn,
        pos,
        "2024-12-31",
        Decimal("1"),
        journal_entry_id=acq if link_closure_to_acq else sale,
    )
    create_position(
        conn,
        "5120",
        "USD",
        "2024-12-31",
        Decimal("60000"),
        Decimal("0.95"),
        "mark_to_market",
        journal_entry_id=sale,
    )
    return pos


def test_cross_year_net_neutral_each_year(db_conn):
    """Held-across-years BTC: configuring non_monetary is net-neutral in BOTH
    the impairment year and the disposal year — only the rubric changes."""
    _btc_held_across_years(db_conn)

    off_2023 = profit_and_loss(db_conn, "2023-01-01", "2023-12-31").result_before_tax
    off_2024 = profit_and_loss(db_conn, "2024-01-01", "2024-12-31").result_before_tax

    _set_non_monetary(db_conn, ["BTC"])
    p2023 = profit_and_loss(db_conn, "2023-01-01", "2023-12-31")
    p2024 = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")

    # Net result unchanged each year.
    assert p2023.result_before_tax == off_2023 == Decimal("-10000.00")
    assert p2024.result_before_tax == off_2024 == Decimal("27000.00")

    # 2023: the held BTC write-down is a réduction de valeur (651), not an
    # écart de conversion — impairment_only positions route there.
    r2023 = _rows(p2023)
    assert r2023.get("651") == Decimal("10000.00")
    assert "655" not in r2023
    assert "752" not in r2023

    # 2024: the realised result lands as a single 752 line (proceeds 57,000
    # less carrying 30,000), no FX scatter.
    r2024 = _rows(p2024)
    assert r2024.get("752") == Decimal("27000.00")
    assert "755" not in r2024 and "655" not in r2024 and "7562" not in r2024


def _rows_off_then_on(conn):
    """2024 P&L before and after declaring BTC non-monetary."""
    off = profit_and_loss(conn, "2024-01-01", "2024-12-31")
    _set_non_monetary(conn, ["BTC"])
    on = profit_and_loss(conn, "2024-01-01", "2024-12-31")
    return off, on


def test_refused_when_entry_predates_closure(db_conn):
    """A closure linked to its own prior-year ACQUISITION entry
    is refused (entry date != closure date), so declaring the currency
    non-monetary is a no-op — instead of parsing the funding leg as negative
    proceeds and inventing a 'loss = 2x carrying' 652."""
    _btc_held_across_years(db_conn, link_closure_to_acq=True)
    off, on = _rows_off_then_on(db_conn)
    assert _rows(on) == _rows(off)
    assert on.result_before_tax == off.result_before_tax
    assert "652" not in _rows(on)


def test_refused_when_position_leg_on_acquiring_side(db_conn):
    """The linked entry is dated the closure day
    but records the BTC ARRIVING (position leg on the debit side) — an
    acquisition, not a settlement.  Refused: a same-day round trip can no
    longer 'lose' twice its value."""
    set_rate(db_conn, "BTC", "EUR", "2024-12-31", Decimal("50000"))
    _accounts(db_conn)
    acq = create_journal_entry(
        db_conn,
        "2024-12-31",
        "OD",
        "BTC arrives",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("50000")),
        ],
    )
    pos = create_position(
        db_conn,
        "5110",
        "BTC",
        "2024-12-31",
        Decimal("1"),
        Decimal("50000"),
        "impairment_only",
        journal_entry_id=acq,
    )
    create_closure(db_conn, pos, "2024-12-31", Decimal("1"), journal_entry_id=acq)
    off, on = _rows_off_then_on(db_conn)
    assert _rows(on) == _rows(off)
    assert on.result_before_tax == off.result_before_tax
    assert "652" not in _rows(on)


def test_refused_when_entry_carries_pnl_leg(db_conn):
    """A settlement pattern: the settlement entry books
    its own moins-value on a 652 GL leg of its own.  Parsing it would count the
    loss leg as 'proceeds' AND double-count the hand-booked loss; refused —
    the GL row stands alone and the flag changes nothing."""
    set_rate(db_conn, "BTC", "EUR", "2023-12-31", Decimal("30000"))
    set_rate(db_conn, "BTC", "EUR", "2024-12-31", Decimal("50000"))
    _accounts(db_conn)
    acq = create_journal_entry(
        db_conn,
        "2023-06-01",
        "OD",
        "Buy 1 BTC",
        [
            JournalEntryLine(
                "5110",
                Decimal("1"),
                Decimal("0"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("40000")),
        ],
    )
    pos = create_position(
        db_conn,
        "5110",
        "BTC",
        "2023-06-01",
        Decimal("1"),
        Decimal("40000"),
        "impairment_only",
        journal_entry_id=acq,
    )
    loss = create_journal_entry(
        db_conn,
        "2024-12-31",
        "OD",
        "Cession BTC, moins-value bookée à la main",
        [
            JournalEntryLine("652", Decimal("30000"), Decimal("0")),
            JournalEntryLine(
                "5110",
                Decimal("0"),
                Decimal("1"),
                original_currency="BTC",
                original_amount=Decimal("1"),
            ),
        ],
    )
    create_closure(db_conn, pos, "2024-12-31", Decimal("1"), journal_entry_id=loss)
    off, on = _rows_off_then_on(db_conn)
    assert _rows(on) == _rows(off)
    assert on.result_before_tax == off.result_before_tax
    # the hand-booked loss appears exactly once, from the GL row itself
    assert _rows(on).get("652") == Decimal("30000.00")
