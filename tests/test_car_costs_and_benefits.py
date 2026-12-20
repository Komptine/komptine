"""Car costs under art. 66 CIR92 and the 1206 car-benefit share: three rules pinned here.

* a car's DEPRECIATION is limited like its other costs — it lands on the shared
  dotation account, which no vehicle mapping reaches, so the fixed asset ↔
  vehicle link carries the car's rate;
* a plug-in hybrid carries two rates: its fossil fuel has its own cap, its
  other costs the car's rate;
* the 17 % / 40 % share of a car benefit in kind (1206) is declared, and it is
  taxed even in a loss year (art. 206/3 §1 carve-out).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import (
    CAR_BENEFIT_SECTION,
    compute_fiscal_tax,
    compute_tax_return,
    load_car_benefit,
    save_biztax_filing_data,
    save_car_benefit,
)
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.exceptions import KomptineError, ValidationError
from komptine.fixed_assets import add_asset, get_asset
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import dna_report
from komptine.vehicles import (
    add_expense_account,
    add_vehicle,
    compute_vehicle_deductibility,
    compute_vehicle_dna,
    delete_vehicle,
    get_vehicle,
    list_vehicle_assets,
    set_asset_vehicle,
    vehicle_income_deductibility_overrides,
)

ZERO = Decimal("0")


def _je(conn, date, journal, lines):
    return create_journal_entry(conn, date, journal, "t", lines)


def _line(account, debit="0", credit="0"):
    return JournalEntryLine(account, Decimal(debit), Decimal(credit))


@pytest.fixture
def car_db(db_conn):
    """A 2025 loss year with a PHEV (bought April 2024): depreciation 7000,
    fuel 2000, maintenance 400, and a 30000 opening loss."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("141", "Perte reportée", "equity"),
        ("241", "Matériel roulant", "asset"),
        ("2419", "Amort. matériel roulant", "asset"),
        ("550", "Banque", "asset"),
        ("6140", "Carburant", "expense"),
        ("6141", "Entretien véhicules", "expense"),
        ("6230", "Avantages sociaux en nature", "expense"),
        ("6232", "Éco-chèques", "expense"),
        ("6302", "Dotation amortissements", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    _je(
        db_conn,
        "2025-01-01",
        "OUV",
        [_line("550", debit="70000"), _line("141", debit="30000"), _line("100", credit="100000")],
    )
    _je(db_conn, "2025-03-01", "ACH", [_line("6140", debit="2000"), _line("550", credit="2000")])
    _je(db_conn, "2025-04-01", "ACH", [_line("6141", debit="400"), _line("550", credit="400")])
    _je(db_conn, "2025-12-31", "OD", [_line("6302", debit="7000"), _line("2419", credit="7000")])
    db_conn.commit()
    vid = add_vehicle(
        db_conn,
        description="Voiture hybride A",
        fuel_type="plugin_hybrid_gasoline",
        co2_gkm=32,
        acquisition_date="2024-04-01",
        vehicle_id="car-a",
    )
    add_expense_account(db_conn, vid, "6140")
    add_expense_account(db_conn, vid, "6141")
    asset_id = add_asset(
        db_conn,
        "Voiture hybride A",
        "241",
        "6302",
        "2419",
        "2025-01-01",
        "35000",
        5,
    )
    db_conn.commit()
    return db_conn, vid, asset_id


# ---------------------------------------------------------------------------
# Plug-in hybrid rates
# ---------------------------------------------------------------------------


def test_a_2024_plug_in_hybrid_has_a_fuel_rate_and_a_cost_rate(car_db):
    conn, vid, _ = car_db
    car = get_vehicle(conn, vid)
    # Ordered between 1.7.2023 and 31.12.2024: 75 % on car costs in 2025,
    # fossil fuel capped at 50 % — not the 50 % fossil phase-out on both.
    assert compute_vehicle_deductibility(car, 2025) == Decimal("0.75")
    assert compute_vehicle_deductibility(car, 2025, fuel=True) == Decimal("0.50")
    overrides = vehicle_income_deductibility_overrides(conn, 2025)
    assert overrides["6140"] == Decimal("0.50")
    assert overrides["6141"] == Decimal("0.75")


def test_a_self_charging_hybrid_is_still_a_fossil_car(car_db):
    conn, _, _ = car_db
    vid = add_vehicle(
        conn,
        description="Hybride non rechargeable",
        fuel_type="hybrid_gasoline",
        co2_gkm=100,
        acquisition_date="2024-03-01",
    )
    hev = get_vehicle(conn, vid)
    # Ordered 2024: in 2025 the formula loses its floor and is capped at 75 %
    # (120 − 0.5 × 0.95 × 100 = 72.5 %) — for fuel and other costs alike.
    assert compute_vehicle_deductibility(hev, 2025) == Decimal("0.72")
    assert compute_vehicle_deductibility(hev, 2025, fuel=True) == Decimal("0.72")


# ---------------------------------------------------------------------------
# The car's own depreciation
# ---------------------------------------------------------------------------


def test_an_unlinked_car_asset_is_deducted_in_full(car_db):
    conn, _, _ = car_db
    rows = [r for r in dna_report(conn, 2025).rows if r.account_code == "6302"]
    assert rows == []


def test_a_linked_car_asset_has_its_depreciation_capped(car_db):
    conn, vid, asset_id = car_db
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    rows = [r for r in dna_report(conn, 2025).rows if r.vehicle_id == vid]
    assert len(rows) == 1
    row = rows[0]
    assert row.account_code == "6302" and row.asset_id == asset_id
    assert row.expense_amount == Decimal("7000.00")
    assert row.income_deductibility_pct == Decimal("0.75")
    assert row.non_deductible_amount == Decimal("1750.00")
    # The per-vehicle page shows it too.
    assert any(r.asset_id == asset_id for r in compute_vehicle_dna(conn, 2025).rows)


def test_the_capped_depreciation_is_declared_on_1205(car_db):
    conn, vid, asset_id = car_db
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    sheet = compute_fill_sheet(conn, 2025)
    # fuel 2000 × 50 % + maintenance 400 × 25 % + depreciation 7000 × 25 %.
    assert sheet.line("1205").amount == Decimal("1000.00") + Decimal("100.00") + Decimal("1750.00")
    assert sheet.line("1240").amount == compute_tax_return(conn, 2025).cadre_iii.total_dna


def test_the_users_benefit_leaves_the_limited_base(car_db):
    """Art. 66 §3 3°: the costs art. 66 limits exclude the benefit in kind taxed
    on the user — split 30 % fuel / 70 % other for a plug-in hybrid (PQ 1869)."""
    conn, vid, asset_id = car_db
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    save_car_benefit(
        conn,
        2025,
        atn_amount="1000",
        employer_pays_fuel=True,
        basis="x",
        username="t",
        vehicle_id=vid,
    )
    conn.commit()
    sheet = compute_fill_sheet(conn, 2025)
    # fuel (2000 − 300) × 50 % + other (400 + 7000 − 700) × 25 %.
    assert sheet.line("1205").amount == Decimal("850.00") + Decimal("1675.00")
    # 1206 is still 40 % of the GROSS benefit.
    assert sheet.line("1206").amount == Decimal("400.00")
    assert sheet.line("1240").amount == compute_tax_return(conn, 2025).cadre_iii.total_dna


def test_a_benefit_naming_an_unknown_car_is_refused(car_db):
    conn, _, _ = car_db
    with pytest.raises(ValueError):
        save_car_benefit(
            conn,
            2025,
            atn_amount="1000",
            employer_pays_fuel=True,
            basis="x",
            username="t",
            vehicle_id="nope",
        )


def test_a_mid_year_window_limits_no_depreciation_its_pnl_does_not_carry(car_db):
    conn, vid, asset_id = car_db
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    rows = dna_report(conn, 2025, to_date="2025-06-30").rows
    assert not any(r.vehicle_id for r in rows)


def test_linking_needs_a_reason_and_a_known_vehicle(car_db):
    conn, vid, asset_id = car_db
    with pytest.raises(ValidationError):
        set_asset_vehicle(conn, asset_id, vid, username="t", reason=" ")
    with pytest.raises(KomptineError):
        set_asset_vehicle(conn, asset_id, "nope", username="t", reason="x")
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="x")
    assert get_asset(conn, asset_id).vehicle_id == vid
    audit = conn.execute(
        "SELECT username, entity_type, entity_id FROM audit_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (audit["username"], audit["entity_type"], audit["entity_id"]) == (
        "t",
        "fixed_asset",
        str(asset_id),
    )


def test_deleting_a_vehicle_unlinks_its_assets(car_db):
    """Through the audited writer: the asset's history says why its cap went."""
    import json

    conn, vid, asset_id = car_db
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="x")
    assert list_vehicle_assets(conn, vid) == [asset_id]
    delete_vehicle(conn, vid, username="tester")
    assert get_asset(conn, asset_id).vehicle_id is None
    last = conn.execute(
        "SELECT username, changes FROM audit_log WHERE entity_type = 'fixed_asset' "
        "AND entity_id = ? ORDER BY id DESC LIMIT 1",
        (str(asset_id),),
    ).fetchone()
    changes = json.loads(last["changes"])
    assert last["username"] == "tester"
    assert changes["vehicle_id"] == {"old": vid, "new": None}
    assert changes["reason"]["new"] == f"vehicle {vid} deleted"


# ---------------------------------------------------------------------------
# 1206 — the car-benefit share, taxed even in a loss year
# ---------------------------------------------------------------------------


def test_the_car_benefit_share_is_taxed_in_a_loss_year(car_db):
    conn, _, _ = car_db
    before = compute_fiscal_tax(conn, 2025)
    save_car_benefit(
        conn,
        2025,
        atn_amount="2650",
        employer_pays_fuel=True,
        basis="pay slips 2025",
        username="t",
    )
    conn.commit()
    fiscal = compute_fiscal_tax(conn, 2025, _cache={})
    assert fiscal.car_benefit_dna == Decimal("1060.00")  # 40 % with the fuel card
    # The whole share is taxed, although the year is a loss …
    assert fiscal.taxable_base == Decimal("1060.00")
    assert fiscal.computed_total > ZERO
    # … and it does not shrink the loss carried forward: it is carved out
    # before the result is formed, not deducted from it.
    assert fiscal.remaining_fiscal_losses == before.remaining_fiscal_losses
    assert fiscal.non_tax_dna == before.non_tax_dna


def test_prior_losses_never_reach_the_car_benefit_share(car_db):
    conn, _, _ = car_db
    _je(conn, "2025-06-01", "VEN", [_line("550", debit="20000"), _line("700", credit="20000")])
    conn.commit()
    save_car_benefit(
        conn, 2025, atn_amount="1000", employer_pays_fuel=False, basis="x", username="t"
    )
    fiscal = compute_fiscal_tax(conn, 2025, _cache={})
    # Profit 20000 − 9400 costs + non-car DNA, entirely absorbed by the 30000
    # opening loss; the 170 (17 %) share stays taxable on its own.
    assert fiscal.losses_consumed > ZERO
    assert fiscal.taxable_base == Decimal("170.00")


def test_the_fill_sheet_carves_1206_out_and_back(car_db):
    conn, _, _ = car_db
    save_car_benefit(
        conn, 2025, atn_amount="2650", employer_pays_fuel=True, basis="x", username="t"
    )
    conn.commit()
    sheet = compute_fill_sheet(conn, 2025)
    assert sheet.line("1206").amount == Decimal("1060.00")
    assert sheet.line("1420").amount == Decimal("1060.00")
    assert sheet.line("1427").amount == sheet.line("1410").amount - Decimal("1060.00")
    assert sheet.line("1431").amount == sheet.line("1427").amount
    # 1722 is the negative part of 1490 — the loss WITHOUT the carved share.
    assert sheet.line("1722").amount == sheet.line("1490").amount
    assert sheet.line("1450").amount == ZERO
    assert sheet.line("1460").amount == sheet.line("1450").amount + sheet.line("1206").amount
    assert sheet.line("1460").amount == Decimal("1060.00")
    assert sheet.line("1410").amount == sheet.line("1080").amount + sheet.line("1240").amount
    # The cadre-derived base carves the share out and back like the engine.
    warnings = compute_tax_return(conn, 2025).warnings
    assert not [w for w in warnings if "base from cadres" in w or "car-benefit" in w]


def test_the_car_benefit_record_has_a_dedicated_writer(car_db):
    conn, _, _ = car_db
    with pytest.raises(KomptineError):
        save_biztax_filing_data(conn, 2025, CAR_BENEFIT_SECTION, {"atn_amount": "1"})
    with pytest.raises(ValueError):
        save_car_benefit(
            conn, 2025, atn_amount="1", employer_pays_fuel=True, basis="", username="t"
        )
    with pytest.raises(ValueError):
        save_car_benefit(
            conn, 2025, atn_amount="0", employer_pays_fuel=True, basis="x", username="t"
        )
    with pytest.raises(ValueError):
        save_car_benefit(
            conn, 2025, atn_amount="1", employer_pays_fuel=True, basis="x", username=""
        )
    save_car_benefit(
        conn, 2025, atn_amount="100", employer_pays_fuel=False, basis="x", username="t"
    )
    rec = load_car_benefit(conn, 2025)
    assert rec.dna_amount == Decimal("17.00") and rec.rate == Decimal("0.17")


# ---------------------------------------------------------------------------
# 1215 — eco-cheques
# ---------------------------------------------------------------------------


def test_eco_cheques_are_a_dna_on_1215(car_db):
    conn, _, _ = car_db
    _je(conn, "2025-06-23", "OD", [_line("6232", debit="250"), _line("550", credit="250")])
    conn.commit()
    row = next(r for r in dna_report(conn, 2025).rows if r.account_code == "6232")
    assert row.non_deductible_amount == Decimal("250.00")
    assert compute_fill_sheet(conn, 2025).line("1215").amount == Decimal("250.00")


# ---------------------------------------------------------------------------
# Disposing of a car — art. 66 §1: the ratio of accepted to booked depreciation
# ---------------------------------------------------------------------------


def _sold_car(conn, vid, *, proceeds=None):
    """A car: 36.000,00 net, bought 2024-04-01, sold 2026-01-01."""
    from komptine.fixed_assets import set_disposal_proceeds, update_asset

    asset_id = add_asset(conn, "Voiture vendue", "241", "6302", "2419", "2024-04-01", "36000", 5)
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    update_asset(conn, asset_id, disposal_date="2026-01-01")
    _je(conn, "2026-03-01", "VEN", [_line("550", debit="1000"), _line("700", credit="1000")])
    conn.commit()
    if proceeds is not None:
        set_disposal_proceeds(
            conn, asset_id, proceeds, basis="prix fixé dans la convention", username="t"
        )
    return asset_id


def test_a_car_loss_is_limited_by_the_depreciation_ratio_not_the_rate(car_db):
    """Booked 5.409,84 (2024, 275 days of 366, at 100 %) + 7.200,00 (2025, at 75 %).

    Accepted 10.809,84 of 12.609,84: the 3.390,16 loss is deductible at that
    ratio — 483,93 added back — not at the 50 % the car carries in 2026
    (which would add back 1.695,08).
    """
    from komptine.vehicles import vehicle_disposals

    conn, vid, _ = car_db
    asset_id = _sold_car(conn, vid, proceeds="20000")

    (sale,) = vehicle_disposals(conn, 2026).computed
    assert sale.booked_depreciation == Decimal("12609.84")
    assert sale.accepted_depreciation == Decimal("10809.84")
    assert sale.net_book_value == Decimal("23390.16")
    assert sale.result == Decimal("-3390.16")
    assert sale.non_deductible_loss == Decimal("483.93")

    (row,) = [r for r in dna_report(conn, 2026).rows if r.asset_id == asset_id]
    assert row.vehicle_id == vid and row.account_code == ""
    assert row.expense_amount == Decimal("3390.16")
    assert row.non_deductible_amount == Decimal("483.93")
    # On 1205 with the car's other costs, and no blocker is left.
    sheet = compute_fill_sheet(conn, 2026)
    assert sheet.line("1205").amount == Decimal("483.93")
    assert not [b for b in sheet.blockers if "Véhicule cédé" in b or "Plus-value" in b]


def test_a_car_sold_without_its_price_is_a_blocker_not_a_guess(car_db):
    conn, vid, _ = car_db
    asset_id = _sold_car(conn, vid)
    assert not [r for r in dna_report(conn, 2026).rows if r.asset_id == asset_id]
    sheet = compute_fill_sheet(conn, 2026)
    assert any("prix de cession non enregistré" in b for b in sheet.blockers)


def test_a_car_gain_is_stated_as_a_blocker(car_db):
    conn, vid, _ = car_db
    asset_id = _sold_car(conn, vid, proceeds="30000")
    assert not [r for r in dna_report(conn, 2026).rows if r.asset_id == asset_id]
    (blocker,) = [b for b in compute_fill_sheet(conn, 2026).blockers if "Plus-value" in b]
    # 6.609,84 gain, 1.800,00 / 12.609,84 of it untaxed.
    assert "6609,84" in blocker and "943,53" in blocker


def test_the_disposal_price_has_an_audited_writer(car_db):
    import json

    from komptine.fixed_assets import load_disposal_proceeds, set_disposal_proceeds

    conn, vid, _ = car_db
    kept = add_asset(conn, "Voiture gardée", "241", "6302", "2419", "2024-04-01", "36000", 5)
    with pytest.raises(ValidationError, match="disposal date"):
        set_disposal_proceeds(conn, kept, "100", basis="b", username="t")
    sold = _sold_car(conn, vid)
    with pytest.raises(ValidationError, match="basis"):
        set_disposal_proceeds(conn, sold, "100", basis=" ", username="t")
    with pytest.raises(ValidationError, match="negative"):
        set_disposal_proceeds(conn, sold, "-1", basis="b", username="t")
    set_disposal_proceeds(conn, sold, "20000", basis="convention de cession", username="t")
    assert load_disposal_proceeds(conn)[sold].proceeds == Decimal("20000.00")
    changes = json.loads(
        conn.execute(
            "SELECT changes FROM audit_log WHERE entity_type = 'fixed_asset_disposal_proceeds'"
        ).fetchone()["changes"]
    )
    assert changes["proceeds"] == {"old": None, "new": "20000.00"}


def _benefit_with_a_later_car_on_the_fuel(conn, vid, asset_id):
    """A 10.000 benefit on the car, then a car bought in 2026 mapped to its fuel account."""
    set_asset_vehicle(conn, asset_id, vid, username="t", reason="the car itself")
    save_car_benefit(
        conn,
        2025,
        atn_amount="10000",
        employer_pays_fuel=True,
        basis="x",
        username="t",
        vehicle_id=vid,
    )
    later = add_vehicle(
        conn,
        description="Bought in 2026",
        fuel_type="diesel",
        co2_gkm=120,
        acquisition_date="2026-02-01",
    )
    add_expense_account(conn, later, "6140")
    conn.commit()


def _benefit_reduction(conn, year):
    from komptine.vehicles import BENEFIT_REDUCTION_LABEL

    (row,) = [r for r in dna_report(conn, year).rows if r.account_label == BENEFIT_REDUCTION_LABEL]
    return -row.expense_amount


def test_the_benefit_splits_a_shared_account_among_the_cars_held(car_db):
    """Art. 66 §3 3°: the car's part of the 6140 fuel is all of 2025's 2.000, since the
    other car mapped to 6140 was bought in 2026: fuel min(3.000, 2.000) plus
    other min(7.000, 7.000 + 400)."""
    conn, vid, asset_id = car_db
    _benefit_with_a_later_car_on_the_fuel(conn, vid, asset_id)

    assert _benefit_reduction(conn, 2025) == Decimal("9000.00")


def test_a_return_filed_before_the_rule_keeps_its_benefit_split(car_db):
    """A return filed before the rule keeps its split: every active car mapped to
    6140 is in the divisor."""
    conn, vid, asset_id = car_db
    _benefit_with_a_later_car_on_the_fuel(conn, vid, asset_id)
    conn.execute("INSERT INTO annual_filings (year, biztax_filed_at) VALUES (2025, '2026-06-30')")
    conn.commit()

    assert _benefit_reduction(conn, 2025) == Decimal("8000.00")
