"""Tests for the register-linked tax write-off overlay.

A lapsed AER whose borne amount exceeds komptine's computed tax calls for a booked,
definitive charge.  The writer recomputes the amount from the register (never
trusts the caller), owns the OD entry it creates (671 → 412), refuses every
unsafe state, and the fiscal base is invariant to the posting because 671 is
DNA in full (art. 198 §1 1er CIR92).
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import (
    TAX_WRITE_OFF_COUNTERPART_ACCOUNT,
    TAX_WRITE_OFF_EXPENSE_ACCOUNT,
    compute_fiscal_tax,
    delete_tax_write_off,
    load_tax_write_off,
    post_tax_write_off,
    save_enrolled_tax,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import dna_report, profit_and_loss

ZERO = Decimal("0")
TODAY = datetime.date(2015, 7, 27)

# Dispatched 2013-06-05 (a Wednesday): 3 working days → 2013-06-10, +1 year →
# forclusion 2014-06-10.  Lapsed at TODAY.
DISPATCH = "2013-06-05"
DEADLINE = "2014-06-10"


def _setup(conn):
    add_account(conn, "100", "Capital", "equity")
    add_account(conn, "550", "Banque", "asset")
    add_account(conn, "6110", "Entretien", "expense")
    add_account(conn, "700", "Ventes", "income")
    add_account(conn, TAX_WRITE_OFF_EXPENSE_ACCOUNT, "Impôts belges - suppléments", "expense")
    add_account(conn, TAX_WRITE_OFF_COUNTERPART_ACCOUNT, "Impôts et versements anticipés", "asset")
    create_journal_entry(
        conn,
        "2012-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("100000"), ZERO),
            JournalEntryLine("100", ZERO, Decimal("100000")),
        ],
    )
    # FY2012: 80,000 − 30,000 → base 50,000 → computed tax 12,500.
    create_journal_entry(
        conn,
        "2012-03-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal("80000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("80000")),
        ],
    )
    create_journal_entry(
        conn,
        "2012-04-01",
        "ACH",
        "Expense",
        [
            JournalEntryLine("6110", Decimal("30000"), ZERO),
            JournalEntryLine("550", ZERO, Decimal("30000")),
        ],
    )
    conn.commit()


def _aer(conn, year=2012, amount="20000.00", **kw):
    save_enrolled_tax(
        conn,
        year,
        amount=amount,
        reference="AER AJ2013 art. 999.999.999",
        dispatch_date=kw.pop("dispatch_date", DISPATCH),
        **kw,
    )
    conn.commit()


def test_post_books_the_entry_and_freezes_the_figures(db_conn):
    _setup(db_conn)
    _aer(db_conn)

    wo = post_tax_write_off(
        db_conn, 2012, username="tester", basis="forclos, non contesté", today=TODAY
    )

    assert wo.amount == Decimal("7500.00")  # 20,000 borne − 12,500 computed
    assert wo.year == 2012
    assert wo.booked_year == 2014  # the forclusion year
    assert wo.aer_reference == "AER AJ2013 art. 999.999.999"
    assert wo.enrolled_amount == Decimal("20000.00")
    assert wo.computed_total == Decimal("12500.00")
    assert wo.created_by == "tester"

    entry = db_conn.execute(
        "SELECT entry_date, journal_code, description FROM journal_entries WHERE id = ?",
        (wo.entry_id,),
    ).fetchone()
    assert entry["entry_date"] == DEADLINE  # dated the forclusion day itself
    assert entry["journal_code"] == "OD"
    assert "999.999.999" in entry["description"]
    lines = db_conn.execute(
        "SELECT account_code, debit, credit FROM journal_entry_lines "
        "WHERE entry_id = ? ORDER BY account_code",
        (wo.entry_id,),
    ).fetchall()
    assert [(r["account_code"], r["debit"], r["credit"]) for r in lines] == [
        (TAX_WRITE_OFF_COUNTERPART_ACCOUNT, "0", "7500.00"),
        (TAX_WRITE_OFF_EXPENSE_ACCOUNT, "7500.00", "0"),
    ]

    audit = db_conn.execute(
        "SELECT username, action FROM audit_log WHERE entity_type = 'tax_write_off'"
    ).fetchone()
    assert (audit["username"], audit["action"]) == ("tester", "create")


def test_post_sizes_against_the_full_recognized_liability(db_conn):
    """The due nets off the majoration too — it is provisioned in 450.

    Sizing against the bare ISoc would charge the exercise's own art. 218
    majoration twice (once in the 670/450 provision, once in 671) and leave
    a phantom 450 no 412 ever nets.
    """
    from komptine.biztax import save_va_majoration

    _setup(db_conn)
    save_va_majoration(db_conn, 2012, rate_pct="6.75", basis="AR art. 159 — taux publié AJ2013")
    _aer(db_conn)

    fiscal = compute_fiscal_tax(db_conn, 2012)
    assert fiscal.computed_total == Decimal("12500.00")
    assert fiscal.va_majoration_amount == Decimal("843.75")  # 12,500 × 6.75 %

    wo = post_tax_write_off(
        db_conn, 2012, username="tester", basis="forclos, non contesté", today=TODAY
    )
    # 20,000 borne − (12,500 ISoc + 843.75 majoration) — never borne − ISoc.
    assert wo.amount == Decimal("6656.25")
    # The frozen sizing figure is the recognized total the due was measured
    # against, so a reader re-derives amount = borne − computed_total.
    assert wo.computed_total == Decimal("13343.75")


def test_post_sizes_on_borne_amount_when_set(db_conn):
    _setup(db_conn)
    _aer(db_conn, borne_amount="15000.00")
    wo = post_tax_write_off(
        db_conn, 2012, username="tester", basis="restitution partielle", today=TODAY
    )
    assert wo.amount == Decimal("2500.00")  # 15,000 borne − 12,500
    assert wo.borne_amount == Decimal("15000.00")


@pytest.mark.parametrize(
    ("kw", "label"),
    [
        ({}, "open"),  # deadline not yet passed at `today`
        ({"contested": True}, "contested"),
        ({"dispatch_date": None}, "unknown"),
    ],
)
def test_post_refuses_every_non_lapsed_state(db_conn, kw, label):
    _setup(db_conn)
    _aer(db_conn, **kw)
    today = datetime.date(2014, 1, 1) if label == "open" else TODAY
    with pytest.raises(ValueError, match=label):
        post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=today)
    assert load_tax_write_off(db_conn, 2012) is None


def test_post_refuses_without_an_aer(db_conn):
    _setup(db_conn)
    with pytest.raises(ValueError, match="none"):
        post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)


def test_post_refuses_double_booking(db_conn):
    _setup(db_conn)
    _aer(db_conn)
    post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="already booked"):
        post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)


def test_post_requires_username_and_basis(db_conn):
    _setup(db_conn)
    _aer(db_conn)
    with pytest.raises(ValueError, match="username"):
        post_tax_write_off(db_conn, 2012, username="", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="basis"):
        post_tax_write_off(db_conn, 2012, username="tester", basis="  ", today=TODAY)
    assert load_tax_write_off(db_conn, 2012) is None


def test_post_refuses_when_nothing_is_due(db_conn):
    """The administration assessing LESS than komptine computes is not a charge."""
    _setup(db_conn)
    _aer(db_conn, amount="10000.00")  # < computed 12,500
    with pytest.raises(ValueError, match="Nothing is due"):
        post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)


def test_booked_year_override_dates_the_entry_at_year_end(db_conn):
    _setup(db_conn)
    _aer(db_conn)
    wo = post_tax_write_off(
        db_conn, 2012, username="tester", basis="b", booked_year=2015, today=TODAY
    )
    assert wo.booked_year == 2015
    entry = db_conn.execute(
        "SELECT entry_date FROM journal_entries WHERE id = ?", (wo.entry_id,)
    ).fetchone()
    assert entry["entry_date"] == "2015-12-31"


def test_delete_reverses_row_and_entry_together(db_conn):
    _setup(db_conn)
    _aer(db_conn)
    wo = post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)

    delete_tax_write_off(db_conn, 2012, username="tester", reason="mal dimensionné")

    assert load_tax_write_off(db_conn, 2012) is None
    assert (
        db_conn.execute(
            "SELECT COUNT(*) FROM journal_entries WHERE id = ?", (wo.entry_id,)
        ).fetchone()[0]
        == 0
    )
    # Hard delete leaves its snapshot in entry_deletions.
    snap = db_conn.execute(
        "SELECT reason, deleted_by FROM entry_deletions WHERE original_entry_id = ?",
        (wo.entry_id,),
    ).fetchone()
    assert "mal dimensionné" in snap["reason"]
    assert snap["deleted_by"] == "tester"
    audit = db_conn.execute(
        "SELECT action FROM audit_log WHERE entity_type = 'tax_write_off' ORDER BY id"
    ).fetchall()
    assert [r["action"] for r in audit] == ["create", "delete"]


def test_delete_requires_reason_and_existing_row(db_conn):
    _setup(db_conn)
    with pytest.raises(ValueError, match="No tax write-off"):
        delete_tax_write_off(db_conn, 2012, username="tester", reason="r")
    _aer(db_conn)
    post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)
    with pytest.raises(ValueError, match="reason"):
        delete_tax_write_off(db_conn, 2012, username="tester", reason=" ")


def test_fiscal_base_is_invariant_to_the_posting(db_conn):
    """671 must be DNA in full.

    The booked 671 charge reduces the pre-tax P&L of the year it lands in,
    and the DNA add-back restores it — so the computed tax of that year is
    byte-identical before and after the write-off, while the NET result
    correctly drops by the charge.
    """
    _setup(db_conn)
    _aer(db_conn)
    # Give the landing year (2014) its own profit: base 50,000 → tax 12,500.
    create_journal_entry(
        db_conn,
        "2014-03-01",
        "VEN",
        "Sale 2014",
        [
            JournalEntryLine("550", Decimal("50000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("50000")),
        ],
    )
    db_conn.commit()

    before = compute_fiscal_tax(db_conn, 2014)
    pnl_before = profit_and_loss(db_conn, "2014-01-01", "2014-12-31")

    post_tax_write_off(db_conn, 2012, username="tester", basis="b", today=TODAY)

    after = compute_fiscal_tax(db_conn, 2014)
    pnl_after = profit_and_loss(db_conn, "2014-01-01", "2014-12-31")

    assert after.computed_total == before.computed_total
    assert after.taxable_base == before.taxable_base
    # The charge itself is real: pre-tax result drops by exactly the write-off.
    assert pnl_before.result_before_tax - pnl_after.result_before_tax == Decimal("7500.00")

    # And the DNA report shows 671 rejected in full.
    dna = dna_report(db_conn, 2014)
    row_671 = next(r for r in dna.rows if r.account_code == TAX_WRITE_OFF_EXPENSE_ACCOUNT)
    assert row_671.income_deductibility_pct == ZERO
    assert row_671.non_deductible_amount == Decimal("7500.00")


@pytest.mark.parametrize(
    ("late_sale", "catchup"),
    [
        # Borne 20,000 above the corrected 17,500: the definitive assessment
        # is a floor already fully recognised (12,500 deposited + 7,500
        # written off) — nothing is left to catch up.
        ("20000", ZERO),
        # Corrected 22,500 above the borne 20,000: only the part the write-off
        # has not already charged is caught up, a fraction of the full excess.
        ("40000", Decimal("2500.00")),
    ],
)
def test_catchup_nets_the_write_off_already_booked(db_conn, late_sale, catchup):
    """A deposited year's excess is charged ONCE — by the 671, not again in 670.

    The write-off charges ``borne − recognized`` of a definitive assessment;
    the filed-provision catch-up charges ``computed − filed``. Both describe
    the same year's tax: summed without netting, the part of the excess the
    671 already carries was charged twice.
    """
    from komptine.biztax import save_filed_provision
    from komptine.year_close import close_year, mark_bnb_filed

    _setup(db_conn)
    _aer(db_conn)
    wo = post_tax_write_off(db_conn, 2012, username="tester", basis="forclos", today=TODAY)
    assert wo.amount == Decimal("7500.00")  # 20,000 borne − 12,500 then computed
    # An engine correction found more 2012 profit after the deposit.
    for date, amount in (("2012-06-01", late_sale), ("2013-03-01", "10000")):
        create_journal_entry(
            db_conn,
            date,
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal(amount), ZERO),
                JournalEntryLine("700", ZERO, Decimal(amount)),
            ],
        )
    db_conn.commit()
    close_year(db_conn, 2012, closed_by="tester", force_warnings=True)
    mark_bnb_filed(db_conn, 2012, "tester", reference="dep-2012")
    save_filed_provision(db_conn, 2012, amount="12500.00", basis="deposit BNB ref dep-2012")
    db_conn.commit()

    pnl24 = profit_and_loss(db_conn, "2013-01-01", "2013-12-31")

    assert pnl24.tax_catchup == catchup
