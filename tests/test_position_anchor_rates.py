"""Anchor rates for pure-MtM accounts are the published closing rate.

``_account_carrying_rates`` does not derive every account's anchor rate as
``carrying / |native GL balance|``.  On a pure ``mark_to_market`` account that
division only approximates the closing rate, and a near-empty transit account
amplifies the cent-quantization of the carrying and any GL-vs-position rump
into whole euros on every P&L leg anchored through it.  The case
tested: a USD transit account holds 12.34 USD carried at 11.32 while its GL
balance reads 12.34567, so the interest crossing it anchors euros below
``native × closing rate``.  ``frozen`` / ``impairment_only`` / mixed-rule
accounts keep the division — their carrying embeds cost/LCM history.
"""

from __future__ import annotations

from decimal import Decimal

from komptine.accounts import add_account
from komptine.fx import set_rate
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.positions import (
    _account_carrying_rates,
    create_position,
    position_pnl_details,
)

CLOSING = Decimal("0.917431192661")


def _base(conn):
    for code, label, typ in [
        ("5100", "USD transit", "asset"),
        ("4160", "USD receivable", "asset"),
        ("550", "Bank EUR", "asset"),
        ("7510", "Produits financiers", "income"),
    ]:
        add_account(conn, code, label, typ)
    set_rate(conn, "USD", "EUR", "2024-12-31", CLOSING)


def _rump_and_position(conn):
    """12.34567 USD in the GL, 12.34 in the position: a near-empty account with a rump."""
    create_journal_entry(
        conn,
        "2024-01-15",
        "OD",
        "USD in with a rump",
        [
            JournalEntryLine(
                "5100",
                Decimal("12.34567"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("12.34567"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("11.85")),
        ],
    )
    create_position(
        conn,
        "5100",
        "USD",
        "2024-01-15",
        Decimal("12.34"),
        Decimal("0.96"),
        "mark_to_market",
    )


def test_pure_mtm_account_rate_is_exact_closing_rate(db_conn):
    _base(db_conn)
    _rump_and_position(db_conn)

    rates = _account_carrying_rates(db_conn, "2024-12-31")

    assert rates["5100"] == CLOSING
    # The division the closing rate replaces: quantized carrying over the
    # rump-polluted GL balance — measurably below the published rate.
    divided = (Decimal("12.34") * CLOSING).quantize(Decimal("0.01")) / Decimal("12.34567")
    assert divided != CLOSING


def test_anchor_atom_recomputable_as_native_times_closing_rate(db_conn):
    _base(db_conn)
    _rump_and_position(db_conn)
    create_journal_entry(
        db_conn,
        "2024-12-31",
        "FIN",
        "Interest crossing the transit account",
        [
            JournalEntryLine(
                "5100",
                Decimal("4321.09"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("4321.09"),
            ),
            JournalEntryLine(
                "7510",
                Decimal("0"),
                Decimal("4321.09"),
                original_currency="USD",
                original_amount=Decimal("4321.09"),
            ),
        ],
    )

    details = position_pnl_details(db_conn, "2024-01-01", "2024-12-31")
    atoms = [d for d in details if d.account_code == "7510" and d.source == "anchor"]

    assert len(atoms) == 1
    assert atoms[0].credit == (Decimal("4321.09") * CLOSING).quantize(Decimal("0.01"))
    assert atoms[0].credit == Decimal("3964.30")


def test_frozen_account_keeps_carrying_division(db_conn):
    _base(db_conn)
    create_journal_entry(
        db_conn,
        "2024-02-01",
        "OD",
        "USD principal at historical cost",
        [
            JournalEntryLine(
                "4160",
                Decimal("1000"),
                Decimal("0"),
                original_currency="USD",
                original_amount=Decimal("1000"),
            ),
            JournalEntryLine("550", Decimal("0"), Decimal("880.00")),
        ],
    )
    create_position(
        db_conn,
        "4160",
        "USD",
        "2024-02-01",
        Decimal("1000"),
        Decimal("0.88"),
        "frozen",
    )

    rates = _account_carrying_rates(db_conn, "2024-12-31")

    assert rates["4160"] == Decimal("880.00") / Decimal("1000")


def test_mixed_rule_account_keeps_carrying_division(db_conn):
    _base(db_conn)
    for amount, eur in (("1000", "880.00"), ("500", "480.00")):
        create_journal_entry(
            db_conn,
            "2024-02-01",
            "OD",
            f"USD in ({amount})",
            [
                JournalEntryLine(
                    "4160",
                    Decimal(amount),
                    Decimal("0"),
                    original_currency="USD",
                    original_amount=Decimal(amount),
                ),
                JournalEntryLine("550", Decimal("0"), Decimal(eur)),
            ],
        )
    create_position(
        db_conn, "4160", "USD", "2024-02-01", Decimal("1000"), Decimal("0.88"), "frozen"
    )
    create_position(
        db_conn,
        "4160",
        "USD",
        "2024-02-01",
        Decimal("500"),
        Decimal("0.96"),
        "mark_to_market",
    )

    rates = _account_carrying_rates(db_conn, "2024-12-31")

    frozen_carrying = Decimal("880.00")
    mtm_carrying = (Decimal("500") * CLOSING).quantize(Decimal("0.01"))
    assert rates["4160"] == (frozen_carrying + mtm_carrying) / Decimal("1500")
    assert rates["4160"] != CLOSING
