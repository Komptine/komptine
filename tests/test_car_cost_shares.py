"""A vehicle-mapped account shared by several cars: one allocation for every figure.

Each car takes an equal share of the account's cost, to the cent, at its own art. 66 rate,
and the add-back is the sum of what each share adds back. The corporate-tax return (Cadre
III, code 1205), the user's benefit in kind and the vehicle detail all read that one
allocation, so they cannot disagree: no rate is rounded before an amount is (review of #107).
A return filed without the rule keeps the rounded average it was filed with.
"""

from __future__ import annotations

import json
from decimal import Decimal

from komptine.accounts import add_account
from komptine.biztax import compute_cadre_iii, save_car_benefit
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.reports import dna_report
from komptine.vehicles import add_expense_account, add_vehicle, compute_vehicle_dna, split_equally
from komptine.year_close import mark_biztax_filed
from tests.test_exercise import _book


def _two_cars(conn, cost: str = "4000") -> tuple[str, str]:
    """A diesel ordered in 2024 (60 g/km: 75 % in 2025) and an electric car (100 %) on one
    maintenance account, with ``cost`` on it in 2025 and 20,000 of sales."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("6141", "Entretien voitures", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)
    diesel = add_vehicle(
        conn, description="Diesel", fuel_type="diesel", co2_gkm=60, acquisition_date="2024-03-01"
    )
    electric = add_vehicle(
        conn, description="Électrique", fuel_type="electric", acquisition_date="2024-03-01"
    )
    add_expense_account(conn, diesel, "6141")
    add_expense_account(conn, electric, "6141")
    _book(conn, "2025-01-01", "550", "100", "50000", journal="OUV")
    _book(conn, "2025-05-01", "6141", "550", cost)
    _book(conn, "2025-06-01", "550", "700", "20000")
    conn.commit()
    return diesel, electric


def _added_back(conn, year: int = 2025) -> Decimal:
    (row,) = [r for r in compute_cadre_iii(conn, year).rows if r.account_code == "6141"]
    return row.non_deductible_amount


def test_a_shared_account_adds_back_what_its_cars_add_back(db_conn):
    """2,000 at 75 % and 2,000 at 100 %: 500, not 4,000 at an average rounded to 88 %."""
    _two_cars(db_conn)

    assert _added_back(db_conn) == Decimal("500.00")
    assert compute_vehicle_dna(db_conn, 2025).total_non_deductible == Decimal("500.00")
    assert compute_fill_sheet(db_conn, 2025).line("1205").amount == Decimal("500.00")
    (row,) = [r for r in dna_report(db_conn, 2025).rows if r.account_code == "6141"]
    assert row.income_deductibility_pct == Decimal("0.875")


def test_the_users_benefit_comes_off_the_same_share(db_conn):
    """A 2,000 benefit on the diesel takes its whole 2,000 share out of the base: 1205 and
    the vehicle detail both reach zero, never a negative add-back."""
    diesel, _ = _two_cars(db_conn)
    save_car_benefit(
        db_conn,
        2025,
        atn_amount="2000",
        employer_pays_fuel=False,
        basis="les fiches de paie",
        username="t",
        vehicle_id=diesel,
    )
    db_conn.commit()

    sheet = compute_fill_sheet(db_conn, 2025)
    # Nothing left to add back: the sheet prints no 1205 line, and never a negative one.
    assert [line for s in sheet.sections for line in s.lines if line.code == "1205"] == []
    assert _added_back(db_conn) == Decimal("500.00")  # the account itself, before the benefit
    (benefit,) = [r for r in compute_cadre_iii(db_conn, 2025).rows if r.vehicle_id == diesel]
    assert benefit.non_deductible_amount == Decimal("-500.00")
    assert compute_vehicle_dna(db_conn, 2025).total_non_deductible == Decimal("0.00")


def test_the_shares_add_up_to_the_cost_to_the_cent(db_conn):
    diesel, electric = _two_cars(db_conn, cost="100.01")

    assert split_equally(Decimal("100.01"), 2) == [Decimal("50.01"), Decimal("50.00")]
    assert split_equally(Decimal("-100.00"), 3) == [
        Decimal("-33.34"),
        Decimal("-33.33"),
        Decimal("-33.33"),
    ]
    rows = compute_vehicle_dna(db_conn, 2025).rows
    assert sum(r.expense_amount for r in rows) == Decimal("100.01")
    assert _added_back(db_conn) == sum(r.non_deductible_amount for r in rows)


def test_a_return_filed_without_the_rule_keeps_the_rounded_average(db_conn):
    _two_cars(db_conn)
    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, biztax_filed_at) VALUES"
        " (2025, '2026-06-30', '2026-09-30T09:00:00+00:00')"
    )
    db_conn.commit()

    assert _added_back(db_conn) == Decimal("480.00")


def test_a_return_filed_with_the_rule_keeps_it(db_conn):
    _two_cars(db_conn)
    db_conn.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2025, '2026-06-30')")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX")
    row = db_conn.execute("SELECT biztax_rules FROM annual_filings WHERE year = 2025").fetchone()

    assert "car_costs_shared_by_car" in json.loads(row["biztax_rules"])
    assert _added_back(db_conn) == Decimal("500.00")


def test_a_benefit_over_the_whole_share_cancels_its_rounded_add_back(db_conn):
    """In 2024 the diesel is at 90 %: 2,000.15 adds back 200.01 once rounded, where 10 % of
    the benefit is 200.02. A benefit over the car's whole share cancels the 200.01, not
    more: no −0.01 on 1205 (review of #107)."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("6141", "Entretien voitures", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    diesel = add_vehicle(
        db_conn, description="Diesel", fuel_type="diesel", co2_gkm=60, acquisition_date="2024-03-01"
    )
    electric = add_vehicle(
        db_conn, description="Électrique", fuel_type="electric", acquisition_date="2024-03-01"
    )
    add_expense_account(db_conn, diesel, "6141")
    add_expense_account(db_conn, electric, "6141")
    _book(db_conn, "2024-01-01", "550", "100", "50000", journal="OUV")
    _book(db_conn, "2024-05-01", "6141", "550", "4000.30")
    _book(db_conn, "2024-06-01", "550", "700", "20000")
    save_car_benefit(
        db_conn,
        2024,
        atn_amount="2000.15",
        employer_pays_fuel=False,
        basis="les fiches de paie",
        username="t",
        vehicle_id=diesel,
    )
    db_conn.commit()

    assert _added_back(db_conn, 2024) == Decimal("200.01")
    (benefit,) = [r for r in compute_cadre_iii(db_conn, 2024).rows if r.vehicle_id == diesel]
    assert benefit.non_deductible_amount == Decimal("-200.01")
    sheet = compute_fill_sheet(db_conn, 2024)
    assert [line for s in sheet.sections for line in s.lines if line.code == "1205"] == []
    assert compute_vehicle_dna(db_conn, 2024).total_non_deductible == Decimal("0.00")


def _plugin_hybrid(conn) -> str:
    """A plug-in hybrid bought in April 2024: in 2025 its fuel (6140) at 50 %, its other
    costs (6141) at 75 %."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("6140", "Carburant", "expense"),
        ("6141", "Entretien voitures", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)
    car = add_vehicle(
        conn,
        description="Hybride rechargeable",
        fuel_type="plugin_hybrid_gasoline",
        co2_gkm=32,
        acquisition_date="2024-04-01",
    )
    add_expense_account(conn, car, "6140")
    add_expense_account(conn, car, "6141")
    _book(conn, "2025-01-01", "550", "100", "50000", journal="OUV")
    _book(conn, "2025-06-01", "550", "700", "20000")
    return car


def test_a_fuel_refund_leaves_the_benefit_on_the_other_costs(db_conn):
    """A fuel refund of 500 (fuel adds back −250) and 400 of maintenance (100 added back):
    a 1,000 benefit comes off the maintenance in full, its 100 with it. Each category is
    capped by its own add-back, and the refund stays (review of #107)."""
    car = _plugin_hybrid(db_conn)
    _book(db_conn, "2025-03-01", "550", "6140", "500")  # the refund
    _book(db_conn, "2025-04-01", "6141", "550", "400")
    save_car_benefit(
        db_conn,
        2025,
        atn_amount="1000",
        employer_pays_fuel=False,
        basis="les fiches de paie",
        username="t",
        vehicle_id=car,
    )
    db_conn.commit()

    (benefit,) = [r for r in dna_report(db_conn, 2025).rows if r.vehicle_id == car]
    assert benefit.non_deductible_amount == Decimal("-100.00")
    assert compute_vehicle_dna(db_conn, 2025).total_non_deductible == Decimal("-250.00")


def test_a_car_with_depreciation_alone_cancels_its_rounded_add_back(db_conn):
    """No expense account mapped: the car's own depreciation, 2,000.15 at 90 % in 2024,
    adds back 200.01; a benefit over it cancels 200.01, not 200.02 (review of #107)."""
    from komptine.fixed_assets import add_asset
    from komptine.vehicles import set_asset_vehicle

    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("241", "Matériel roulant", "asset"),
        ("2419", "Amortissements matériel roulant", "asset"),
        ("550", "Banque", "asset"),
        ("6302", "Dotations aux amortissements", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    diesel = add_vehicle(
        db_conn, description="Diesel", fuel_type="diesel", co2_gkm=60, acquisition_date="2024-01-01"
    )
    asset_id = add_asset(db_conn, "Diesel", "241", "6302", "2419", "2024-01-01", "10000.75", 5)
    set_asset_vehicle(db_conn, asset_id, diesel, username="t", reason="the car itself")
    _book(db_conn, "2024-01-01", "550", "100", "50000", journal="OUV")
    _book(db_conn, "2024-06-01", "550", "700", "20000")
    save_car_benefit(
        db_conn,
        2024,
        atn_amount="2000.15",
        employer_pays_fuel=False,
        basis="les fiches de paie",
        username="t",
        vehicle_id=diesel,
    )
    db_conn.commit()

    rows = [r for r in dna_report(db_conn, 2024).rows if r.vehicle_id == diesel]
    assert sorted(r.non_deductible_amount for r in rows) == [Decimal("-200.01"), Decimal("200.01")]
