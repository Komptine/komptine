"""Derived-component symmetry: assets may not move without the result moving.

komptine never posts depreciation or non-EUR revaluation to the journal — it
derives the balance-sheet effect and the P&L charge separately at read time, so
nothing structurally forces them to agree.  A posted double entry cannot
disagree with itself; two derived halves can, and did.
These tests pin the invariant and the attribution that names the culprit.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import (
    _check_balance_sheet_equation,
    _check_derived_component_symmetry,
    derived_component_residuals,
)
from komptine.exceptions import ValidationError
from komptine.fixed_assets import add_asset, update_asset
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet


@pytest.fixture
def sym_db(db_conn):
    add_account(db_conn, "221", "Terrains bâtis", "asset")
    add_account(db_conn, "2219", "Amortissements sur terrains bâtis", "asset")
    add_account(db_conn, "416", "Créances diverses", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "661", "Moins-values sur réalisations", "expense")
    add_account(db_conn, "6302", "Dotations aux amortissements", "expense")
    return db_conn


def _building(conn, cost="100000", life=20, acq="2020-06-15"):
    return add_asset(
        conn,
        label="Bâtiment",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date=acq,
        acquisition_cost=Decimal(cost),
        useful_life_years=life,
    )


def _acquire(conn, cost="100000", date="2020-06-15"):
    create_journal_entry(
        conn,
        date,
        "OD",
        "Acquisition",
        [
            JournalEntryLine("221", Decimal(cost), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal(cost)),
        ],
    )
    conn.commit()


def test_residuals_are_zero_for_a_plain_register(sym_db):
    """Nothing booked, nothing disposed: every component nets to zero."""
    _acquire(sym_db)
    _building(sym_db)
    for year in (2020, 2021, 2022):
        residuals = derived_component_residuals(sym_db, year)
        assert residuals["depreciation"] == Decimal("0"), (year, residuals)


@pytest.mark.parametrize("booked", [3, 1, 0])
def test_residuals_zero_across_a_disposal(sym_db, booked):
    """The shape: dotations booked or left to the register, then a disposal debiting the 2x9.

    What the register added stays on the derived row for that debit to take off, so
    every year still nets to zero.
    """
    _acquire(sym_db)
    asset_id = _building(sym_db)
    dotations = (("2020-12-31", "2732.24"), ("2021-12-31", "5000"), ("2022-06-30", "5000"))
    for date, amount in dotations[:booked]:
        create_journal_entry(
            sym_db,
            date,
            "OD",
            "Dotation",
            [
                JournalEntryLine("6302", Decimal(amount), Decimal("0")),
                JournalEntryLine("2219", Decimal("0"), Decimal(amount)),
            ],
        )
    sym_db.commit()
    update_asset(sym_db, asset_id, disposal_date="2022-06-30")
    create_journal_entry(
        sym_db,
        "2022-06-30",
        "OD",
        "Cession",
        [
            JournalEntryLine("416", Decimal("80000"), Decimal("0")),
            JournalEntryLine("2219", Decimal("12732.24"), Decimal("0")),
            JournalEntryLine("661", Decimal("7267.76"), Decimal("0")),
            JournalEntryLine("221", Decimal("0"), Decimal("100000")),
        ],
    )
    sym_db.commit()

    for year in (2020, 2021, 2022, 2023, 2024):
        residuals = derived_component_residuals(sym_db, year)
        assert residuals["depreciation"] == Decimal("0"), (year, residuals)
        bs = balance_sheet(sym_db, f"{year}-12-31")
        assert bs.total_assets - bs.total_liabilities_equity == Decimal("0"), year

    assert _check_derived_component_symmetry(sym_db, max_year=2024).passed


def test_check_passes_and_reports_year_count(sym_db):
    _acquire(sym_db)
    _building(sym_db)
    check = _check_derived_component_symmetry(sym_db, max_year=2022)
    assert check.passed
    assert check.severity == "error"
    assert check.scope == "global"
    assert "year(s)" in check.details


def test_check_is_silent_on_an_empty_ledger(sym_db):
    check = _check_derived_component_symmetry(sym_db)
    assert check.passed
    assert "No journal entries" in check.details


def test_check_names_the_component_and_year_when_a_half_drifts(sym_db, monkeypatch):
    """The point of the check: attribution.

    "Balance sheet equation" only says the sheet is out; this must say WHICH
    derived component put it out and in which year, which is the difference
    between one diagnostic run and six.
    """
    _acquire(sym_db)
    _building(sym_db)

    import komptine.audit as audit_mod
    from komptine import fixed_assets as fa_mod

    real = fa_mod.accumulated_by_account

    def drifting(conn, as_of_date):
        out = dict(real(conn, as_of_date))
        if as_of_date >= "2022-12-31" and out:
            code = sorted(out)[0]
            out[code] = out[code] + Decimal("0.01")
        return out

    monkeypatch.setattr(audit_mod, "_check_balance_sheet_equation", _check_balance_sheet_equation)
    monkeypatch.setattr(fa_mod, "accumulated_by_account", drifting)

    residuals = derived_component_residuals(sym_db, 2022)
    assert residuals["depreciation"] == Decimal("0.01")

    check = _check_derived_component_symmetry(sym_db, max_year=2023)
    assert not check.passed
    assert check.severity == "error"
    assert "depreciation" in check.details
    assert "2022" in check.details


def test_residuals_skip_components_without_data(sym_db):
    """No fixed assets and no positions: no components, no false failures."""
    create_journal_entry(
        sym_db,
        "2021-03-01",
        "OD",
        "Divers",
        [
            JournalEntryLine("416", Decimal("100"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100")),
        ],
    )
    sym_db.commit()
    residuals = derived_component_residuals(sym_db, 2021)
    assert residuals.get("depreciation", Decimal("0")) == Decimal("0")
    assert _check_derived_component_symmetry(sym_db, max_year=2021).passed


# --- Sub-cent EUR amounts: the cause of a standing €0.01 ---


def _raw_entry(conn, date, lines, description="Legacy sub-cent entry"):
    """Insert lines straight into the tables, bypassing validation.

    ``create_journal_entry`` REFUSES a fractional-cent EUR amount, so a
    legacy entry that predates that guard can only be reproduced by writing the
    rows directly — which is exactly the situation the audit check exists for.
    """
    cur = conn.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description) VALUES (?, ?, ?)",
        (date, "FIN", description),
    )
    entry_id = cur.lastrowid
    for account, debit, credit in lines:
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, ?, ?, ?)",
            (entry_id, account, str(debit), str(credit)),
        )
    conn.commit()
    return entry_id


def _sub_cent_entry(conn):
    """A balanced entry whose EUR lines carry crypto precision.

    A conversion entry written with crypto precision leaves its account at a
    fraction of a cent, and the balance sheet a cent short, year after year.
    """
    return _raw_entry(
        conn,
        "2022-12-31",
        [
            ("416", Decimal("1234.562"), Decimal("0")),
            ("440", Decimal("0"), Decimal("1234.562")),
        ],
        "Conversion de devises",
    )


def test_sub_cent_amounts_pass_on_clean_books(sym_db):
    from komptine.audit import _check_sub_cent_journal_amounts

    _acquire(sym_db)
    check = _check_sub_cent_journal_amounts(sym_db)
    assert check.passed
    assert "whole cents" in check.details


def test_sub_cent_amounts_are_reported_with_entry_and_account(sym_db):
    """Money is cents. A line with more precision unbalances the sheet by its
    own fraction — too small to notice, so the check names the entry and the account.
    """
    from komptine.audit import _check_sub_cent_journal_amounts

    _sub_cent_entry(sym_db)
    check = _check_sub_cent_journal_amounts(sym_db)
    assert not check.passed
    assert check.severity == "error"
    assert check.scope == "global"
    assert "1234.562" in check.details
    assert "440" in check.details


def test_sub_cent_amounts_ignore_non_eur_lines(sym_db):
    """Non-EUR columns hold original-currency quantities (BTC to 8 decimals) —
    their EUR value comes from the position register, so they are exempt."""
    from komptine.audit import _check_sub_cent_journal_amounts

    create_journal_entry(
        sym_db,
        "2022-06-30",
        "FIN",
        "BTC leg",
        [
            JournalEntryLine("416", Decimal("0.12345678"), Decimal("0"), original_currency="BTC"),
            JournalEntryLine("440", Decimal("0"), Decimal("0.12345678"), original_currency="BTC"),
        ],
    )
    sym_db.commit()
    assert _check_sub_cent_journal_amounts(sym_db).passed


def test_sub_cent_shows_up_as_a_named_residual_component(sym_db):
    """The attribution layer must name it too, so a year's imbalance points here."""
    _sub_cent_entry(sym_db)
    residuals = derived_component_residuals(sym_db, 2022)
    # Both legs lose the same 0.002 when rounded to the cent.
    assert residuals["gl_sub_cent"] == Decimal("2") * (Decimal("1234.56") - Decimal("1234.562"))
    assert residuals["gl_sub_cent"] != Decimal("0")


def test_aggregate_residual_can_hide_offsetting_sub_cent_lines(sym_db):
    """Why the line-listing check exists as well as the residual.

    Two sub-cent lines whose fractions cancel leave the aggregate at zero, so
    only an explicit list of offending lines surfaces them.
    """
    from komptine.audit import _check_sub_cent_journal_amounts

    _raw_entry(
        sym_db,
        "2022-12-31",
        [
            ("416", Decimal("2000"), Decimal("0")),
            ("440", Decimal("0"), Decimal("1234.562")),
            ("440", Decimal("0"), Decimal("765.438")),
        ],
        "Offsetting fractions",
    )

    assert derived_component_residuals(sym_db, 2022)["gl_sub_cent"] == Decimal("0")
    check = _check_sub_cent_journal_amounts(sym_db)
    assert not check.passed
    assert "1234.562" in check.details
    assert "765.438" in check.details


# --- The write-time guard: a euro amount must be a whole number of cents ---


def test_create_entry_refuses_a_fractional_cent_eur_amount(sym_db):
    """Detection is not enough — the ledger must refuse the line outright.

    Rejected rather than rounded: money is never silently altered, and two legs
    rounding in opposite directions would unbalance the entry.
    """
    with pytest.raises(ValidationError, match="whole number of cents"):
        create_journal_entry(
            sym_db,
            "2022-12-31",
            "FIN",
            "Conversion de devises",
            [
                JournalEntryLine("416", Decimal("1234.562"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("1234.562")),
            ],
        )


def test_guard_accepts_whole_cents_including_trailing_zeros(sym_db):
    """Decimal("100.000") is a whole cent — precision of representation is fine."""
    create_journal_entry(
        sym_db,
        "2022-03-01",
        "FIN",
        "Exact",
        [
            JournalEntryLine("416", Decimal("100.000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100")),
        ],
    )
    sym_db.commit()
    from komptine.audit import _check_sub_cent_journal_amounts

    assert _check_sub_cent_journal_amounts(sym_db).passed


def test_guard_exempts_non_eur_lines(sym_db):
    """BTC to 8 decimals is legitimate — the EUR value comes from positions."""
    create_journal_entry(
        sym_db,
        "2022-06-30",
        "FIN",
        "BTC leg",
        [
            JournalEntryLine("416", Decimal("0.12345678"), Decimal("0"), original_currency="BTC"),
            JournalEntryLine("440", Decimal("0"), Decimal("0.12345678"), original_currency="BTC"),
        ],
    )
    sym_db.commit()


def test_guard_names_the_account_and_the_side(sym_db):
    with pytest.raises(ValidationError, match=r"Account 416: debit=0\.001"):
        create_journal_entry(
            sym_db,
            "2022-12-31",
            "FIN",
            "Dust",
            [
                JournalEntryLine("416", Decimal("0.001"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("0.001")),
            ],
        )
