"""One art. 66 rate for a whole taxable period, a long first exercise's included (#60).

Each cap of the phase-out applies to the taxable periods that BEGIN on or after 1 January
of its year: 75 % from 2025 (loi du 25.11.2021, art. 3, 3° and art. 12), 50 % from 2026
(art. 550 al. 4 CIR92, loi du 10.02.2026, art. 58 and 59), 25 % from 2027 (loi du
25.11.2021, art. 11, 4° and art. 12). So the day the period begins decides the rate of all
its costs, in every figure komptine derives from it: the corporate-tax return and its fill
sheet, the car's own depreciation and its disposal, the user's benefit, the vehicle pages
and API, the tax facts. A return filed before the rule keeps the form it was filed with,
and a deposited provision stays as deposited. A car ordered from 1 January 2026 in a period
begun before keeps the cautious 0 %, flagged for a human to decide before filing.
"""

from __future__ import annotations

import datetime
import json
import sqlite3
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import add_account
from komptine.biztax import (
    compute_cadre_iii,
    compute_fiscal_tax,
    save_car_benefit,
    save_filed_provision,
)
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.doctor import diagnose
from komptine.fixed_assets import add_asset, set_disposal_proceeds, update_asset
from komptine.reports import dna_report, profit_and_loss
from komptine.tax_advice import tax_facts
from komptine.vehicles import (
    add_expense_account,
    add_vehicle,
    car_rate_year,
    compute_vehicle_dna,
    period_start_year,
    set_asset_vehicle,
    update_vehicle,
    vehicle_depreciation_charges,
    vehicle_disposals,
    vehicle_income_deductibility_overrides,
    zero_rate_to_review,
)
from komptine.year_close import (
    BIZTAX_RULES,
    close_year,
    integrity_check,
    mark_biztax_filed,
    withdraw_biztax_filing,
)
from tests.dbtemplate import apply_schema
from tests.test_exercise import _book


@pytest.mark.parametrize("first, last, added_back", [(2024, 2025, "500"), (2025, 2026, "1250")])
def test_one_car_rate_in_a_long_first_year(db_conn, first, last, added_back):
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6141", "Entretien voiture", "expense")
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', ?)",
        (json.dumps([[first, last]]),),
    )
    ordered = f"{first}-10-15"
    car = add_vehicle(
        db_conn, description="Car", fuel_type="diesel", co2_gkm=60, acquisition_date=ordered
    )
    add_expense_account(db_conn, car, "6141")
    _book(db_conn, f"{first}-11-01", "6141", "550", "1000")
    _book(db_conn, f"{last}-06-01", "6141", "550", "4000")

    (row,) = [r for r in compute_cadre_iii(db_conn, last).rows if r.account_code == "6141"]
    assert row.non_deductible_amount == Decimal(added_back)


# ---------------------------------------------------------------------------
# The books: a first exercise from October of one year to 31 December of the next
# ---------------------------------------------------------------------------

#: A diesel of 60 g/km: the formula gives 90 %; the caps are 75 % (2025) and 50 % (2026).
FORMULA = Decimal("0.90")
CAP_2025 = Decimal("0.75")


def _accounts(conn) -> None:
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("241", "Matériel roulant", "asset"),
        ("2419", "Amortissements matériel roulant", "asset"),
        ("550", "Banque", "asset"),
        ("6141", "Entretien voiture", "expense"),
        ("6142", "Entretien autre voiture", "expense"),
        ("6302", "Dotations aux amortissements", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)


def _long_first_year(conn, first: int, last: int, *, groups: bool = True) -> str:
    """A first exercise ``first``–``last`` (October to December), a diesel ordered in it
    and mapped to 6141: 1,000 of costs in ``first``, 4,000 in ``last``; 20,000 of sales."""
    _accounts(conn)
    if groups:
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', ?)",
            (json.dumps([[first, last]]),),
        )
    _book(conn, f"{first}-10-01", "550", "100", "50000", journal="OUV")
    car = add_vehicle(
        conn,
        description="Voiture Exemple",
        fuel_type="diesel",
        co2_gkm=60,
        acquisition_date=f"{first}-10-15",
    )
    add_expense_account(conn, car, "6141")
    _book(conn, f"{first}-11-01", "6141", "550", "1000")
    _book(conn, f"{last}-06-01", "6141", "550", "4000")
    _book(conn, f"{last}-06-15", "550", "700", "20000")
    conn.commit()
    return car


def _file(conn, year: int, *, bnb: str | None = None, biztax: str | None = None) -> None:
    """Record the filing of the exercise ending in ``year`` as annual_filings holds it."""
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, biztax_filed_at) VALUES (?, ?, ?)",
        (year, bnb, biztax),
    )
    conn.commit()


def _car_asset(conn, car: str, acquired: str) -> int:
    asset_id = add_asset(conn, "Voiture Exemple", "241", "6302", "2419", acquired, "20000", 5)
    set_asset_vehicle(conn, asset_id, car, username="t", reason="the car itself")
    return asset_id


# ---------------------------------------------------------------------------
# One helper picks the year
# ---------------------------------------------------------------------------


def test_every_year_of_the_exercise_reads_the_year_it_begins_in(db_conn):
    _long_first_year(db_conn, 2024, 2025)

    assert [period_start_year(db_conn, y) for y in (2024, 2025, 2026)] == [2024, 2024, 2026]


def test_a_year_of_its_own_reads_itself(db_conn):
    _long_first_year(db_conn, 2024, 2025, groups=False)

    assert [period_start_year(db_conn, y) for y in (2024, 2025)] == [2024, 2025]
    # Without a long first exercise, nothing moves: 2025 is at the 75 % cap.
    assert vehicle_income_deductibility_overrides(db_conn, 2025) == {"6141": CAP_2025}


# ---------------------------------------------------------------------------
# Every consumer reads it
# ---------------------------------------------------------------------------


def test_the_mapped_costs_take_the_rate_of_the_period_start(db_conn):
    _long_first_year(db_conn, 2024, 2025)

    assert vehicle_income_deductibility_overrides(db_conn, 2025) == {"6141": FORMULA}
    (row,) = compute_vehicle_dna(db_conn, 2025).rows
    assert (row.deductibility_pct, row.non_deductible_amount) == (FORMULA, Decimal("400.00"))
    (row,) = [r for r in dna_report(db_conn, 2025).rows if r.account_code == "6141"]
    assert row.income_deductibility_pct == FORMULA


def test_the_fill_sheet_declares_one_rate_on_1205(db_conn):
    _long_first_year(db_conn, 2024, 2025)

    sheet = compute_fill_sheet(db_conn, 2025)

    assert sheet.line("1205").amount == Decimal("500.00")
    assert sheet.blockers == ()


def test_the_cars_depreciation_takes_the_rate_of_the_period_start(db_conn):
    car = _long_first_year(db_conn, 2024, 2025)
    asset_id = _car_asset(db_conn, car, "2024-10-15")

    (charge,) = vehicle_depreciation_charges(db_conn, 2025)
    assert charge.deductibility_pct == FORMULA
    (row,) = [r for r in dna_report(db_conn, 2025).rows if r.asset_id == asset_id]
    assert row.non_deductible_amount == (row.expense_amount * (1 - FORMULA)).quantize(
        Decimal("0.01")
    )


def test_a_car_sold_in_the_exercise_accepts_its_depreciation_at_one_rate(db_conn):
    """Bought in October 2025, sold in July 2026, in one exercise begun in 2025: every year
    of its depreciation was accepted at 75 %, not 75 % then 50 %."""
    car = _long_first_year(db_conn, 2025, 2026)
    asset_id = _car_asset(db_conn, car, "2025-10-15")
    update_asset(db_conn, asset_id, disposal_date="2026-07-01")
    set_disposal_proceeds(db_conn, asset_id, "10000", basis="la convention de vente", username="t")

    (sale,) = vehicle_disposals(db_conn, 2026).computed

    assert sale.accepted_pct == CAP_2025
    assert sale.accepted_depreciation == (sale.booked_depreciation * CAP_2025).quantize(
        Decimal("0.01")
    )


def test_the_users_benefit_leaves_the_base_at_the_rate_of_the_period_start(db_conn):
    car = _long_first_year(db_conn, 2024, 2025)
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

    (row,) = [r for r in dna_report(db_conn, 2025).rows if r.vehicle_id == car]
    # 1,000 of the 4,000 leave the base, whose 10 % was added back.
    assert (row.expense_amount, row.non_deductible_amount) == (
        Decimal("-1000.00"),
        Decimal("-100.00"),
    )


def test_the_tax_facts_give_each_year_the_rate_of_the_period_start(db_conn):
    _long_first_year(db_conn, 2024, 2025)

    costs = tax_facts(db_conn, 2025, linked_conn=None)["vehicles"]["costs"]

    assert [(c["year"], c["deductible_pct"]) for c in costs] == [(2024, "90.00"), (2025, "90.00")]


@pytest.fixture
def web(tmp_path, monkeypatch):
    """The API and the dashboard over a file database holding the 2024–2025 books."""
    db_file = tmp_path / "cars.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    car = _long_first_year(seed, 2024, 2025)
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for where in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{where}.get_connection", _connect)
    from komptine.api import create_app

    with TestClient(create_app()) as client:
        yield client, car


def test_the_vehicle_api_gives_the_rate_of_the_period_start(web):
    client, car = web

    (listed,) = client.get("/vehicles?year=2025").json()
    assert listed["deductibility_pct"] == "0.90"
    assert client.get(f"/vehicles/{car}?year=2025").json()["deductibility_pct"] == "0.90"
    (row,) = client.get("/vehicles/dna?year=2025").json()["rows"]
    assert Decimal(row["deductibility_pct"]) == FORMULA


def test_the_vehicle_page_gives_the_rate_of_the_period_start(web):
    client, _ = web

    page = client.get("/dashboard/vehicles?year=2025")

    assert page.status_code == 200
    assert "90.0% deductible" in page.text
    assert "75.0%" not in page.text


# ---------------------------------------------------------------------------
# History: a filed return keeps its form, a deposited provision stays as deposited
# ---------------------------------------------------------------------------


def _added_back(conn, year: int) -> Decimal:
    (row,) = [r for r in compute_cadre_iii(conn, year).rows if r.account_code == "6141"]
    return row.non_deductible_amount


def _recorded_rules(conn, year: int):
    row = conn.execute("SELECT biztax_rules FROM annual_filings WHERE year = ?", (year,)).fetchone()
    return None if row["biztax_rules"] is None else json.loads(row["biztax_rules"])


def test_a_return_filed_before_the_rule_keeps_a_rate_per_calendar_year(db_conn):
    _long_first_year(db_conn, 2024, 2025)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30")

    assert car_rate_year(db_conn, 2025, read_by=2025) == 2025
    assert period_start_year(db_conn, 2025) == 2024  # the calendar's fact stays
    # 1,000 at 90 % and 4,000 at 75 %, as it was filed.
    assert _added_back(db_conn, 2025) == Decimal("1100.00")


def test_a_return_recorded_without_its_rules_keeps_its_form_whatever_its_date(db_conn):
    """Marked filed by a version that recorded no rules, even after this one was written:
    its date says nothing of the computation it was filed with (review of #107)."""
    _long_first_year(db_conn, 2024, 2025)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2027-01-05T09:00:00+00:00")

    assert _added_back(db_conn, 2025) == Decimal("1100.00")


def test_a_return_marked_filed_records_the_rules_it_was_computed_with(db_conn):
    _long_first_year(db_conn, 2024, 2025)
    _file(db_conn, 2025, bnb="2026-06-30")

    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX")

    assert _recorded_rules(db_conn, 2025) == sorted(BIZTAX_RULES)
    assert "car_rate_by_period" in BIZTAX_RULES
    assert _added_back(db_conn, 2025) == Decimal("500.00")


def test_withdrawn_and_filed_again_a_return_takes_the_rules_in_force(db_conn):
    _long_first_year(db_conn, 2024, 2025)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    assert _added_back(db_conn, 2025) == Decimal("1100.00")

    withdraw_biztax_filing(db_conn, 2025, "t")
    assert _recorded_rules(db_conn, 2025) is None
    assert _added_back(db_conn, 2025) == Decimal("500.00")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX bis")

    assert _added_back(db_conn, 2025) == Decimal("500.00")


def test_a_return_filed_without_the_rule_keeps_its_snapshot_clean(db_conn):
    """Closed, deposited and filed by a version without the rule (frozen here in the old
    form), its return marked filed on 5 January 2027: read again, nothing moves."""
    _long_first_year(db_conn, 2024, 2025)
    _file(db_conn, 2025, biztax="2026-09-30T09:00:00+00:00")  # freezes the old form
    close_year(db_conn, 2024, force_warnings=True)
    close_year(db_conn, 2025, force_warnings=True)
    db_conn.execute(
        "UPDATE annual_filings SET bnb_filed_at = '2027-01-04T09:00:00+00:00',"
        " biztax_filed_at = '2027-01-05T09:00:00+00:00' WHERE year = 2025"
    )
    db_conn.commit()

    assert integrity_check(db_conn, 2025)["is_clean"]


def test_a_deposited_provision_stays_and_the_difference_goes_to_the_next_exercise(db_conn):
    """The accounts of 2024–2025 were deposited with the provision of a rate per calendar
    year; the return is still to be filed. The return applies the law, the deposit keeps
    its provision (``filed_provision``), and the next exercise takes the difference."""
    _long_first_year(db_conn, 2024, 2025)
    _book(db_conn, "2026-03-01", "550", "700", "1000")
    _file(db_conn, 2025, biztax="2026-09-30")
    deposited = compute_fiscal_tax(db_conn, 2025).total_with_majoration  # per calendar year
    db_conn.execute(
        "UPDATE annual_filings SET bnb_filed_at = '2026-06-30', biztax_filed_at = NULL"
        " WHERE year = 2025"
    )
    db_conn.commit()
    save_filed_provision(db_conn, 2025, amount=deposited, basis="dépôt BNB de l'exercice 2025")
    db_conn.commit()

    assert _added_back(db_conn, 2025) == Decimal("500.00")
    computed = compute_fiscal_tax(db_conn, 2025).total_with_majoration
    assert computed < deposited
    assert profit_and_loss(db_conn, "2024-01-01", "2025-12-31").tax_provision == deposited
    later = profit_and_loss(db_conn, "2026-01-01", "2026-12-31")
    assert later.tax_catchup == computed - deposited


# ---------------------------------------------------------------------------
# A car ordered from 2026 in a period begun before: 0 %, for a human to decide
# ---------------------------------------------------------------------------


def _ordered_in_2026(conn, *, fuel_type: str = "diesel", cost: str | None = "2000") -> str:
    """A second car, ordered on 10 March 2026, on 6142."""
    car = add_vehicle(
        conn,
        description="Voiture commandée en 2026",
        fuel_type=fuel_type,
        co2_gkm=None if fuel_type == "electric" else 60,
        acquisition_date="2026-04-01",
        order_date="2026-03-10",
    )
    add_expense_account(conn, car, "6142")
    if cost is not None:
        _book(conn, "2026-05-01", "6142", "550", cost)
    conn.commit()
    return car


def _rate_blockers(conn, year: int) -> list[str]:
    return [b for b in compute_fill_sheet(conn, year).blockers if "art. 3, 5°" in b]


def test_a_car_ordered_in_2026_in_a_period_begun_in_2025_is_flagged(db_conn):
    _long_first_year(db_conn, 2025, 2026)
    car = _ordered_in_2026(db_conn)

    # The cautious 0 % stays the computed amount.
    (row,) = [r for r in compute_cadre_iii(db_conn, 2026).rows if r.account_code == "6142"]
    assert row.non_deductible_amount == Decimal("2000.00")
    assert [v.id for v in zero_rate_to_review(db_conn, 2026)] == [car]
    # Never silently: the fill sheet lists it among what to resolve before filing.
    (blocker,) = _rate_blockers(db_conn, 2026)
    assert "Voiture commandée en 2026" in blocker
    assert "2026-03-10" in blocker and "2025" in blocker
    assert "art. 12" in blocker


def test_the_flag_reaches_the_doctor_and_the_tax_facts(db_conn):
    _long_first_year(db_conn, 2025, 2026)
    _ordered_in_2026(db_conn)
    (blocker,) = _rate_blockers(db_conn, 2026)

    facts = tax_facts(db_conn, 2026, linked_conn=None)
    assert facts["final"] is False
    assert blocker in facts["blockers"]

    diagnosis = diagnose(db_conn, 2026, today=datetime.date(2027, 3, 1), linked_conn=None)
    (year_end,) = [s for s in diagnosis.steps if s.step == "07"]
    assert any(
        f.level == "todo" and f.message == f"BizTax fill sheet: {blocker}"
        for f in year_end.findings
    )


def test_a_car_ordered_in_a_period_begun_in_2026_is_not_flagged(db_conn):
    """Art. 3, 5° is in force for the periods that begin from 1 January 2026: no question."""
    _long_first_year(db_conn, 2025, 2026, groups=False)
    _ordered_in_2026(db_conn)

    assert zero_rate_to_review(db_conn, 2026) == ()
    assert _rate_blockers(db_conn, 2026) == []


@pytest.mark.parametrize(
    "fuel_type, cost", [("electric", "2000"), ("diesel", None)], ids=["electric", "no-cost"]
)
def test_an_electric_car_or_one_without_costs_is_not_flagged(db_conn, fuel_type, cost):
    _long_first_year(db_conn, 2025, 2026)
    _ordered_in_2026(db_conn, fuel_type=fuel_type, cost=cost)

    assert zero_rate_to_review(db_conn, 2026) == ()
    assert _rate_blockers(db_conn, 2026) == []


def test_a_foreign_currency_refund_does_not_hide_the_question(db_conn):
    """1,000 of costs in euros and a refund of USD 1,000 worth 920: 80 is added back, so the
    car is still flagged, and its vehicle detail reads the same 80 (review of #107)."""
    from komptine.fx import set_rate
    from komptine.journal import JournalEntryLine, create_journal_entry
    from komptine.positions import create_position

    _long_first_year(db_conn, 2025, 2026)
    add_account(db_conn, "5502", "Banque USD", "asset")
    car = _ordered_in_2026(db_conn, cost="1000")
    set_rate(db_conn, "USD", "EUR", "2025-12-31", Decimal("0.90"), "test")
    set_rate(db_conn, "USD", "EUR", "2026-12-31", Decimal("0.92"), "test")
    usd = Decimal("1000")
    refund = create_journal_entry(
        db_conn,
        "2026-06-01",
        "FIN",
        "refund",
        [
            JournalEntryLine(
                "5502", usd, Decimal("0"), original_currency="USD", original_amount=usd
            ),
            JournalEntryLine(
                "6142", Decimal("0"), usd, original_currency="USD", original_amount=usd
            ),
        ],
    )
    create_position(
        db_conn,
        "5502",
        "USD",
        "2026-06-01",
        usd,
        Decimal("0.92"),
        "mark_to_market",
        journal_entry_id=refund,
    )
    db_conn.commit()

    (row,) = [r for r in compute_cadre_iii(db_conn, 2026).rows if r.account_code == "6142"]
    assert row.non_deductible_amount == Decimal("80.00")
    (detail,) = [r for r in compute_vehicle_dna(db_conn, 2026).rows if r.vehicle_id == car]
    assert detail.expense_amount == Decimal("80.00")
    assert [v.id for v in zero_rate_to_review(db_conn, 2026)] == [car]
    assert len(_rate_blockers(db_conn, 2026)) == 1


def _sold_in_2027(conn) -> tuple[str, int]:
    """The car ordered in 2026, the company's own asset: bought 1 April 2026 for 30,000
    over five years, sold on 30 June 2027 for 20,000."""
    car = add_vehicle(
        conn,
        description="Voiture commandée en 2026",
        fuel_type="diesel",
        co2_gkm=60,
        acquisition_date="2026-04-01",
        order_date="2026-03-10",
    )
    asset_id = add_asset(
        conn, "Voiture commandée en 2026", "241", "6302", "2419", "2026-04-01", "30000", 5
    )
    set_asset_vehicle(conn, asset_id, car, username="t", reason="the car itself")
    update_asset(conn, asset_id, disposal_date="2027-06-30")
    set_disposal_proceeds(conn, asset_id, "20000", basis="la convention de vente", username="t")
    _book(conn, "2027-07-01", "550", "700", "1000")
    conn.commit()
    return car, asset_id


def test_a_later_disposal_carries_the_question_into_its_exercise(db_conn):
    """The 2026 depreciation was accepted at the 0 % still to be decided: the 2027 disposal
    limits its loss by that ratio, so its exercise is flagged too (review of #107)."""
    _long_first_year(db_conn, 2025, 2026)
    _sold_in_2027(db_conn)

    (sale,) = vehicle_disposals(db_conn, 2027).computed
    assert sale.open_rate_years == (2026,)
    assert sale.non_deductible_loss == -sale.result  # the 0 %, still computed
    (blocker,) = _rate_blockers(db_conn, 2027)
    assert "Voiture commandée en 2026" in blocker and "2025" in blocker
    assert "2027-06-30" in blocker
    diagnosis = diagnose(db_conn, 2027, today=datetime.date(2028, 3, 1), linked_conn=None)
    (year_end,) = [s for s in diagnosis.steps if s.step == "07"]
    assert any(f.message == f"BizTax fill sheet: {blocker}" for f in year_end.findings)


def test_a_disposal_in_the_exercise_of_the_question_is_flagged_once(db_conn):
    _long_first_year(db_conn, 2025, 2026)
    car, asset_id = _sold_in_2027(db_conn)
    update_asset(db_conn, asset_id, disposal_date="2026-11-30")

    (sale,) = vehicle_disposals(db_conn, 2026).computed
    assert sale.open_rate_years == (2026,)
    assert len(_rate_blockers(db_conn, 2026)) == 1
    assert [v.id for v in zero_rate_to_review(db_conn, 2026)] == [car]


def test_a_deposited_provision_is_named_until_it_is_recorded(db_conn):
    """Deposited with the provision of a rate per calendar year, its return still open: the
    fill sheet names the provision the snapshot holds until it is recorded (review of #107)."""
    _long_first_year(db_conn, 2024, 2025)
    _book(db_conn, "2026-03-01", "550", "700", "1000")
    _file(db_conn, 2025, biztax="2026-09-30T09:00:00+00:00")  # freezes the old form
    close_year(db_conn, 2024, force_warnings=True)
    close_year(db_conn, 2025, force_warnings=True)
    deposited = compute_fiscal_tax(db_conn, 2025).total_with_majoration
    db_conn.execute(
        "UPDATE annual_filings SET bnb_filed_at = '2026-06-30', biztax_filed_at = NULL"
        " WHERE year = 2025"
    )
    db_conn.commit()
    computed = compute_fiscal_tax(db_conn, 2025).total_with_majoration
    assert computed < deposited

    (blocker,) = [
        b for b in compute_fill_sheet(db_conn, 2025).blockers if "set-filed-provision" in b
    ]
    assert f"--amount {deposited}" in blocker
    assert tax_facts(db_conn, 2025, linked_conn=None)["final"] is False

    save_filed_provision(db_conn, 2025, amount=deposited, basis="dépôt BNB de l'exercice 2025")
    db_conn.commit()
    assert not [b for b in compute_fill_sheet(db_conn, 2025).blockers if "set-filed-provision" in b]
    assert profit_and_loss(db_conn, "2024-01-01", "2025-12-31").tax_provision == deposited
    assert profit_and_loss(db_conn, "2026-01-01", "2026-12-31").tax_catchup == computed - deposited


# ---------------------------------------------------------------------------
# Second review of #107: a filed return reads only its own record
# ---------------------------------------------------------------------------


def _car_sold_in_2026(conn, car: str, *, booked: bool = False) -> int:
    """The 2024 car is the company's own asset: 20,000 over five years from 15 October 2024,
    sold on 30 June 2026 for 8,000; 20,000 of sales in 2026. ``booked`` books its purchase,
    its depreciation and its disposal, so that its years can be closed."""
    from komptine.fixed_assets import accumulated_depreciation, depreciation_for_year, get_asset
    from komptine.journal import JournalEntryLine, create_journal_entry

    asset_id = add_asset(conn, "Voiture Exemple", "241", "6302", "2419", "2024-10-15", "20000", 5)
    set_asset_vehicle(conn, asset_id, car, username="t", reason="the car itself")
    update_asset(conn, asset_id, disposal_date="2026-06-30")
    set_disposal_proceeds(conn, asset_id, "8000", basis="la convention de vente", username="t")
    _book(conn, "2026-06-15", "550", "700", "20000")
    if booked:
        add_account(conn, "661", "Moins-values sur réalisation d'immobilisations", "expense")
        _book(conn, "2024-10-15", "241", "550", "20000")
        asset = get_asset(conn, asset_id)
        for year, day in ((2024, "2024-12-31"), (2025, "2025-12-31"), (2026, "2026-06-30")):
            _book(conn, day, "6302", "2419", str(depreciation_for_year(asset, year).quantize(D01)))
        accumulated = accumulated_depreciation(asset, 2026).quantize(D01)
        zero = Decimal("0")
        create_journal_entry(
            conn,
            "2026-06-30",
            "OD",
            "Cession",
            [
                JournalEntryLine("550", Decimal("8000"), zero),
                JournalEntryLine("2419", accumulated, zero),
                JournalEntryLine("661", Decimal("12000") - accumulated, zero),
                JournalEntryLine("241", zero, Decimal("20000")),
            ],
        )
    conn.commit()
    return asset_id


D01 = Decimal("0.01")


def _filed_figures(conn, year: int) -> tuple:
    (sale,) = vehicle_disposals(conn, year).computed
    return (
        sale.accepted_depreciation,
        compute_cadre_iii(conn, year).total_dna,
        compute_fiscal_tax(conn, year).computed_total,
    )


def test_refiling_an_earlier_year_moves_no_later_filed_return(db_conn):
    """Both returns filed before the rules were recorded. Withdrawn, 2025 would read the
    rule, and the filed 2026 return reads 2025 (its reserves at the start, its disposal's
    ratio): refused, and nothing moves (reviews of #107)."""
    from komptine.exceptions import ValidationError

    car = _long_first_year(db_conn, 2024, 2025)
    _car_sold_in_2026(db_conn, car)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    _file(db_conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")
    filed = _filed_figures(db_conn, 2026)

    with pytest.raises(ValidationError, match="ISoc return of 2026"):
        withdraw_biztax_filing(db_conn, 2025, "t")

    assert _filed_figures(db_conn, 2026) == filed
    assert _added_back(db_conn, 2025) == Decimal("1100.00")  # 2025 still as filed


def test_an_earlier_year_with_its_deposit_only_moves_no_later_filed_return(db_conn):
    car = _long_first_year(db_conn, 2024, 2025)
    _car_sold_in_2026(db_conn, car)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    _file(db_conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")
    filed = _filed_figures(db_conn, 2026)

    db_conn.execute("UPDATE annual_filings SET biztax_filed_at = NULL WHERE year = 2025")
    db_conn.commit()

    assert _filed_figures(db_conn, 2026) == filed


def test_refiling_an_earlier_year_keeps_a_later_snapshot_clean(db_conn):
    """Closed, deposited and filed without the rules. Withdrawing 2025 would move the
    provision it was deposited with, so it waits for that provision to be recorded; filing
    it again would change how the filed 2026 return reads it, so 2026 is withdrawn first.
    Both deposits recorded, the returns withdrawn later first and filed again earlier
    first, both years read as their snapshots (reviews of #107)."""
    from komptine.exceptions import ValidationError

    car = _long_first_year(db_conn, 2024, 2025)
    _car_sold_in_2026(db_conn, car, booked=True)
    _file(db_conn, 2025, biztax="2026-09-30T09:00:00+00:00")
    _file(db_conn, 2026, biztax="2027-09-30T09:00:00+00:00")
    for year in (2024, 2025, 2026):
        close_year(db_conn, year, force_warnings=True)
    db_conn.execute("UPDATE annual_filings SET bnb_filed_at = '2026-06-30' WHERE year = 2025")
    db_conn.execute("UPDATE annual_filings SET bnb_filed_at = '2027-06-30' WHERE year = 2026")
    db_conn.commit()
    assert integrity_check(db_conn, 2026)["is_clean"]

    with pytest.raises(ValidationError, match="set-filed-provision"):
        withdraw_biztax_filing(db_conn, 2025, "t")
    assert integrity_check(db_conn, 2025)["is_clean"]  # nothing moved

    for year in (2025, 2026):
        deposited = compute_fiscal_tax(db_conn, year).total_with_majoration
        save_filed_provision(db_conn, year, amount=deposited, basis=f"dépôt BNB {year}")
        db_conn.commit()
    withdraw_biztax_filing(db_conn, 2025, "t")
    with pytest.raises(ValidationError, match="ISoc return of 2026"):
        mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX bis")
    withdraw_biztax_filing(db_conn, 2026, "t")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX 2025 bis")
    mark_biztax_filed(db_conn, 2026, "t", reference="BIZTAX 2026 bis")

    assert _added_back(db_conn, 2025) == Decimal("500.00")  # the return takes the rule
    assert integrity_check(db_conn, 2025)["is_clean"]  # the deposit keeps its provision
    assert integrity_check(db_conn, 2026)["is_clean"]


def test_a_return_filed_before_the_rules_still_carries_the_question(db_conn):
    """The 2025–2026 return was filed before the rules were recorded: its car ordered in
    2026 still reads an open 0 %, in its exercise and in the 2027 disposal (review of #107)."""
    _long_first_year(db_conn, 2025, 2026)
    _sold_in_2027(db_conn)
    _file(db_conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")

    (sale,) = vehicle_disposals(db_conn, 2027).computed
    assert sale.result < 0 and sale.open_rate_years == (2026,)
    assert len(_rate_blockers(db_conn, 2027)) == 1
    assert tax_facts(db_conn, 2027, linked_conn=None)["final"] is False
    assert len(_rate_blockers(db_conn, 2026)) == 1


def _resold(conn, asset_id: int, proceeds) -> None:
    set_disposal_proceeds(conn, asset_id, str(proceeds), basis="la convention", username="t")
    conn.commit()


def test_a_disposal_at_book_value_is_not_flagged(db_conn):
    """Nothing to limit: the ratio reads the open 0 %, but the result is nil."""
    _long_first_year(db_conn, 2025, 2026)
    _, asset_id = _sold_in_2027(db_conn)
    (sale,) = vehicle_disposals(db_conn, 2027).computed
    _resold(db_conn, asset_id, sale.net_book_value)

    assert vehicle_disposals(db_conn, 2027).computed[0].result == 0
    assert _rate_blockers(db_conn, 2027) == []


def test_a_gain_goes_to_the_gain_review_not_to_1205(db_conn):
    _long_first_year(db_conn, 2025, 2026)
    _, asset_id = _sold_in_2027(db_conn)
    (sale,) = vehicle_disposals(db_conn, 2027).computed
    _resold(db_conn, asset_id, sale.net_book_value + 1000)

    blockers = compute_fill_sheet(db_conn, 2027).blockers
    (gain,) = [b for b in blockers if "Plus-value sur véhicule" in b]
    assert "art. 3, 5°" in gain  # the open rate named in the gain's own review
    assert not [b for b in blockers if "1205" in b]


def test_lost_vat_on_a_car_still_to_decide_blocks_its_write_off(db_conn):
    """The VAT of a 2026 invoice for the car ordered in 2026, lost in 2029: its split would
    reuse the open 0 %. It stays unresolved (DNA in full, the precaution) and the write-off's
    exercise blocks until a rate is recorded for it (review of #107)."""
    from komptine.vat import (
        VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT,
        VAT_WRITE_OFF_DNA_ACCOUNT,
        VAT_WRITE_OFF_RECEIVABLE_ACCOUNT,
        delete_vat_write_off,
        lost_vat_breakdown,
        post_vat_write_off,
        set_lost_vat_rate_override,
    )

    _long_first_year(db_conn, 2025, 2026)
    _ordered_in_2026(db_conn, cost=None)
    for code, label, kind in (
        (VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT, "TVA irrécupérable", "expense"),
        (VAT_WRITE_OFF_DNA_ACCOUNT, "TVA irrécupérable DNA", "expense"),
        (VAT_WRITE_OFF_RECEIVABLE_ACCOUNT, "TVA à récupérer", "asset"),
    ):
        add_account(db_conn, code, label, kind)
    _lost_invoice(db_conn, "doc-car-2026", account="6142", vat="73.50")
    _book(db_conn, "2029-03-01", "550", "700", "1000")
    today = datetime.date(2030, 3, 1)

    (split,) = lost_vat_breakdown(db_conn, today=today)[2029].documents
    assert (split.resolved, split.open_vehicle_rate) == (False, True)
    assert (split.dna, split.accounts) == (Decimal("73.50"), ("6142",))
    post_vat_write_off(db_conn, 2029, username="t", basis="délai expiré", today=today)
    (blocker,) = [b for b in compute_fill_sheet(db_conn, 2029).blockers if "set-lost-rate" in b]
    assert "doc-car-" in blocker
    assert tax_facts(db_conn, 2029, linked_conn=None)["final"] is False

    # The decision: the write-off deleted, the rate recorded, the write-off booked again.
    delete_vat_write_off(db_conn, 2029, username="t", reason="taux à décider")
    set_lost_vat_rate_override(
        db_conn, "doc-car-2026", rate="0", username="t", basis="0 % confirmé par le conseil"
    )
    db_conn.commit()
    post_vat_write_off(db_conn, 2029, username="t", basis="délai expiré", today=today)
    assert not [b for b in compute_fill_sheet(db_conn, 2029).blockers if "set-lost-rate" in b]


def test_a_recorded_rate_resolves_the_lost_vat_of_that_car(db_conn):
    from komptine.vat import lost_vat_breakdown, set_lost_vat_rate_override

    _long_first_year(db_conn, 2025, 2026)
    _ordered_in_2026(db_conn, cost=None)
    _lost_invoice(db_conn, "doc-car-2026", account="6142", vat="73.50")
    set_lost_vat_rate_override(
        db_conn, "doc-car-2026", rate="0", username="t", basis="0 % confirmé par le conseil"
    )
    db_conn.commit()

    (split,) = lost_vat_breakdown(db_conn, today=datetime.date(2030, 3, 1))[2029].documents
    assert (split.resolved, split.open_vehicle_rate) == (True, False)


def _lost_invoice(conn, doc_id: str, *, account: str, vat: str) -> None:
    """A 2026 purchase invoice whose VAT was never deducted, paid and booked on ``account``."""
    gross = Decimal("350.00") + Decimal(vat)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
        " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
        " source_file) VALUES (?, ?, 'purchase_invoice', 'Garage Exemple', ?, '2026-05-10',"
        " '350.00', ?, ?, 'f.pdf')",
        (doc_id, "ch-" + doc_id, "N-" + doc_id, vat, str(gross)),
    )
    conn.execute(
        "INSERT INTO accountant_journal_bookings (source, year, quarter, period, booking_no,"
        " document_number, deducted_vat, matched_document_id, match_method) VALUES"
        " ('accountant_journal', 2026, 2, '2026-Q2', ?, ?, ?, ?, 'document_number')",
        ("bk-" + doc_id, "N-" + doc_id, vat, doc_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
        " vat_grid_code) VALUES (?, '0.21', '350.00', ?, '82')",
        (doc_id, vat),
    )
    from komptine.journal import JournalEntryLine, create_journal_entry

    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount,"
        " currency, import_batch) VALUES (4242, 'BE1', '2026-05-12', '2026-05-12', ?, 'EUR',"
        " 't')",
        (str(-gross),),
    )
    create_journal_entry(
        conn,
        "2026-05-12",
        "FIN",
        "Garage",
        [
            JournalEntryLine(account, gross, Decimal("0")),
            JournalEntryLine("550", Decimal("0"), gross),
        ],
        bank_transaction_id=4242,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount)"
        " VALUES (4242, ?, ?)",
        (doc_id, str(gross)),
    )
    conn.commit()


def test_the_recovery_command_is_complete_and_parses(db_conn):
    """The fill sheet's set-filed-provision command, placeholders filled in, is accepted by
    the CLI's own options (review of #107)."""
    import re
    import shlex

    from komptine.cli import main

    _long_first_year(db_conn, 2024, 2025)
    _book(db_conn, "2026-03-01", "550", "700", "1000")
    _file(db_conn, 2025, biztax="2026-09-30T09:00:00+00:00")
    close_year(db_conn, 2024, force_warnings=True)
    close_year(db_conn, 2025, force_warnings=True)
    db_conn.execute(
        "UPDATE annual_filings SET bnb_filed_at = '2026-06-30', biztax_filed_at = NULL"
        " WHERE year = 2025"
    )
    db_conn.commit()
    (blocker,) = [
        b for b in compute_fill_sheet(db_conn, 2025).blockers if "set-filed-provision" in b
    ]

    command = re.search(r"komptine (biztax set-filed-provision [^)]*)", blocker).group(1)
    assert "--basis" in command and "--username" in command
    filled = command.replace("<the deposit's reference>", "BNB-2025").replace("<you>", "t")
    group, name, *args = shlex.split(filled)
    parent = main.make_context("komptine", [group, name, *args], resilient_parsing=True)
    sub = main.get_command(parent, group)
    cmd = sub.get_command(parent, name)
    params = cmd.make_context(name, args).params  # raises on a missing or unknown option
    assert params["year"] == 2025 and params["basis"] == "BNB-2025" and params["username"] == "t"


# ---------------------------------------------------------------------------
# Third review of #107
# ---------------------------------------------------------------------------


def test_a_new_disposal_reads_what_the_earlier_filed_returns_accepted(db_conn):
    """2025 filed before the rules (its 2025 depreciation accepted at 75 %), the 2026
    return open: the 2026 disposal's ratio reads the 75 % the 2025 return accepted, not
    the 90 % the rule would give 2025 today (review of #107)."""
    car = _long_first_year(db_conn, 2024, 2025)
    _car_sold_in_2026(db_conn, car)
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    _file(db_conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")
    (as_filed,) = vehicle_disposals(db_conn, 2026).computed  # everything in the old form
    db_conn.execute("UPDATE annual_filings SET biztax_filed_at = NULL WHERE year = 2026")
    db_conn.commit()

    (sale,) = vehicle_disposals(db_conn, 2026).computed

    assert sale.accepted_depreciation == as_filed.accepted_depreciation
    assert car_rate_year(db_conn, 2025, read_by=2026) == 2025  # 2025's own filed form


def test_a_write_off_booked_before_the_order_date_was_corrected_blocks(db_conn):
    """Booked with the car ordered in December 2025 (75 %: 18.38 added back), the order
    date then corrected to March 2026: today's split adds back all 73.50. The open return
    of the write-off's year blocks until the write-off is booked again (review of #107)."""
    from komptine.vat import (
        VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT,
        VAT_WRITE_OFF_DNA_ACCOUNT,
        VAT_WRITE_OFF_RECEIVABLE_ACCOUNT,
        delete_vat_write_off,
        load_vat_write_off,
        post_vat_write_off,
    )

    _long_first_year(db_conn, 2025, 2026)
    car = _ordered_in_2026(db_conn, cost=None)
    update_vehicle(db_conn, car, order_date="2025-12-15")
    for code, label, kind in (
        (VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT, "TVA irrécupérable", "expense"),
        (VAT_WRITE_OFF_DNA_ACCOUNT, "TVA irrécupérable DNA", "expense"),
        (VAT_WRITE_OFF_RECEIVABLE_ACCOUNT, "TVA à récupérer", "asset"),
    ):
        add_account(db_conn, code, label, kind)
    _lost_invoice(db_conn, "doc-car-2026", account="6142", vat="73.50")
    _book(db_conn, "2029-03-01", "550", "700", "1000")
    today = datetime.date(2030, 3, 1)
    post_vat_write_off(db_conn, 2029, username="t", basis="délai expiré", today=today)
    assert load_vat_write_off(db_conn, 2029).dna_amount == Decimal("18.38")
    assert not [b for b in compute_fill_sheet(db_conn, 2029).blockers if "doc-car-" in b]

    update_vehicle(db_conn, car, order_date="2026-03-10")

    (blocker,) = [b for b in compute_fill_sheet(db_conn, 2029).blockers if "doc-car-" in b]
    assert "18,38" in blocker and "73,50" in blocker
    delete_vat_write_off(db_conn, 2029, username="t", reason="date de commande corrigée")
    post_vat_write_off(db_conn, 2029, username="t", basis="délai expiré", today=today)
    assert not [b for b in compute_fill_sheet(db_conn, 2029).blockers if "18,38" in b]
