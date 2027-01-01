"""Tests for fixed-asset register and depreciation (issue #5)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine import accounts
from komptine.accounts import add_account
from komptine.exceptions import KomptineError, ValidationError
from komptine.fixed_assets import (
    DERIVED_DEPRECIATION_JOURNAL,
    _pro_rata_fraction,
    accumulated_by_account,
    accumulated_depreciation,
    add_asset,
    annual_depreciation,
    depreciation_for_period,
    depreciation_for_year,
    depreciation_schedule,
    depreciation_shortfall_by_account,
    derived_depreciation_atoms,
    get_asset,
    import_register_csv,
    list_assets,
    update_asset,
    void_asset,
)
from komptine.reports import account_ledger, balance_sheet, profit_and_loss, trial_balance


@pytest.fixture
def fa_db(db_conn):
    add_account(db_conn, "221", "Terrains bâtis", "asset")
    add_account(db_conn, "2219", "Amortissements sur terrains bâtis", "asset")
    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2409", "Amortissements sur mobilier", "asset")
    add_account(db_conn, "6302", "Dotations aux amortissements - immeubles", "expense")
    add_account(db_conn, "6303", "Dotations aux amortissements - mobilier", "expense")
    return db_conn


def _add_sample_building(conn, label="Bâtiment principal", year="2020") -> int:
    return add_asset(
        conn,
        label=label,
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date=f"{year}-06-15",
        acquisition_cost=Decimal("100000"),
        useful_life_years=20,
    )


def test_add_and_get_asset(fa_db):
    asset_id = _add_sample_building(fa_db)
    asset = get_asset(fa_db, asset_id)
    assert asset is not None
    assert asset.label == "Bâtiment principal"
    assert asset.acquisition_cost == Decimal("100000")
    assert asset.useful_life_years == 20
    assert asset.is_void is False


def test_add_asset_rejects_invalid_life(fa_db):
    with pytest.raises(ValidationError, match="useful_life_years"):
        add_asset(
            fa_db,
            label="X",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=0,
        )


def test_add_asset_rejects_unknown_account(fa_db):
    with pytest.raises(ValidationError, match="does not exist"):
        add_asset(
            fa_db,
            label="X",
            asset_account="999",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
        )


def test_add_asset_rejects_residual_above_cost(fa_db):
    with pytest.raises(ValidationError, match="residual_value"):
        add_asset(
            fa_db,
            label="X",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
            residual_value=Decimal("1000"),
        )


def test_annual_depreciation_linear(fa_db):
    asset_id = _add_sample_building(fa_db)
    asset = get_asset(fa_db, asset_id)
    assert annual_depreciation(asset) == Decimal("5000.00")  # 100000 / 20


def test_depreciation_for_year(fa_db):
    asset_id = _add_sample_building(fa_db, year="2020")
    asset = get_asset(fa_db, asset_id)
    assert depreciation_for_year(asset, 2019) == Decimal("0")
    # Pro rata: 200/366 of annual 5000 (2020 is leap, June 15→Dec 31)
    assert depreciation_for_year(asset, 2020) == Decimal("2732.24")
    assert depreciation_for_year(asset, 2021) == Decimal("5000.00")
    # Tail year absorbs the complement
    assert depreciation_for_year(asset, 2040) == Decimal("2267.76")
    assert depreciation_for_year(asset, 2041) == Decimal("0")


def test_accumulated_depreciation(fa_db):
    asset_id = _add_sample_building(fa_db, year="2020")
    asset = get_asset(fa_db, asset_id)
    # End of 2020: pro rata first year (200/366 × 5000)
    assert accumulated_depreciation(asset, 2020) == Decimal("2732.24")
    # End of 2024: first year + 4 full years
    assert accumulated_depreciation(asset, 2024) == Decimal("22732.24")
    # End of 2039: first year + 19 full years (not yet fully depreciated)
    assert accumulated_depreciation(asset, 2039) == Decimal("97732.24")
    # End of 2040 (tail year): capped at cost
    assert accumulated_depreciation(asset, 2040) == Decimal("100000.00")
    # Beyond: still capped
    assert accumulated_depreciation(asset, 2050) == Decimal("100000.00")


def test_depreciation_schedule_full_life(fa_db):
    asset_id = _add_sample_building(fa_db, year="2020")
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    # 21 rows: prorated first year + 19 full years + tail year
    assert len(schedule) == 21
    assert schedule[0].year == 2020
    assert schedule[0].annual_depreciation == Decimal("2732.24")
    assert schedule[1].annual_depreciation == Decimal("5000.00")
    assert schedule[-1].year == 2040
    assert schedule[-1].annual_depreciation == Decimal("2267.76")
    assert schedule[-1].net_book_value == Decimal("0")


def test_depreciation_schedule_with_residual(fa_db):
    asset_id = add_asset(
        fa_db,
        label="Desk",
        asset_account="240",
        depreciation_account="6303",
        accumulated_account="2409",
        acquisition_date="2020-01-01",
        acquisition_cost=Decimal("1000"),
        useful_life_years=5,
        residual_value=Decimal("100"),
    )
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    assert schedule[0].annual_depreciation == Decimal("180.00")  # (1000-100)/5
    assert schedule[-1].net_book_value == Decimal("100.00")


def test_carryover_asset_starts_charging_after_prior_year(fa_db):
    """An asset registered with prior_accumulated charges nothing for the
    historic years and resumes annual charges from prior_through+1."""
    asset_id = add_asset(
        fa_db,
        label="IMMEUBLE EXEMPLE",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2004-12-31",
        acquisition_cost=Decimal("1000000.00"),
        useful_life_years=33,
        prior_accumulated_depreciation=Decimal("480000.00"),
        prior_accumulated_through_year=2019,
    )
    asset = get_asset(fa_db, asset_id)

    assert depreciation_for_year(asset, 2019) == Decimal("0")
    assert depreciation_for_year(asset, 2020) == annual_depreciation(asset)

    assert accumulated_depreciation(asset, 2019) == Decimal("480000.00")
    assert accumulated_depreciation(asset, 2020) == (
        Decimal("480000.00") + annual_depreciation(asset)
    )


def test_carryover_asset_schedule_starts_with_prior(fa_db):
    """The schedule's first row reflects the prior balance with zero charge."""
    asset_id = add_asset(
        fa_db,
        label="IMMEUBLE EXEMPLE",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2004-12-31",
        acquisition_cost=Decimal("1000000.00"),
        useful_life_years=33,
        prior_accumulated_depreciation=Decimal("480000.00"),
        prior_accumulated_through_year=2019,
    )
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    assert schedule[0].year == 2019
    assert schedule[0].annual_depreciation == Decimal("0")
    assert schedule[0].accumulated == Decimal("480000.00")
    assert schedule[1].year == 2020
    assert schedule[1].annual_depreciation == annual_depreciation(asset)
    # Last row is acq_year + life - 1 = 2036, and it zeroes the asset: the
    # rate of 3% (not 1/33) leaves the forward charges short of the
    # base, but end of life is end of life — the final year charges whatever is
    # left rather than stranding it.  Value that must NOT be
    # depreciated belongs in residual_value, not in an arithmetic shortfall.
    assert schedule[-1].year == 2036
    assert schedule[-1].net_book_value == Decimal("0")
    assert schedule[-1].annual_depreciation > annual_depreciation(asset)


def test_non_depreciable_asset_never_charges(fa_db):
    """Land (is_depreciable=False) keeps its cost on the BS forever."""
    asset_id = add_asset(
        fa_db,
        label="Terrain Exemple",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2009-12-31",
        acquisition_cost=Decimal("700000.00"),
        useful_life_years=99,  # ignored
        is_depreciable=False,
    )
    asset = get_asset(fa_db, asset_id)
    assert annual_depreciation(asset) == Decimal("0")
    assert depreciation_for_year(asset, 2025) == Decimal("0")
    assert accumulated_depreciation(asset, 2030) == Decimal("0")
    assert depreciation_schedule(asset) == []


def test_accumulated_by_account_excludes_prior(fa_db):
    """accumulated_by_account should NOT re-include prior — it's already in the GL."""
    add_asset(
        fa_db,
        label="IMMEUBLE",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2018-01-01",
        acquisition_cost=Decimal("100000"),
        useful_life_years=10,
        prior_accumulated_depreciation=Decimal("30000"),  # 3y already booked externally
        prior_accumulated_through_year=2020,
    )
    # Total accumulated at 2021 = prior(30000) + 1 year (10000) = 40000
    # Derived (system-only) for 2021 = 10000
    derived = accumulated_by_account(fa_db, "2021-12-31")
    assert derived == {"2219": Decimal("10000.00")}


def test_add_asset_rejects_inconsistent_prior(fa_db):
    """Setting prior amount without through-year (or vice versa) is rejected."""
    with pytest.raises(ValidationError, match="must both be set together"):
        add_asset(
            fa_db,
            label="X",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2018-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
            prior_accumulated_depreciation=Decimal("200"),
            # missing prior_accumulated_through_year
        )


def test_depreciation_for_period_full_year(fa_db):
    _add_sample_building(fa_db, year="2020")
    periods = depreciation_for_period(fa_db, "2021-01-01", "2021-12-31")
    assert len(periods) == 1
    assert periods[0].expense == Decimal("5000.00")
    assert periods[0].depreciation_account == "6302"


def test_depreciation_for_period_rejects_partial(fa_db):
    _add_sample_building(fa_db, year="2020")
    with pytest.raises(ValidationError, match="single full financial year"):
        depreciation_for_period(fa_db, "2021-06-01", "2021-12-31")


def test_void_asset_stops_contributing(fa_db):
    asset_id = _add_sample_building(fa_db, year="2020")
    void_asset(fa_db, asset_id)
    asset = get_asset(fa_db, asset_id)
    assert asset.is_void is True
    assert depreciation_for_year(asset, 2021) == Decimal("0")
    assert accumulated_depreciation(asset, 2021) == Decimal("0")


def test_update_asset(fa_db):
    asset_id = _add_sample_building(fa_db)
    update_asset(fa_db, asset_id, label="Renamed", notes="Under review")
    asset = get_asset(fa_db, asset_id)
    assert asset.label == "Renamed"
    assert asset.notes == "Under review"


def _close_year(conn, year: int) -> None:
    """Mark a year closed by inserting a current year_snapshots row."""
    conn.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        " trial_balance_json, vat_snapshots_json) "
        "VALUES (?, ?, ?, '{}', '{}', '{}', '{}')",
        (year, f"{year + 1}-01-01T00:00:00", "tester"),
    )
    conn.commit()


def test_update_label_allowed_on_closed_year(fa_db):
    """A pure label/notes change is non-financial and must work even when the
    asset's acquisition year is closed."""
    asset_id = _add_sample_building(fa_db, year="2020")
    _close_year(fa_db, 2020)
    update_asset(fa_db, asset_id, label="Bâtiment Exemple", notes="renamed")
    asset = get_asset(fa_db, asset_id)
    assert asset.label == "Bâtiment Exemple"
    assert asset.notes == "renamed"


def test_update_financial_field_blocked_on_closed_year(fa_db):
    """A financial change to a closed-year asset is still rejected."""
    from komptine.exceptions import YearClosedError

    asset_id = _add_sample_building(fa_db, year="2020")
    _close_year(fa_db, 2020)
    with pytest.raises(YearClosedError):
        update_asset(fa_db, asset_id, useful_life_years=10)


def test_update_asset_unknown_field(fa_db):
    asset_id = _add_sample_building(fa_db)
    with pytest.raises(ValidationError, match="Unknown fields"):
        update_asset(fa_db, asset_id, foo="bar")


def test_update_asset_not_found(fa_db):
    with pytest.raises(KomptineError, match="not found"):
        update_asset(fa_db, 9999, label="X")


def test_accumulated_by_account_aggregates(fa_db):
    _add_sample_building(fa_db, year="2020")
    _add_sample_building(fa_db, label="Second building", year="2020")
    totals = accumulated_by_account(fa_db, "2021-12-31")
    # 2 assets × (2732.24 first year + 5000 second year) = 15464.48 on 2219
    assert totals["2219"] == Decimal("15464.48")


def test_pnl_injects_depreciation(fa_db):
    _add_sample_building(fa_db, year="2020")
    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    dep_row = [r for r in pnl.rows if r.account_code == "6302"]
    assert len(dep_row) == 1
    assert dep_row[0].amount == Decimal("5000.00")
    assert pnl.total_expenses == Decimal("5000.00")


def test_balance_sheet_injects_accumulated(fa_db):
    _add_sample_building(fa_db, year="2020")
    bs = balance_sheet(fa_db, "2021-12-31")
    accum = [r for r in bs.assets if r.account_code == "2219"]
    assert len(accum) == 1
    # Pro rata first year (2732.24) + full second year (5000) = 7732.24
    assert accum[0].balance == Decimal("-7732.24")


# --- Shortfall-aware injection: booked dotation ODs net against the register ---


def _book_dotation(conn, amount, entry_date="2021-12-31", accumulated="2219"):
    """Book a year-end dotation OD: debit 6302, credit the accumulated account."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    create_journal_entry(
        conn,
        entry_date,
        "OD",
        "Dotations aux amortissements",
        [
            JournalEntryLine("6302", Decimal(amount), Decimal("0")),
            JournalEntryLine(accumulated, Decimal("0"), Decimal(amount)),
        ],
    )
    conn.commit()


def test_depreciation_shortfall_register_only_equals_expected(fa_db):
    """(a) Nothing booked → shortfall == the historical full injection, byte-identical."""
    from komptine.fixed_assets import depreciation_shortfall_by_account

    _add_sample_building(fa_db, year="2020")
    shortfall = depreciation_shortfall_by_account(fa_db, "2021-01-01", "2021-12-31")
    assert shortfall == {"6302": Decimal("5000.00")}


def test_pnl_single_count_when_od_fully_booked(fa_db):
    """(b) Booked OD == register expectation → P&L shows the charge exactly once."""
    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "5000")

    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    dep_rows = [r for r in pnl.rows if r.account_code == "6302"]
    assert len(dep_rows) == 1
    assert dep_rows[0].amount == Decimal("5000.00")
    assert pnl.total_expenses == Decimal("5000.00")

    # B/S side: the OD's 2219 credit is in the GL, so the synthetic contra
    # only carries the not-yet-booked 2020 pro-rata charge.
    totals = accumulated_by_account(fa_db, "2021-12-31")
    assert totals == {"2219": Decimal("2732.24")}


def test_pnl_partial_od_injects_shortfall(fa_db):
    """(c) Partial booking → injection is only the top-up; account total unchanged.

    The booked OD charge (3000) and the injected shortfall top-up (2000) share
    account 6302, so profit_and_loss collapses them into a single 5000 row (one
    row per account_code — see PnlReport.rows).  ``total_expenses == 5000`` proves
    the injection was only the 2000 top-up, not a full 5000 re-injection.
    """
    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "3000")

    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    dep_rows = [r for r in pnl.rows if r.account_code == "6302"]
    assert len(dep_rows) == 1
    assert dep_rows[0].amount == Decimal("5000.00")
    assert pnl.total_expenses == Decimal("5000.00")


def test_pnl_overbooked_od_injects_nothing_and_audit_warns(fa_db):
    """(d) Over-booked OD → no negative injection; the audit check flags the mismatch."""
    from komptine.audit import _check_fixed_asset_depreciation_booked

    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "6000")

    assert depreciation_shortfall_by_account(fa_db, "2021-01-01", "2021-12-31") == {
        "6302": Decimal("0")
    }
    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    dep_rows = [r for r in pnl.rows if r.account_code == "6302"]
    assert [r.amount for r in dep_rows] == [Decimal("6000")]

    check = _check_fixed_asset_depreciation_booked(fa_db, year=2021)
    assert not check.passed
    assert check.severity == "warning"
    assert "5000.00" in check.details
    assert "6000.00" in check.details


def test_derived_atoms_balance_and_match_shortfall(fa_db):
    """AMO atoms: expense debits == accum credits; the P&L's and the B/S's own amounts."""
    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "3000")

    atoms = derived_depreciation_atoms(fa_db, "2021-01-01", "2021-12-31")
    assert atoms
    assert all(a.journal_code == DERIVED_DEPRECIATION_JOURNAL for a in atoms)
    assert all(a.source == "depreciation" for a in atoms)
    assert sum(a.debit for a in atoms) == sum(a.credit for a in atoms) == Decimal("2000.00")

    exp = depreciation_shortfall_by_account(fa_db, "2021-01-01", "2021-12-31")
    opening = accumulated_by_account(fa_db, "2020-12-31")["2219"]
    closing = accumulated_by_account(fa_db, "2021-12-31")["2219"]
    by_code_debit = {a.account_code: a.debit for a in atoms if a.debit}
    by_code_credit = {a.account_code: a.credit for a in atoms if a.credit}
    assert by_code_debit == exp
    assert by_code_credit == {"2219": closing - opening}


def test_account_ledger_includes_amo_and_foots_to_pnl(fa_db, tmp_path):
    """Ledger export path (account_ledger) carries the shortfall; sum == P&L."""
    from openpyxl import load_workbook

    from komptine.excel import write_ledger_xlsx

    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "3000")

    rows = account_ledger(fa_db, "6302", from_date="2021-01-01", to_date="2021-12-31")
    booked = [r for r in rows if r.source is None]
    derived = [r for r in rows if r.source == "depreciation"]
    assert len(booked) == 1
    assert booked[0].debit == Decimal("3000")
    assert len(derived) == 1
    assert derived[0].debit == Decimal("2000.00")
    assert derived[0].journal_code == DERIVED_DEPRECIATION_JOURNAL
    led_total = sum((r.debit - r.credit for r in rows), Decimal("0"))
    assert led_total == Decimal("5000.00")

    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    assert next(r.amount for r in pnl.rows if r.account_code == "6302") == led_total

    # Excel export is a pure serialisation of account_ledger rows.
    path = tmp_path / "ledger.xlsx"
    write_ledger_xlsx(rows, "6302", path)
    wb = load_workbook(path, data_only=True)
    ws = wb.active
    export = [tuple(c.value for c in row) for row in ws.iter_rows(min_row=2, max_row=1 + len(rows))]
    assert len(export) == len(rows)
    for er, lr in zip(export, rows, strict=True):
        assert er[0] == lr.entry_date
        assert er[1] == lr.journal_code
        assert Decimal(str(er[5] or 0)) == lr.debit
        assert Decimal(str(er[6] or 0)) == lr.credit


def test_trial_balance_includes_amo_shortfall(fa_db):
    """TB period movement on 6302 equals ledger net (booked + AMO)."""
    _add_sample_building(fa_db, year="2020")
    _book_dotation(fa_db, "3000")

    tb = trial_balance(fa_db, from_date="2021-01-01", to_date="2021-12-31")
    row = next(r for r in tb if r.account_code == "6302")
    assert row.period_debit - row.period_credit == Decimal("5000.00")

    led = account_ledger(fa_db, "6302", from_date="2021-01-01", to_date="2021-12-31")
    assert sum((r.debit - r.credit for r in led), Decimal("0")) == Decimal("5000.00")


def test_journal_export_includes_amo_atoms(fa_db):
    """journal.xlsx rows include the same AMO atoms the journal page shows."""
    from komptine.excel import _journal_rows

    _add_sample_building(fa_db, year="2020")
    rows = _journal_rows(fa_db, "2021-01-01", "2021-12-31")
    amo = [r for r in rows if r["journal_code"] == DERIVED_DEPRECIATION_JOURNAL]
    assert len(amo) == 2  # 6302 debit + 2219 credit
    assert sum(Decimal(str(r["debit"])) for r in amo) == sum(Decimal(str(r["credit"])) for r in amo)
    assert sum(Decimal(str(r["debit"])) for r in amo) == Decimal("5000.00")

    # OD filter still carries AMO (dashboard groups them with year-end ODs).
    od_rows = _journal_rows(fa_db, "2021-01-01", "2021-12-31", journal_code="OD")
    assert any(r["journal_code"] == DERIVED_DEPRECIATION_JOURNAL for r in od_rows)

    # ACH filter does not.
    ach = _journal_rows(fa_db, "2021-01-01", "2021-12-31", journal_code="ACH")
    assert not any(r["journal_code"] == DERIVED_DEPRECIATION_JOURNAL for r in ach)


def test_accumulated_netting_ignores_prior_year_od(fa_db):
    """An OD booked for a prior-system year is inside prior_accumulated_depreciation
    — the netting window (entries after prior_accumulated_through_year) must not
    exclude it twice.  The layout: carry-over assets with the prior year's dotation
    re-created in the journal plus current-year ODs."""
    add_asset(
        fa_db,
        label="Carry-over",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2018-01-01",
        acquisition_cost=Decimal("100000"),
        useful_life_years=10,
        prior_accumulated_depreciation=Decimal("30000"),
        prior_accumulated_through_year=2020,
    )
    # The prior system's 2020 charge re-created in the journal (non-OUV) —
    # part of prior_accumulated_depreciation, must NOT net.
    _book_dotation(fa_db, "10000", entry_date="2020-12-31")
    # The 2021 charge booked under the booked-OD convention — nets.
    _book_dotation(fa_db, "10000", entry_date="2021-12-31")

    # 2021: derived charge 10000 fully booked → no synthetic row.
    assert accumulated_by_account(fa_db, "2021-12-31") == {}
    # 2022: derived 20000 (2021+2022), booked in window 10000 → 10000 remains.
    # (Counting the 2020 OD too would wrongly leave 0.)
    assert accumulated_by_account(fa_db, "2022-12-31") == {"2219": Decimal("10000.00")}


def test_a_prior_system_od_does_not_move_depreciation_to_another_asset(fa_db):
    """The prior system's 2020 charge on 2409, re-created in the journal, is not 2021's."""
    add_asset(
        fa_db,
        label="Carry-over",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2019-01-01",
        acquisition_cost=Decimal("5000"),
        useful_life_years=5,
        prior_accumulated_depreciation=Decimal("2000"),
        prior_accumulated_through_year=2020,
    )
    _add_sample_building(fa_db, year="2021")
    _book_dotation(fa_db, "1000", entry_date="2020-12-31", accumulated="2409")
    assert accumulated_by_account(fa_db, "2021-12-31") == {
        "2219": Decimal("2739.73"),
        "2409": Decimal("1000.00"),
    }


def test_bs_pnl_consistent_with_booked_od(fa_db):
    """(e) With a (partially) booked OD the B/S balances and NBV matches the register.

    Books a 3000 dotation against a 5000 register expectation: the GL carries
    3000 on both sides (6302 debit / 2219 credit) and the reports top up the
    remaining 2000 — P&L charge and asset reduction must both land at exactly
    5000 for the sheet to balance.
    """
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(fa_db, "100", "Capital", "equity")
    add_account(fa_db, "550", "Banque", "asset")
    create_journal_entry(
        fa_db,
        "2021-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("200000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("200000")),
        ],
    )
    create_journal_entry(
        fa_db,
        "2021-01-01",
        "ACH",
        "Achat bâtiment",
        [
            JournalEntryLine("221", Decimal("100000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100000")),
        ],
    )
    fa_db.commit()
    add_asset(
        fa_db,
        label="Bâtiment principal",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2021-01-01",  # Jan 1 → pro rata 1 → 5000/year exactly
        acquisition_cost=Decimal("100000"),
        useful_life_years=20,
    )
    _book_dotation(fa_db, "3000")  # partial: 2000 stays derived on both sides

    pnl = profit_and_loss(fa_db, "2021-01-01", "2021-12-31")
    assert pnl.net_result == Decimal("-5000.00")

    bs = balance_sheet(fa_db, "2021-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    # Grouped fixed-asset row: NBV = cost − register accumulated through 2021
    group = next(r for r in bs.assets if r.account_code == "221")
    assert group.balance == Decimal("100000") - Decimal("5000")


def _write_register_csv(lines: list[str]) -> Path:
    header = (
        "label,asset_account,depreciation_account,accumulated_account,"
        "acquisition_date,acquisition_cost,useful_life_years,residual_value,notes"
    )
    with NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8") as f:
        f.write(header + "\n")
        for line in lines:
            f.write(line + "\n")
        return Path(f.name)


def test_rate_based_annual_depreciation(fa_db):
    """When depreciation_rate is set, annual = cost × rate / 100."""
    asset_id = add_asset(
        fa_db,
        label="Immeuble 3%",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2004-12-31",
        acquisition_cost=Decimal("987654.11"),
        useful_life_years=33,
        depreciation_rate=Decimal("3.00"),
    )
    asset = get_asset(fa_db, asset_id)
    assert asset.depreciation_rate == Decimal("3.00")
    assert annual_depreciation(asset) == Decimal("29629.62")  # 29629.6233


def test_rate_overrides_life_for_annual(fa_db):
    """Rate-based annual differs from life-based when rate doesn't divide evenly."""
    asset_id = add_asset(
        fa_db,
        label="Immeuble 3.33%",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2013-12-31",
        acquisition_cost=Decimal("170000"),
        useful_life_years=30,
        depreciation_rate=Decimal("3.33"),
    )
    asset = get_asset(fa_db, asset_id)
    assert annual_depreciation(asset) == Decimal("5661.00")
    # Without rate it would be 170000/30 = 5666.67
    assert Decimal("170000") / Decimal("30") != Decimal("5661.00")


def test_rate_none_falls_back_to_life(fa_db):
    """Without depreciation_rate, annual = cost / life (existing behavior)."""
    asset_id = _add_sample_building(fa_db)
    asset = get_asset(fa_db, asset_id)
    assert asset.depreciation_rate is None
    assert annual_depreciation(asset) == Decimal("5000.00")


def test_rate_based_depreciation_schedule(fa_db):
    """Schedule uses rate-based annual when rate is set."""
    asset_id = add_asset(
        fa_db,
        label="Test building",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2020-01-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=10,
        depreciation_rate=Decimal("10.00"),
    )
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    assert schedule[0].annual_depreciation == Decimal("1000.00")
    assert schedule[-1].net_book_value == Decimal("0")


def test_rate_based_carryover_asset(fa_db):
    """Carryover asset with rate uses rate for post-prior-year charges."""
    asset_id = add_asset(
        fa_db,
        label="IMMEUBLE EXEMPLE",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2004-12-31",
        acquisition_cost=Decimal("987654.11"),
        useful_life_years=33,
        depreciation_rate=Decimal("3.00"),
        prior_accumulated_depreciation=Decimal("474073.97"),
        prior_accumulated_through_year=2019,
    )
    asset = get_asset(fa_db, asset_id)
    assert depreciation_for_year(asset, 2020) == Decimal("29629.62")
    assert accumulated_depreciation(asset, 2020) == Decimal("474073.97") + Decimal("29629.62")


def test_add_asset_rejects_invalid_rate(fa_db):
    """Rate must be in (0, 100]."""
    with pytest.raises(ValidationError, match="depreciation_rate"):
        add_asset(
            fa_db,
            label="X",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
            depreciation_rate=Decimal("0"),
        )
    with pytest.raises(ValidationError, match="depreciation_rate"):
        add_asset(
            fa_db,
            label="X",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
            depreciation_rate=Decimal("101"),
        )


def test_update_asset_depreciation_rate(fa_db):
    """Rate can be set via update_asset."""
    asset_id = _add_sample_building(fa_db)
    update_asset(fa_db, asset_id, depreciation_rate=5.0)
    asset = get_asset(fa_db, asset_id)
    assert asset.depreciation_rate == Decimal("5")
    assert annual_depreciation(asset) == Decimal("5000.00")


def test_import_register_csv(fa_db):
    csv_path = _write_register_csv(
        [
            "Bâtiment,221,6302,2219,2020-06-15,100000,20,0,Main building",
            "Mobilier,240,6303,2409,2021-03-01,5000,5,500,Office furniture",
        ]
    )
    result = import_register_csv(fa_db, csv_path)
    assert result.inserted == 2
    assert result.warnings == []

    assets = list_assets(fa_db)
    assert len(assets) == 2
    assert assets[0].label == "Bâtiment"
    assert assets[1].residual_value == Decimal("500")


def test_import_register_csv_missing_column(fa_db):
    csv_path = Path(NamedTemporaryFile("w", suffix=".csv", delete=False).name)  # noqa: SIM115
    csv_path.write_text("label,asset_account\nfoo,221\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="Missing required columns"):
        import_register_csv(fa_db, csv_path)


# ── Pro rata temporis tests ─────────────────────────────────────────────


def test_pro_rata_fraction_mid_year(fa_db):
    """Mid-year acquisition returns correct day-fraction."""
    asset_id = _add_sample_building(fa_db, year="2020")
    asset = get_asset(fa_db, asset_id)
    # 2020-06-15 → 200 days remaining in 366-day leap year
    assert _pro_rata_fraction(asset) == Decimal("200") / Decimal("366")


def test_pro_rata_fraction_jan1_is_full(fa_db):
    """Jan 1 acquisition yields fraction = 1 (no tail year needed)."""
    asset_id = add_asset(
        fa_db,
        label="Jan1",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2021-01-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
    )
    asset = get_asset(fa_db, asset_id)
    assert _pro_rata_fraction(asset) == Decimal("1")


def test_pro_rata_jan1_no_extra_year(fa_db):
    """Jan 1 acquisition has exactly `life` schedule rows, no tail."""
    asset_id = add_asset(
        fa_db,
        label="Jan1",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2021-01-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
    )
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    assert len(schedule) == 5
    assert schedule[0].annual_depreciation == Decimal("2000.00")
    assert schedule[-1].year == 2025
    assert schedule[-1].net_book_value == Decimal("0")


def test_pro_rata_schedule_total_equals_cost(fa_db):
    """Total depreciation over the full schedule equals cost - residual."""
    asset_id = add_asset(
        fa_db,
        label="Desk",
        asset_account="240",
        depreciation_account="6303",
        accumulated_account="2409",
        acquisition_date="2021-09-01",
        acquisition_cost=Decimal("3000"),
        useful_life_years=5,
        residual_value=Decimal("300"),
    )
    asset = get_asset(fa_db, asset_id)
    schedule = depreciation_schedule(asset)
    total = sum(r.annual_depreciation for r in schedule)
    assert total == asset.acquisition_cost - asset.residual_value


def test_pro_rata_dec31_acquisition(fa_db):
    """Dec 31 acquisition gives 1 day in the first year."""
    asset_id = add_asset(
        fa_db,
        label="Dec31",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2021-12-31",
        acquisition_cost=Decimal("36500"),
        useful_life_years=10,
    )
    asset = get_asset(fa_db, asset_id)
    # 1 day out of 365
    first_year = depreciation_for_year(asset, 2021)
    annual = annual_depreciation(asset)  # 3650
    assert first_year == (annual * Decimal("1") / Decimal("365")).quantize(Decimal("0.01"))
    schedule = depreciation_schedule(asset)
    assert len(schedule) == 11
    assert schedule[-1].net_book_value == Decimal("0")


def test_pro_rata_carryover_uses_full_year(fa_db):
    """Carry-over assets always return fraction = 1 (pro rata was in prior system)."""
    asset_id = add_asset(
        fa_db,
        label="Carried",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2015-07-01",
        acquisition_cost=Decimal("50000"),
        useful_life_years=20,
        prior_accumulated_depreciation=Decimal("12500"),
        prior_accumulated_through_year=2020,
    )
    asset = get_asset(fa_db, asset_id)
    assert _pro_rata_fraction(asset) == Decimal("1")
    assert depreciation_for_year(asset, 2021) == annual_depreciation(asset)


def test_pro_rata_depreciation_for_period_first_year(fa_db):
    """In the acquisition year, period depreciation reflects pro rata."""
    add_asset(
        fa_db,
        label="Mid-year",
        asset_account="240",
        depreciation_account="6303",
        accumulated_account="2409",
        acquisition_date="2021-09-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
    )
    periods = depreciation_for_period(fa_db, "2021-01-01", "2021-12-31")
    assert len(periods) == 1
    # Sep 1 → Dec 31 = 122 days out of 365
    expected = (Decimal("2000") * Decimal("122") / Decimal("365")).quantize(Decimal("0.01"))
    assert periods[0].expense == expected


def test_auto_creates_missing_depreciation_accounts(db_conn):
    """Depreciation and accumulated accounts are auto-created if missing."""
    add_account(db_conn, "250", "Immob. en location-financement", "asset")
    # Do NOT pre-create 2509 or 6302 — they should be auto-created
    asset_id = add_asset(
        db_conn,
        label="Leased vehicle",
        asset_account="250",
        depreciation_account="6302",
        accumulated_account="2509",
        acquisition_date="2024-01-15",
        acquisition_cost=Decimal("30000"),
        useful_life_years=5,
    )
    assert asset_id > 0
    # Verify accounts were created
    row = db_conn.execute("SELECT label, account_type FROM accounts WHERE code = '2509'").fetchone()
    assert row is not None
    assert row["account_type"] == "asset"
    row = db_conn.execute("SELECT label, account_type FROM accounts WHERE code = '6302'").fetchone()
    assert row is not None
    assert row["account_type"] == "expense"


def test_auto_create_still_fails_for_missing_asset_account(db_conn):
    """The asset account itself must exist — only derived accounts are auto-created."""
    with pytest.raises(ValidationError, match="does not exist"):
        add_asset(
            db_conn,
            label="Ghost asset",
            asset_account="299",
            depreciation_account="6302",
            accumulated_account="2999",
            acquisition_date="2024-01-15",
            acquisition_cost=Decimal("5000"),
            useful_life_years=5,
        )


# ---------------------------------------------------------------------------
# VAT-aware net acquisition cost (read-time derivation)
# ---------------------------------------------------------------------------


@pytest.fixture
def fa_vat_db(db_conn):
    """DB with accounts, bank account, bank TX, document with VAT lines, and allocation."""

    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2490", "Amort. mobilier", "asset")
    add_account(db_conn, "6304", "Dotation amort. mob.", "expense")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "5501", "Banque KBC", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")

    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE999', 'EUR', '5501')"
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Supplier A', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE999', '2025-01-15', '2025-01-15', '-1210.00', "
        "'Supplier A', 'REF1', 'b1', '5501', ?)",
        (entity_id,),
    )
    bt_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) "
        "VALUES ('DOC1', 'h1', 'purchase_invoice', '1000.00', '210.00', "
        "'1210.00', 'Supplier A', 'INV001', '2025-01-15', 'test.pdf', ?)",
        (entity_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('DOC1', '0.21', '1000.00', '210.00', '83')"
    )

    # Journal entry (2-line gross: 240 debit / 5501 credit)
    db_conn.execute(
        "INSERT INTO journal_entries "
        "(journal_code, entry_date, description, bank_transaction_id) "
        "VALUES ('ACH', '2025-01-15', 'Furniture', ?)",
        (bt_id,),
    )
    je_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    db_conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '240', '1210.00', '0')",
        (je_id,),
    )
    db_conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '5501', '0', '1210.00')",
        (je_id,),
    )

    # Allocation linking bank TX to document
    db_conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, 'DOC1', '-1210.00', ?)",
        (bt_id, je_id),
    )

    db_conn.commit()
    return db_conn, bt_id


def test_recoverable_vat_basic(fa_vat_db):
    """21% recoverable VAT is correctly derived from allocation chain."""
    from komptine.fixed_assets import recoverable_vat_for_transactions

    conn, bt_id = fa_vat_db
    result = recoverable_vat_for_transactions(conn, [bt_id])
    assert result[bt_id] == Decimal("210.00")


def test_net_acquisition_cost_property(fa_vat_db):
    """net_acquisition_cost = gross - recoverable VAT."""
    conn, bt_id = fa_vat_db
    asset_id = add_asset(
        conn,
        label="Furniture",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )
    asset = get_asset(conn, asset_id)
    assert asset.acquisition_cost == Decimal("1210.00")
    assert asset.recoverable_vat == Decimal("210.00")
    assert asset.net_acquisition_cost == Decimal("1000.00")


def _allocate_across_two_dates(conn):
    """One payment settles half of each of two invoices a day apart."""
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, amount_excl_vat, "
        "vat_amount, amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) SELECT 'DOC2', 'h2', document_type, amount_excl_vat, "
        "vat_amount, amount_incl_vat, supplier_or_customer, 'INV002', '2025-01-16', "
        "'test2.pdf', entity_id FROM documents WHERE id = 'DOC1'"
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('DOC2', '0.21', '1000.00', '210.00', '83')"
    )
    conn.execute("UPDATE allocations SET allocated_amount = '-605.00' WHERE document_id = 'DOC1'")
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount, "
        "journal_entry_id) SELECT bank_transaction_id, 'DOC2', allocated_amount, "
        "journal_entry_id FROM allocations WHERE document_id = 'DOC1'"
    )
    conn.commit()


def test_asset_vat_uses_each_invoice_date_for_a_mixed_use_rate(fa_vat_db):
    conn, tx = fa_vat_db
    _allocate_across_two_dates(conn)
    asset_id = _vat_asset(conn, tx)
    accounts.set_vat_deductibility(
        conn,
        "240",
        Decimal("0.5"),
        effective_from="2025-01-16",
        basis="Half business use",
        username="agent",
    )
    # Each invoice contributes 105.00 in VAT. Only the second is half deductible.
    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("157.50")
    assert asset.net_acquisition_cost == Decimal("1052.50")
    assert list_assets(conn)[0].recoverable_vat == asset.recoverable_vat
    update_asset(conn, asset_id, recoverable_vat_override=Decimal("100.00"))
    assert get_asset(conn, asset_id).recoverable_vat == Decimal("100.00")


def test_asset_override_cannot_recover_the_exempt_share_of_a_mixed_payment(fa_vat_db):
    """One payment settles half of each of two invoices across a regime change."""
    from komptine.company import set_company

    conn, tx = fa_vat_db
    _allocate_across_two_dates(conn)
    set_company(conn, {"vat_regime": "exempt"}, username="agent", effective_from="2025-01-16")
    asset_id = add_asset(
        conn,
        label="Furniture",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=tx,
    )
    assert get_asset(conn, asset_id).recoverable_vat == Decimal("105.00")
    with pytest.raises(ValidationError, match="recoverable_vat_override"):
        update_asset(conn, asset_id, recoverable_vat_override=Decimal("210.00"))

    # Even an earlier override must not make the register diverge from the books.
    conn.execute(
        "UPDATE fixed_assets SET recoverable_vat_override = '210.00' WHERE id = ?", (asset_id,)
    )
    assert get_asset(conn, asset_id).recoverable_vat == Decimal("105.00")
    assert list_assets(conn)[0].recoverable_vat == Decimal("105.00")
    tb = {r.account_code: r for r in trial_balance(conn, None, "2025-12-31")}
    assert tb["240"].closing_debit == get_asset(conn, asset_id).net_acquisition_cost
    update_asset(conn, asset_id, recoverable_vat_override=Decimal("50.00"))
    assert get_asset(conn, asset_id).recoverable_vat == Decimal("50.00")


def test_add_asset_rejects_net_cost_when_linked_to_booking(fa_vat_db):
    """Passing the ex-VAT (net) cost while linking the booking is a hard error.

    The booking debits 1210.00 (gross) to account 240, so 1000.00 (net) must be
    rejected — otherwise the engine would net the recoverable VAT off an
    already-net figure, silently under-depreciating.
    """
    from komptine.exceptions import ValidationError

    conn, bt_id = fa_vat_db
    with pytest.raises(ValidationError, match="does not match the gross amount booked"):
        add_asset(
            conn,
            label="Furniture",
            asset_account="240",
            depreciation_account="6304",
            accumulated_account="2490",
            acquisition_date="2025-01-15",
            acquisition_cost=Decimal("1000.00"),  # net, not the 1210.00 gross
            useful_life_years=5,
            bank_transaction_id=bt_id,
        )


def test_net_acquisition_cost_no_bank_tx(fa_vat_db):
    """Without bank_transaction_id, net == gross."""
    conn, _bt_id = fa_vat_db
    asset_id = add_asset(
        conn,
        label="Manual asset",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("5000.00"),
        useful_life_years=10,
    )
    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("0")
    assert asset.net_acquisition_cost == Decimal("5000.00")


def test_account_vat_deductibility_car_vs_other():
    """Passenger-car accounts are capped at 35%; others are fully deductible."""
    from komptine.vat import resolve_vat_deductibility

    assert resolve_vat_deductibility("241") == Decimal("0.35")  # car purchase
    assert resolve_vat_deductibility("6140") == Decimal("0.35")  # fuel
    assert resolve_vat_deductibility("6141") == Decimal("0.35")  # car maintenance
    assert resolve_vat_deductibility("6144") == Decimal("0.35")  # passenger-car leasing/rental
    assert resolve_vat_deductibility("6149") == Decimal("0.35")  # other car costs
    assert resolve_vat_deductibility("240") == Decimal("1")  # furniture
    assert resolve_vat_deductibility("6134") == Decimal("1")  # transport (3rd-party)
    assert resolve_vat_deductibility("6491") == Decimal("0")  # deductible donation (gift, no VAT)


def test_car_vat_capped_at_35pct(fa_vat_db):
    """A passenger car (account 241) recovers only the 35% VAT lump-sum; the
    non-deductible 65% capitalises into the asset and raises depreciation."""
    from komptine.fixed_assets import annual_depreciation

    conn, bt_id = fa_vat_db
    add_account(conn, "241", "Matériel roulant", "asset")
    asset_id = add_asset(
        conn,
        label="Company car",
        asset_account="241",
        depreciation_account="6302",
        accumulated_account="2419",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )
    asset = get_asset(conn, asset_id)
    # 210 VAT × 35% = 73.50 recoverable; the other 136.50 capitalises
    assert asset.recoverable_vat == Decimal("73.50")
    assert asset.net_acquisition_cost == Decimal("1136.50")
    assert annual_depreciation(asset) == Decimal("227.30")  # 1136.50 / 5


def test_depreciation_uses_net_cost(fa_vat_db):
    """Depreciation is computed on net (VAT-exclusive) cost."""
    conn, bt_id = fa_vat_db
    asset_id = add_asset(
        conn,
        label="Furniture",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )
    asset = get_asset(conn, asset_id)
    # net = 1000, 5 years → 200/year
    assert annual_depreciation(asset) == Decimal("200.00")


def test_recoverable_vat_non_vat_grid_excluded(fa_vat_db):
    """TAX grid VAT is not recoverable."""
    from komptine.fixed_assets import recoverable_vat_for_transactions

    conn, _bt_id = fa_vat_db
    entity_id = conn.execute("SELECT id FROM entities WHERE name = 'Supplier A'").fetchone()["id"]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE999', '2025-02-01', '2025-02-01', '-500.00', "
        "'Supplier A', 'REF2', 'b2', '5501', ?)",
        (entity_id,),
    )
    bt2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) "
        "VALUES ('DOC_TAX', 'h_tax', 'purchase_invoice', '500.00', '0', "
        "'500.00', 'Supplier A', 'TAX001', '2025-02-01', 'test.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('DOC_TAX', '0', '500.00', '0', 'TAX')"
    )

    je2 = conn.execute(
        "INSERT INTO journal_entries "
        "(journal_code, entry_date, description, bank_transaction_id) "
        "VALUES ('ACH', '2025-02-01', 'Tax', ?)",
        (bt2,),
    ).lastrowid

    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, 'DOC_TAX', '-500.00', ?)",
        (bt2, je2),
    )
    conn.commit()

    result = recoverable_vat_for_transactions(conn, [bt2])
    assert result.get(bt2, Decimal("0")) == Decimal("0")


def test_recoverable_vat_partial_allocation(fa_vat_db):
    """VAT is scaled proportionally for partial allocations."""
    from komptine.fixed_assets import recoverable_vat_for_transactions

    conn, _bt_id = fa_vat_db
    entity_id = conn.execute("SELECT id FROM entities WHERE name = 'Supplier A'").fetchone()["id"]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE999', '2025-03-01', '2025-03-01', '-605.00', "
        "'Supplier A', 'REF3', 'b3', '5501', ?)",
        (entity_id,),
    )
    bt3 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) "
        "VALUES ('DOC_PART', 'h_part', 'purchase_invoice', '1000.00', '210.00', "
        "'1210.00', 'Supplier A', 'PART001', '2025-03-01', 'test.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('DOC_PART', '0.21', '1000.00', '210.00', '83')"
    )

    je3 = conn.execute(
        "INSERT INTO journal_entries "
        "(journal_code, entry_date, description, bank_transaction_id) "
        "VALUES ('ACH', '2025-03-01', 'Partial', ?)",
        (bt3,),
    ).lastrowid

    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, 'DOC_PART', '-605.00', ?)",
        (bt3, je3),
    )
    conn.commit()

    result = recoverable_vat_for_transactions(conn, [bt3])
    # 210 * (605/1210) = 105.00
    assert result[bt3] == Decimal("105.00")


def test_list_assets_batch_vat(fa_vat_db):
    """list_assets populates recoverable_vat in a single batch."""
    conn, bt_id = fa_vat_db
    add_asset(
        conn,
        label="With VAT",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )
    add_asset(
        conn,
        label="No bank TX",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-20",
        acquisition_cost=Decimal("5000.00"),
        useful_life_years=10,
    )
    assets = list_assets(conn)
    vat_asset = next(a for a in assets if a.label == "With VAT")
    no_tx_asset = next(a for a in assets if a.label == "No bank TX")
    assert vat_asset.recoverable_vat == Decimal("210.00")
    assert vat_asset.net_acquisition_cost == Decimal("1000.00")
    assert no_tx_asset.recoverable_vat == Decimal("0")
    assert no_tx_asset.net_acquisition_cost == Decimal("5000.00")


def test_list_assets_loads_vat_overrides_once(fa_vat_db, monkeypatch):
    """The VAT-deductibility overrides are loaded once
    per register load, not once per asset.

    ``_recoverable_after_cap`` running ``load_vat_deductibility_overrides``
    (a full ``SELECT * FROM account_vat_deductibility``) on every asset would make
    a large register do as many identical remote round trips.
    """
    import komptine.vat as vat_mod

    conn, bt_id = fa_vat_db
    # One asset per booking — the register refuses two on the same transaction
    # (they would net the same derived VAT off both bases), so give each its own.
    for i in range(5):
        if i:
            conn.execute(
                "INSERT INTO bank_transactions "
                "(bank_account, tx_date, booking_date, amount, counterparty_name, "
                "bank_ref, import_batch, account_code) "
                "VALUES ('BE999', '2025-01-15', '2025-01-15', '-1210.00', "
                "'Supplier A', ?, 'b1', '5501')",
                (f"REFX{i}",),
            )
            bt_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        add_asset(
            conn,
            label=f"Asset {i}",
            asset_account="240",
            depreciation_account="6304",
            accumulated_account="2490",
            acquisition_date=f"2025-01-{15 + i:02d}",
            acquisition_cost=Decimal("1210.00"),
            useful_life_years=5,
            bank_transaction_id=bt_id,
        )

    real = vat_mod.load_vat_deductibility_overrides
    calls = 0

    def _counting(conn):
        nonlocal calls
        calls += 1
        return real(conn)

    monkeypatch.setattr(vat_mod, "load_vat_deductibility_overrides", _counting)

    assets = list_assets(conn)
    assert len([a for a in assets if a.bank_transaction_id]) == 5
    assert calls == 1


def _book_partial_capitalisation(conn, *, asset_account="240", expense_account="6110"):
    """One invoice, one payment, booked half to an asset and half to an expense.

    The shape komptine's splitting workflow produces: 12,100.00 gross
    settling a single 21% invoice, of which 6,050.00 is capitalised.
    """
    add_account(conn, expense_account, "Entretien", "expense")
    entity_id = conn.execute("SELECT id FROM entities WHERE name = 'Supplier A'").fetchone()["id"]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE999', '2025-04-01', '2025-04-01', '-12100.00', "
        "'Supplier A', 'REF_SPLIT', 'b4', '5501', ?)",
        (entity_id,),
    )
    bt_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, amount_excl_vat, vat_amount, "
        "amount_incl_vat, supplier_or_customer, document_number, document_date, "
        "source_file, entity_id) "
        "VALUES ('DOC_SPLIT', 'h_split', 'purchase_invoice', '10000.00', '2100.00', "
        "'12100.00', 'Supplier A', 'SPLIT001', '2025-04-01', 'test.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('DOC_SPLIT', '0.21', '10000.00', '2100.00', '83')"
    )
    je_id = conn.execute(
        "INSERT INTO journal_entries "
        "(journal_code, entry_date, description, bank_transaction_id) "
        "VALUES ('ACH', '2025-04-01', 'Works, partly capitalised', ?)",
        (bt_id,),
    ).lastrowid
    for account_code in (asset_account, expense_account):
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, ?, '6050.00', '0')",
            (je_id, account_code),
        )
    conn.execute(
        "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
        "VALUES (?, '5501', '0', '12100.00')",
        (je_id,),
    )
    conn.execute(
        "INSERT INTO allocations "
        "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
        "VALUES (?, 'DOC_SPLIT', '-12100.00', ?)",
        (bt_id, je_id),
    )
    conn.commit()
    return bt_id


def test_split_capitalisation_nets_only_its_own_line_vat(fa_vat_db):
    """A partially capitalised invoice nets its line's VAT, not the whole one.

    Netting the full 2,100.00 off a 6,050.00 line-sized cost understated the
    depreciable base by half the invoice's VAT — and on a smaller asset line it
    would drive it negative. The share is the one the VAT
    expansion and the register-coverage audit band already use.
    """
    conn, _bt_id = fa_vat_db
    bt_id = _book_partial_capitalisation(conn)
    asset_id = add_asset(
        conn,
        label="Capitalised half",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-01",
        acquisition_cost=Decimal("6050.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )

    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("1050.00")
    assert asset.net_acquisition_cost == Decimal("5000.00")
    # The register load takes the same route as the single-asset read.
    listed = next(a for a in list_assets(conn) if a.id == asset_id)
    assert listed.recoverable_vat == Decimal("1050.00")


def test_split_capitalisation_agrees_with_the_audit_band(fa_vat_db):
    """Register and audit band must not disagree by construction.

    ``_check_fixed_asset_register_coverage`` accepts a register between the
    gross GL debits and those debits minus the recoverable VAT it apportions
    per line. A register netting a *different* VAT lands outside a band derived
    from the same booking — which is what a per-transaction netting did on a
    split capitalisation.
    """
    from komptine.audit import _recoverable_vat_on_asset_debits

    conn, plain_bt_id = fa_vat_db
    split_bt_id = _book_partial_capitalisation(conn)
    for label, bt_id, cost in (
        ("Whole payment", plain_bt_id, Decimal("1210.00")),
        ("Capitalised half", split_bt_id, Decimal("6050.00")),
    ):
        add_asset(
            conn,
            label=label,
            asset_account="240",
            depreciation_account="6304",
            accumulated_account="2490",
            acquisition_date="2025-04-01",
            acquisition_cost=cost,
            useful_life_years=5,
            bank_transaction_id=bt_id,
        )

    band = _recoverable_vat_on_asset_debits(conn, 2025)
    netted = sum(a.recoverable_vat for a in list_assets(conn) if a.asset_account == "240")
    # 210.00 on the unsplit payment + half of the split invoice's 2,100.00.
    assert netted == Decimal("1260.00")
    assert band["240"] == netted


def test_split_asset_vat_depends_on_the_invoice_date_and_asset_share(fa_vat_db):
    conn, _ = fa_vat_db
    tx = _book_partial_capitalisation(conn)
    accounts.set_vat_deductibility(
        conn,
        "240",
        Decimal("0.5"),
        effective_from="2025-04-01",
        basis="Half business use",
        username="agent",
    )
    accounts.set_vat_deductibility(
        conn,
        "240",
        Decimal("1"),
        effective_from="2025-04-02",
        basis="Wholly business use",
        username="agent",
    )
    asset_id = add_asset(
        conn,
        label="Capitalised half",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-02",
        acquisition_cost=Decimal("6050.00"),
        useful_life_years=5,
        bank_transaction_id=tx,
    )
    # Half of the invoice's VAT belongs to this account and half of that is deductible.
    assert get_asset(conn, asset_id).recoverable_vat == Decimal("525.00")
    assert list_assets(conn)[0].net_acquisition_cost == Decimal("5525.00")


def test_split_booking_without_the_asset_account_nets_nothing(fa_vat_db, caplog):
    """No line on the register's account → nothing to attribute, and say so."""
    conn, _bt_id = fa_vat_db
    add_account(conn, "230", "Installations", "asset")
    bt_id = _book_partial_capitalisation(conn)
    asset_id = add_asset(
        conn,
        label="Registered elsewhere",
        asset_account="230",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-01",
        acquisition_cost=Decimal("6050.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )

    with caplog.at_level("WARNING", logger="komptine.fixed_assets"):
        asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("0")
    assert asset.net_acquisition_cost == Decimal("6050.00")
    assert "recoverable_vat_override" in caplog.text


def test_split_capitalisation_override_still_wins(fa_vat_db):
    """An explicit decision is final, split or not."""
    conn, _bt_id = fa_vat_db
    bt_id = _book_partial_capitalisation(conn)
    asset_id = add_asset(
        conn,
        label="Capitalised half",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-04-01",
        acquisition_cost=Decimal("6050.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
    )
    update_asset(conn, asset_id, recoverable_vat_override=Decimal("0"))

    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("0")
    assert asset.net_acquisition_cost == Decimal("6050.00")


def test_add_asset_accepts_none_category(fa_db):
    asset_id = add_asset(
        fa_db,
        label="Voiture de société",
        asset_account="240",
        depreciation_account="6303",
        accumulated_account="2409",
        acquisition_date="2023-03-01",
        acquisition_cost=Decimal("25000"),
        useful_life_years=5,
        deduction_category="none",
    )
    assert get_asset(fa_db, asset_id).deduction_category == "none"


def test_add_asset_rejects_invalid_category(fa_db):
    with pytest.raises(ValidationError, match="deduction_category"):
        add_asset(
            fa_db,
            label="X",
            asset_account="240",
            depreciation_account="6303",
            accumulated_account="2409",
            acquisition_date="2023-03-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
            deduction_category="excluded",
        )


def test_update_asset_leaves_the_tax_positions_to_their_writers(fa_db):
    """The Cadre VI category and the attestation are positions on the return:
    update_asset refuses both, so no path changes them without a reason."""
    asset_id = _add_sample_building(fa_db)
    for field, value in (("deduction_category", "energy"), ("deduction_attestation", "A-1")):
        with pytest.raises(ValidationError, match="set_deduction_category"):
            update_asset(fa_db, asset_id, **{field: value})
    asset = get_asset(fa_db, asset_id)
    assert (asset.deduction_category, asset.deduction_attestation) == (None, None)


def test_update_asset_category_allowed_on_closed_year(fa_db):
    from komptine.fixed_assets import set_deduction_attestation, set_deduction_category

    """deduction_category is non-financial metadata: it only affects the
    read-time Cadre VI, so it stays editable on closed-year assets (the
    réclamation workflow classifies assets acquired in filed years)."""
    asset_id = _add_sample_building(fa_db, year="2020")
    _close_year(fa_db, 2020)
    set_deduction_category(fa_db, asset_id, "energy", username="t", reason="heat pump")
    set_deduction_attestation(fa_db, asset_id, "REG-2020-7", username="t", reason="received")
    asset = get_asset(fa_db, asset_id)
    assert (asset.deduction_category, asset.deduction_attestation) == ("energy", "REG-2020-7")


def test_set_deduction_category_is_audited_with_its_reason(fa_db):
    """A capitalised repair taken out of Cadre VI is a position on the return:
    the dedicated writer refuses it without a reason or a username, works on a
    closed year, and logs old → new with the reason."""
    import json

    from komptine.fixed_assets import set_deduction_category

    asset_id = _add_sample_building(fa_db, year="2020")
    _close_year(fa_db, 2020)
    with pytest.raises(ValidationError, match="reason"):
        set_deduction_category(fa_db, asset_id, "none", username="tester", reason="  ")
    with pytest.raises(ValidationError, match="username"):
        set_deduction_category(fa_db, asset_id, "none", username=" ", reason="réparation")
    with pytest.raises(ValidationError, match="deduction_category"):
        set_deduction_category(fa_db, asset_id, "bogus", username="tester", reason="x")
    assert get_asset(fa_db, asset_id).deduction_category is None

    set_deduction_category(
        fa_db, asset_id, "none", username="tester", reason="entretien capitalisé, pas un actif neuf"
    )
    assert get_asset(fa_db, asset_id).deduction_category == "none"
    row = fa_db.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type = 'fixed_asset' "
        "AND entity_id = ? ORDER BY id DESC LIMIT 1",
        (str(asset_id),),
    ).fetchone()
    changes = json.loads(row["changes"])
    assert row["username"] == "tester"
    assert changes["deduction_category"] == {"old": None, "new": "none"}
    assert changes["reason"]["new"] == "entretien capitalisé, pas un actif neuf"


# --- Disposal: the register must stop at the disposal date ---
#
# A disposal entry credits the gross asset and debits the 2x9 contra account for
# all of its depreciation, booked or left to the register. What the income
# statements added for it stays on the derived contra row: that debit takes it off.
# The sale itself is in ``test_asset_sale.py``.


def _book_disposal(conn, *, gross, accumulated, proceeds, entry_date):
    """Book a disposal: debit the 2x9 contra + proceeds + loss, credit gross."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    loss = Decimal(gross) - Decimal(accumulated) - Decimal(proceeds)
    create_journal_entry(
        conn,
        entry_date,
        "OD",
        "Cession",
        [
            JournalEntryLine("416", Decimal(proceeds), Decimal("0")),
            JournalEntryLine("2219", Decimal(accumulated), Decimal("0")),
            JournalEntryLine("661", loss, Decimal("0")),
            JournalEntryLine("221", Decimal("0"), Decimal(gross)),
        ],
    )
    conn.commit()


def test_accumulated_depreciation_freezes_at_disposal(fa_db):
    """A sold asset stops depreciating — accumulated freezes at the disposal year.

    The disposal year charges pro rata for the days held (Jan 1 → Oct 30, the
    transfer day belongs to the buyer): 5000 x 303/365 = 4150.68.
    """
    asset_id = _add_sample_building(fa_db, year="2020")
    update_asset(fa_db, asset_id, disposal_date="2022-10-31")
    asset = get_asset(fa_db, asset_id)

    # 2020 pro rata 2732.24 + 2021 5000 + 2022 pro rata 4150.68, then frozen.
    assert accumulated_depreciation(asset, 2021) == Decimal("7732.24")
    assert depreciation_for_year(asset, 2022) == Decimal("4150.68")
    assert accumulated_depreciation(asset, 2022) == Decimal("11882.92")
    assert accumulated_depreciation(asset, 2023) == Decimal("11882.92")
    assert accumulated_depreciation(asset, 2030) == Decimal("11882.92")


def test_january_first_disposal_charges_nothing_in_transfer_year(fa_db):
    """A transfer effective Jan 1 leaves the whole transfer year uncharged.

    A disposal on 1 January: the seller held the asset for zero
    days of that year — accumulated stays frozen at the prior year-end and the
    moins-value carries the entire NBV difference.
    """
    asset_id = _add_sample_building(fa_db, year="2020")
    update_asset(fa_db, asset_id, disposal_date="2023-01-01")
    asset = get_asset(fa_db, asset_id)

    assert depreciation_for_year(asset, 2022) == Decimal("5000")
    assert depreciation_for_year(asset, 2023) == Decimal("0")
    assert accumulated_depreciation(asset, 2022) == Decimal("12732.24")
    assert accumulated_depreciation(asset, 2023) == Decimal("12732.24")
    # Nothing is booked: the derived contra row stands still from there on.
    assert accumulated_by_account(fa_db, "2022-12-31") == {"2219": Decimal("12732.24")}
    assert accumulated_by_account(fa_db, "2023-12-31") == {"2219": Decimal("12732.24")}


def test_accumulated_and_charge_agree_after_disposal(fa_db):
    """accumulated_depreciation and depreciation_for_year must not diverge:
    zero charge after disposal implies a flat accumulated total."""
    asset_id = _add_sample_building(fa_db, year="2020")
    update_asset(fa_db, asset_id, disposal_date="2022-10-31")
    asset = get_asset(fa_db, asset_id)

    for year in range(2023, 2031):
        assert depreciation_for_year(asset, year) == Decimal("0")
        delta = accumulated_depreciation(asset, year) - accumulated_depreciation(asset, year - 1)
        assert delta == Decimal("0"), f"{year}: accumulated moved without a charge"


def test_accumulated_by_account_freezes_with_a_disposed_asset(fa_db):
    """What the income statements added stays, for the entry of the sale to take off."""
    asset_id = _add_sample_building(fa_db, year="2020")
    update_asset(fa_db, asset_id, disposal_date="2022-10-31")

    assert accumulated_by_account(fa_db, "2021-12-31") == {"2219": Decimal("7732.24")}
    # The disposal year's own share is the last one.
    assert accumulated_by_account(fa_db, "2022-12-31") == {"2219": Decimal("11882.92")}
    assert accumulated_by_account(fa_db, "2030-12-31") == {"2219": Decimal("11882.92")}


def test_disposed_asset_keeps_other_assets_row_intact(fa_db):
    """After the sale, 2219 holds the depreciation of the asset still held, and no other."""
    add_account(fa_db, "416", "Créances diverses", "asset")
    add_account(fa_db, "661", "Moins-values sur réalisations", "expense")
    keep = _add_sample_building(fa_db, label="Keep", year="2020")
    sell = _add_sample_building(fa_db, label="Sell", year="2020")
    update_asset(fa_db, sell, disposal_date="2022-10-31")
    assert get_asset(fa_db, keep).disposal_date is None
    _book_disposal(
        fa_db,
        gross="100000",
        accumulated="11882.92",
        proceeds="80000",
        entry_date="2022-10-31",
    )

    # Only the surviving building's accumulated remains (2732.24 + 5000 + 5000).
    (row,) = [
        r
        for r in trial_balance(fa_db, from_date="2022-01-01", to_date="2022-12-31")
        if r.account_code == "2219"
    ]
    assert row.closing_credit - row.closing_debit == Decimal("12732.24")


def test_balance_sheet_balances_after_booked_disposal(fa_db):
    """The balance sheet balances after a disposal.

    Dotations booked as ODs, then a disposal entry that debits the 2x9 contra
    account.  A ``credit − debit`` netting would read that disposal debit as
    "the dotation was never booked" and re-add a synthetic contra row for an
    asset already off the ledger, so assets would fall short of liabilities+equity by
    exactly the disposal debit.
    """
    from komptine.journal import JournalEntryLine, create_journal_entry

    add_account(fa_db, "416", "Créances diverses", "asset")
    add_account(fa_db, "440", "Fournisseurs", "liability")
    add_account(fa_db, "661", "Moins-values sur réalisations", "expense")

    _add_sample_building(fa_db, year="2020")
    # Book the acquisition: without a gross GL cost there is nothing for the
    # disposal to credit out, and the ledger would go negative.
    create_journal_entry(
        fa_db,
        "2020-06-15",
        "OD",
        "Acquisition",
        [
            JournalEntryLine("221", Decimal("100000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("100000")),
        ],
    )
    fa_db.commit()
    # Book the register's own charges so the GL and the register agree.
    _book_dotation(fa_db, "2732.24", entry_date="2020-12-31")
    _book_dotation(fa_db, "5000", entry_date="2021-12-31")

    bs = balance_sheet(fa_db, "2021-12-31")
    assert bs.total_assets - bs.total_liabilities_equity == Decimal("0")

    # Sell it in 2022 for 80000 after booking the 2022 charge.
    asset_id = list_assets(fa_db)[0].id
    _book_dotation(fa_db, "5000", entry_date="2022-06-30")
    update_asset(fa_db, asset_id, disposal_date="2022-06-30")
    _book_disposal(
        fa_db,
        gross="100000",
        accumulated="12732.24",
        proceeds="80000",
        entry_date="2022-06-30",
    )

    bs = balance_sheet(fa_db, "2022-12-31")
    assert bs.total_assets - bs.total_liabilities_equity == Decimal("0")
    # The gross asset and its contra are both off the books.
    assert [r for r in bs.assets if r.account_code == "221"] == []
    assert [r for r in bs.assets if r.account_code == "2219"] == []

    # ...and it stays balanced in later years, with no phantom charge.
    for year in (2023, 2024, 2025):
        bs = balance_sheet(fa_db, f"{year}-12-31")
        assert bs.total_assets - bs.total_liabilities_equity == Decimal("0"), year
        pnl = profit_and_loss(fa_db, f"{year}-01-01", f"{year}-12-31")
        assert [r for r in pnl.rows if r.account_code == "6302"] == []


# --- Rounding: charges must sum to the base, without inventing a lump ---


def test_uneven_cost_fully_depreciates_no_stranded_cent(fa_db):
    """1237.51 / 3 years quantizes to 412.50 → 3 x 412.50 = 1237.50.

    The stranded cent is not picked up a year AFTER the last charge by
    accumulated_depreciation's cap: accumulated would move while the charge was
    zero and the balance sheet would lose a cent.
    """
    asset_id = add_asset(
        fa_db,
        label="Matériel informatique",
        asset_account="240",
        depreciation_account="6303",
        accumulated_account="2409",
        acquisition_date="2022-01-01",
        acquisition_cost=Decimal("1237.51"),
        useful_life_years=3,
    )
    asset = get_asset(fa_db, asset_id)

    assert annual_depreciation(asset) == Decimal("412.50")
    # The last chargeable year (2024) absorbs the residual cent.
    assert depreciation_for_year(asset, 2022) == Decimal("412.50")
    assert depreciation_for_year(asset, 2023) == Decimal("412.50")
    assert depreciation_for_year(asset, 2024) == Decimal("412.51")
    assert depreciation_for_year(asset, 2025) == Decimal("0")

    # Fully depreciated at end of life, and flat thereafter.
    assert accumulated_depreciation(asset, 2024) == Decimal("1237.51")
    assert accumulated_depreciation(asset, 2025) == Decimal("1237.51")
    assert accumulated_depreciation(asset, 2030) == Decimal("1237.51")


def test_accumulated_never_moves_without_a_charge(fa_db):
    """The B/S identity depends on d(accumulated) == charge, every year.

    Asserted across a spread of awkward costs/lives/acquisition dates.
    """
    cases = [
        ("1237.51", 3, "2022-01-01"),
        ("1000", 3, "2020-01-01"),
        ("100", 7, "2021-03-15"),
        ("20000.07", 20, "2009-01-01"),
        ("1", 5, "2022-06-30"),
        ("99999.99", 33, "2020-11-24"),
    ]
    for cost, life, acq in cases:
        asset_id = add_asset(
            fa_db,
            label=f"{cost}/{life}",
            asset_account="240",
            depreciation_account="6303",
            accumulated_account="2409",
            acquisition_date=acq,
            acquisition_cost=Decimal(cost),
            useful_life_years=life,
        )
        asset = get_asset(fa_db, asset_id)
        start = int(acq[:4])
        for year in range(start, start + life + 4):
            delta = accumulated_depreciation(asset, year) - accumulated_depreciation(
                asset, year - 1
            )
            charge = depreciation_for_year(asset, year)
            assert delta == charge, f"{cost}/{life}@{acq} year {year}: {delta} != {charge}"


def test_charges_sum_to_base_for_uneven_costs(fa_db):
    """Total charges == cost - residual exactly, for costs that do not divide."""
    for cost, life, acq in [
        ("1237.51", 3, "2022-01-01"),
        ("100", 7, "2021-01-01"),
        ("20000.07", 20, "2009-01-01"),
        ("1000.01", 3, "2020-01-01"),
    ]:
        asset_id = add_asset(
            fa_db,
            label=f"{cost}/{life}",
            asset_account="240",
            depreciation_account="6303",
            accumulated_account="2409",
            acquisition_date=acq,
            acquisition_cost=Decimal(cost),
            useful_life_years=life,
        )
        asset = get_asset(fa_db, asset_id)
        total = sum((depreciation_for_year(asset, y) for y in range(2000, 2070)), Decimal("0"))
        assert total == Decimal(cost), f"{cost}/{life}: charges sum to {total}"
        # And the schedule agrees with the charges.
        sched = depreciation_schedule(asset)
        assert sched[-1].accumulated == Decimal(cost)
        assert sched[-1].net_book_value == Decimal("0")
        assert sum((r.annual_depreciation for r in sched), Decimal("0")) == Decimal(cost)


def test_rate_short_of_100pct_still_zeroes_out_at_end_of_life(fa_db):
    """3% over a 33-year life covers 99% — the last 1% is still charged.

    An arithmetic shortfall is not a reason to leave value sitting on an asset
    that has reached the end of its life.  Value that must NOT be depreciated is
    a residual_value, declared on the asset (see the test below).
    """
    asset_id = add_asset(
        fa_db,
        label="Immeuble 3%",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2020-01-01",
        acquisition_cost=Decimal("100000"),
        useful_life_years=33,
        depreciation_rate=Decimal("3"),
    )
    asset = get_asset(fa_db, asset_id)
    assert annual_depreciation(asset) == Decimal("3000.00")

    # A 3% schedule runs 33 1/3 years: 33 flat charges, then a PARTIAL final
    # year of 1000 in 2053 — never a doubled-up 4000 in 2052.  useful_life_years
    # (33) only approximates the rate, so the rate decides the length.
    assert depreciation_for_year(asset, 2020) == Decimal("3000.00")
    assert depreciation_for_year(asset, 2051) == Decimal("3000.00")
    assert depreciation_for_year(asset, 2052) == Decimal("3000.00")
    assert depreciation_for_year(asset, 2053) == Decimal("1000.00")
    assert depreciation_for_year(asset, 2054) == Decimal("0")

    # Exactly one distinct charge apart from the final partial year.
    sched = depreciation_schedule(asset)
    assert {r.annual_depreciation for r in sched[:-1]} == {Decimal("3000.00")}
    assert accumulated_depreciation(asset, 2053) == Decimal("100000.00")
    assert sched[-1].net_book_value == Decimal("0")


def test_residual_value_is_what_survives_end_of_life(fa_db):
    """A permanent, non-depreciable part is a declared residual_value.

    The final-year plug zeroes the asset against cost MINUS residual, so the
    residual is exactly what remains on the balance sheet forever.
    """
    asset_id = add_asset(
        fa_db,
        label="Travaux, part permanente",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2020-01-01",
        acquisition_cost=Decimal("12000"),
        useful_life_years=5,
        residual_value=Decimal("9600"),
    )
    asset = get_asset(fa_db, asset_id)
    # Only the 2400 depreciable part is spread over the life.
    assert annual_depreciation(asset) == Decimal("480.00")
    total = sum((depreciation_for_year(asset, y) for y in range(2020, 2040)), Decimal("0"))
    assert total == Decimal("2400.00")
    assert accumulated_depreciation(asset, 2024) == Decimal("2400.00")
    assert depreciation_schedule(asset)[-1].net_book_value == Decimal("9600.00")


def test_carryover_with_cent_light_prior_still_completes(fa_db):
    """A carry-over asset, works at 5% over 20 years, with a stored
    prior_accumulated 2 cents light after its 8 prior years.

    A carry-over asset zeroes out at end of life like any other — a carried-over
    rounding difference does not become a permanent balance.
    """
    asset_id = add_asset(
        fa_db,
        label="Travaux (5%)",
        asset_account="221",
        depreciation_account="6302",
        accumulated_account="2219",
        acquisition_date="2012-12-31",
        acquisition_cost=Decimal("20000.00"),
        useful_life_years=20,
        prior_accumulated_depreciation=Decimal("7999.98"),
        prior_accumulated_through_year=2019,
    )
    asset = get_asset(fa_db, asset_id)
    total = Decimal("7999.98") + sum(
        (depreciation_for_year(asset, y) for y in range(2020, 2040)), Decimal("0")
    )
    assert total == Decimal("20000.00")
    assert accumulated_depreciation(asset, 2031) == Decimal("20000.00")
    assert depreciation_schedule(asset)[-1].net_book_value == Decimal("0")


# ---------------------------------------------------------------------------
# recoverable_vat_override — VAT that was never deductible stays in the asset
# ---------------------------------------------------------------------------


def _vat_asset(conn, bt_id, **kw) -> int:
    return add_asset(
        conn,
        label="Furniture",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=5,
        bank_transaction_id=bt_id,
        **kw,
    )


def test_override_zero_depreciates_the_gross(fa_vat_db):
    """Non-deductible VAT is part of the acquisition value (art. 3:13 KB WVV)."""
    from komptine.fixed_assets import update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    assert get_asset(conn, asset_id).net_acquisition_cost == Decimal("1000.00")

    update_asset(conn, asset_id, recoverable_vat_override="0")

    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat_override == Decimal("0")
    assert asset.recoverable_vat == Decimal("0")
    assert asset.net_acquisition_cost == Decimal("1210.00")


def test_override_applies_in_the_list_path_too(fa_vat_db):
    """list_assets and get_asset must agree — both resolve through the override."""
    from komptine.fixed_assets import list_assets, update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    update_asset(conn, asset_id, recoverable_vat_override="0")

    listed = next(a for a in list_assets(conn) if a.id == asset_id)
    assert listed.recoverable_vat == Decimal("0")
    assert listed.net_acquisition_cost == Decimal("1210.00")


def test_override_partial_amount_is_taken_as_final(fa_vat_db):
    """A partial override is used as-is — the account cap is not re-applied."""
    from komptine.fixed_assets import update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    update_asset(conn, asset_id, recoverable_vat_override="84.00")  # 40% deductible

    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("84.00")
    assert asset.net_acquisition_cost == Decimal("1126.00")


def test_override_cleared_falls_back_to_the_derivation(fa_vat_db):
    """Clearing restores the derived figure — the override is not sticky."""
    from komptine.fixed_assets import update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    update_asset(conn, asset_id, recoverable_vat_override="0")
    update_asset(conn, asset_id, recoverable_vat_override=None)

    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat_override is None
    assert asset.recoverable_vat == Decimal("210.00")
    assert asset.net_acquisition_cost == Decimal("1000.00")


def test_override_rejects_more_than_the_cost(fa_vat_db):
    from komptine.fixed_assets import update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    with pytest.raises(ValidationError, match="recoverable_vat_override must be in"):
        update_asset(conn, asset_id, recoverable_vat_override="2000.00")
    with pytest.raises(ValidationError, match="recoverable_vat_override must be in"):
        update_asset(conn, asset_id, recoverable_vat_override="-1")


def test_override_drives_the_depreciation_schedule(fa_vat_db):
    """The depreciable base feeds the schedule, so the charge follows the gross."""
    from komptine.fixed_assets import depreciation_schedule, update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    before = depreciation_schedule(get_asset(conn, asset_id))
    assert sum(r.annual_depreciation for r in before) == Decimal("1000.00")

    update_asset(conn, asset_id, recoverable_vat_override="0")

    after = depreciation_schedule(get_asset(conn, asset_id))
    assert sum(r.annual_depreciation for r in after) == Decimal("1210.00")
    assert after[0].annual_depreciation > before[0].annual_depreciation


def test_one_asset_per_booking_is_enforced(fa_vat_db):
    """A second asset on the same payment would net the same VAT off both."""
    conn, bt_id = fa_vat_db
    _vat_asset(conn, bt_id)
    with pytest.raises(ValidationError, match="already carries fixed asset"):
        _vat_asset(conn, bt_id)


def test_second_asset_allowed_without_the_booking_link(fa_vat_db):
    """The escape hatch: register it unlinked, at its VAT-exclusive cost."""
    conn, bt_id = fa_vat_db
    _vat_asset(conn, bt_id)
    asset_id = add_asset(
        conn,
        label="Fitting",
        asset_account="240",
        depreciation_account="6304",
        accumulated_account="2490",
        acquisition_date="2025-01-15",
        acquisition_cost=Decimal("300.00"),
        useful_life_years=5,
    )
    asset = get_asset(conn, asset_id)
    assert asset.recoverable_vat == Decimal("0")
    assert asset.net_acquisition_cost == Decimal("300.00")


def test_relinking_the_same_asset_is_not_a_collision(fa_vat_db):
    """update_asset must not trip the guard on the asset's own row."""
    from komptine.fixed_assets import update_asset

    conn, bt_id = fa_vat_db
    asset_id = _vat_asset(conn, bt_id)
    update_asset(conn, asset_id, bank_transaction_id=bt_id, label="Furniture (renamed)")
    assert get_asset(conn, asset_id).label == "Furniture (renamed)"


def test_voided_asset_frees_its_booking(fa_vat_db):
    """Re-registering after a void must work — voided rows do not block."""
    from komptine.fixed_assets import void_asset

    conn, bt_id = fa_vat_db
    first = _vat_asset(conn, bt_id)
    void_asset(conn, first)
    second = _vat_asset(conn, bt_id)
    assert second != first
