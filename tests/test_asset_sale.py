"""The sale of a fixed asset balances, whoever booked its depreciation (issue #62).

A machine of €5,000, bought on 1 January 2024 and depreciated over 5 years, is sold in 2026
for €4,000. The reports add the depreciation that no entry books; the entry of the sale takes
all of it off 2409, booked or not.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.company import set_company
from komptine.fixed_assets import (
    accumulated_by_account,
    add_asset,
    derived_depreciation_atoms,
    update_asset,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import account_ledger, balance_sheet, profit_and_loss
from komptine.year_close import close_year, integrity_check

ACCOUNTS = {
    "1109": "equity",
    "221": "asset",
    "2219": "asset",
    "2319": "asset",
    "240": "asset",
    "2409": "asset",
    "241": "asset",
    "2419": "asset",
    "260": "asset",
    "2609": "asset",
    "409": "asset",
    "416": "asset",
    "550": "asset",
    "6302": "expense",
    "6303": "expense",
    "6340": "expense",
    "763": "income",
}
NOTE = "Fixed-asset note vs balance sheet"
BOOKED = "Fixed-asset depreciation booked"


def entry(conn, day, lines, journal="OD"):
    """``lines`` is ``{account: amount}``, a debit above zero and a credit below."""
    zero = Decimal("0")
    create_journal_entry(
        conn,
        day,
        journal,
        "test",
        [
            JournalEntryLine(code, max(Decimal(amount), zero), max(-Decimal(amount), zero))
            for code, amount in lines.items()
        ],
    )
    conn.commit()


def depreciation(conn, year, amount="1000"):
    entry(conn, f"{year}-12-31", {"6302": amount, "2409": f"-{amount}"})


def sale(conn, taken_off, day="2026-01-01", account="240"):
    """The entry of the sale; the gain or the loss follows from the depreciation taken off."""
    gain = Decimal("4000") + Decimal(taken_off) - Decimal("5000")
    lines = {"416": "4000", account + "9": taken_off, account: "-5000", "763": str(-gain)}
    entry(conn, day, lines)


def fixed_assets_left(conn, day):
    """The rows of class 2 on a balance sheet, which must balance."""
    sheet = balance_sheet(conn, day)
    assert sheet.total_assets == sheet.total_liabilities_equity, day
    return {r.account_code: r.balance for r in sheet.assets if r.account_code.startswith("2")}


def errors(conn, year):
    return [str(check.name) for check in run_audit(conn, year).errors]


@pytest.fixture
def books(db_conn):
    for code, kind in ACCOUNTS.items():
        add_account(db_conn, code, code, kind)
    entry(db_conn, "2024-01-01", {"550": "20000", "1109": "-20000"})
    return db_conn


@pytest.fixture
def machine(books):
    entry(books, "2024-01-01", {"240": "5000", "550": "-5000"})
    return add_asset(books, "Machine", "240", "6302", "2409", "2024-01-01", "5000", 5)


@pytest.mark.parametrize("closed", [(), (2024,), (2024, 2025)])
@pytest.mark.parametrize("booked", [(), (2024,), (2025,), (2024, 2025)])
def test_a_sale_reads_the_same_whoever_booked_the_depreciation(books, machine, booked, closed):
    for year in (2024, 2025):
        if year in booked:
            depreciation(books, year)
        if year in closed:
            close_year(books, year, closed_by="t", force_warnings=True)

    update_asset(books, machine, disposal_date="2026-01-01")
    sale(books, "2000")

    assert fixed_assets_left(books, "2025-12-31") == {"240": Decimal("3000")}
    assert fixed_assets_left(books, "2026-12-31") == {}
    assert balance_sheet(books, "2026-12-31").total_assets == Decimal("19000")
    assert profit_and_loss(books, "2026-01-01", "2026-12-31").result_before_tax == Decimal("1000")
    assert errors(books, 2026) == []
    assert all(integrity_check(books, year)["is_clean"] for year in closed)


#: The register's share of 2026 for a machine sold on 1 July: 181 of 365 days.
LAST = "495.89"


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param(
            [{"416": "4000", "2409": "2495.89", "240": "-5000", "763": "-1495.89"}],
            id="left to the register",
        ),
        pytest.param(
            [
                {"6302": LAST, "2409": f"-{LAST}"},
                {"416": "4000", "2409": "2495.89", "240": "-5000", "763": "-1495.89"},
            ],
            id="booked first",
        ),
        pytest.param(
            [{"416": "4000", "6302": LAST, "2409": "2000", "240": "-5000", "763": "-1495.89"}],
            id="in the entry of the sale",
        ),
        pytest.param(
            [
                {"416": "4000", "763": "-4000"},
                {"763": "5000", "240": "-5000"},
                {"2409": "2495.89", "763": "-2495.89"},
            ],
            id="one entry per step",
        ),
    ],
)
def test_the_depreciation_up_to_the_sale_counts_once(books, machine, entries):
    update_asset(books, machine, disposal_date="2026-07-01")
    for lines in entries:
        entry(books, "2026-07-01", lines)

    year = profit_and_loss(books, "2026-01-01", "2026-12-31")
    assert {r.account_code: r.amount for r in year.rows} == {
        "6302": Decimal(LAST),
        "763": Decimal("1495.89"),
    }
    assert fixed_assets_left(books, "2026-12-31") == {}
    assert fixed_assets_left(books, "2027-12-31") == {}
    assert errors(books, 2026) == []


def test_a_year_closed_with_the_former_trial_balance_stays_clean(books, machine):
    """It held the last months' depreciation of the sold asset a second time on 2409."""
    for year in (2024, 2025):
        depreciation(books, year)
    update_asset(books, machine, disposal_date="2026-07-01")
    entry(books, "2026-07-01", {"6302": LAST, "2409": f"-{LAST}"})
    sale(books, "2495.89", "2026-07-01")
    close_year(books, 2026, closed_by="t", force_warnings=True)

    row = books.execute("SELECT trial_balance_json, metadata_json FROM year_snapshots").fetchone()
    trial, metadata = (json.loads(column) for column in row)
    [accumulated] = [r for r in trial if r["account_code"] == "2409"]
    assert accumulated["period_credit"] == LAST
    accumulated["period_credit"] = str(2 * Decimal(LAST))

    def differences():
        books.execute(
            "UPDATE year_snapshots SET trial_balance_json = ?, metadata_json = ?",
            (json.dumps(trial), json.dumps(metadata)),
        )
        books.commit()
        return [d["account_or_grid"] for d in integrity_check(books, 2026)["diffs"]]

    assert differences() == ["2409/closing_credit"]
    del metadata["depreciation_as_charged"]
    assert differences() == []


@pytest.mark.parametrize(
    "taken_off, left",
    [
        pytest.param("0", {"2409": Decimal("-2000")}, id="nothing"),
        pytest.param("1500", {"2409": Decimal("-500")}, id="too little"),
        pytest.param("2400", {"2409": Decimal("400")}, id="too much"),
        pytest.param(None, {"240": Decimal("3000")}, id="no entry"),
    ],
)
def test_a_wrong_entry_stays_in_sight_and_the_sheet_balances(books, machine, taken_off, left):
    update_asset(books, machine, disposal_date="2026-01-01")
    if taken_off is not None:
        sale(books, taken_off)
    assert fixed_assets_left(books, "2026-12-31") == left
    assert errors(books, 2026) == [NOTE]


def test_a_correction_is_not_taken_for_a_sale(books, machine):
    """Its 63x line says that it takes back depreciation: the debit on 2409 counts once."""
    depreciation(books, 2024, "1500")
    entry(books, "2024-12-31", {"2409": "500", "6302": "-500"})
    assert accumulated_by_account(books, "2024-12-31") == {}
    assert fixed_assets_left(books, "2024-12-31") == {"240": Decimal("4000")}


def test_depreciation_booked_a_year_late_is_named_and_the_sheet_balances(books, machine):
    """The register charged 2025 already: 2026 carries its own share and the late one."""
    entry(books, "2026-03-10", {"6302": "1000", "2409": "-1000"})
    depreciation(books, 2026)
    assert fixed_assets_left(books, "2026-12-31") == {"240": Decimal("1000")}
    assert errors(books, 2026) == [NOTE]
    assert BOOKED in [str(check.name) for check in run_audit(books, 2026).warnings]


@pytest.fixture
def three_assets(books, machine):
    """A van and fittings beside the machine, at €600 and €1,200 a year; a building in 2027."""
    entry(books, "2024-01-01", {"241": "3000", "260": "6000", "550": "-9000"})
    add_asset(books, "Van", "241", "6303", "2419", "2024-01-01", "3000", 5)
    add_asset(books, "Fittings", "260", "6302", "2609", "2024-01-01", "6000", 5)
    entry(books, "2027-01-01", {"221": "9000", "550": "-9000"})
    add_asset(books, "Building", "221", "6302", "2219", "2027-01-01", "9000", 30)
    return {"240": Decimal("5000"), "241": Decimal("3000"), "260": Decimal("6000")}


@pytest.mark.parametrize(
    "day, entries",
    [
        pytest.param("2024-12-31", [], id="left to the register"),
        pytest.param("2025-06-15", [], id="in the course of a year"),
        pytest.param(
            "2024-12-31",
            [("2024-12-31", {"6302": "1000", "2409": "-1000"})],
            id="one of the three",
        ),
        pytest.param(
            "2024-12-31",
            [("2024-12-31", {"6302": "1000", "240": "-1000"})],
            id="straight on the asset",
        ),
        pytest.param(
            "2024-12-31",
            [("2024-12-31", {"6302": "1000", "6340": "5000", "2409": "-1000", "409": "-5000"})],
            id="in one entry with a write-down",
        ),
        pytest.param(
            "2024-12-31",
            [("2024-12-31", {"6303": "600", "2409": "-600"})],
            id="on the account of another asset",
        ),
        *(
            pytest.param(
                day,
                [
                    ("2024-12-31", {"6302": "1000", "2319": "-1000"}),
                    ("2025-03-10", {"2319": "1000", "2409": "-1000"}),
                ],
                id=f"on a wrong account, then moved, {day}",
            )
            for day in ("2025-06-15", "2025-12-31")
        ),
        *(
            pytest.param(
                day,
                [
                    ("2025-12-31", {"6302": "4400", "2409": "-2000", "2609": "-2400"}),
                    ("2026-03-10", {"2409": "1000", "2609": "1200", "6302": "-2200"}),
                ],
                id=f"twice, taken back the next year, {day}",
            )
            for day in ("2026-06-15", "2026-12-31")
        ),
    ],
)
def test_each_asset_shows_at_the_value_of_the_register(books, three_assets, day, entries):
    """However its depreciation is booked, as long as the income statements carry it once."""
    for date, lines in entries:
        entry(books, date, lines)
    years = int(day[:4]) - (2023 if day.endswith("12-31") else 2024)
    assert fixed_assets_left(books, day) == {
        account: cost - years * cost / 5 for account, cost in three_assets.items()
    }


@pytest.mark.parametrize(
    "day, entries",
    [
        pytest.param(
            "2026-07-01",
            [{"416": "4000", "6302": LAST, "2409": "2000", "240": "-5000", "763": "-1495.89"}],
            id="with its last months",
        ),
        pytest.param(
            "2026-07-01",
            [
                {"416": "4000", "763": "1000", "240": "-5000"},
                {"6302": LAST, "2409": "2000", "763": "-2495.89"},
            ],
            id="in two entries",
        ),
        pytest.param(
            "2026-12-31",
            [
                {
                    **{"416": "4000", "2409": "2000", "240": "-5000", "763": "-1997.26"},
                    # 364 of 365 days of the machine, and the year of the two others.
                    **{"6302": "2197.26", "6303": "600", "2419": "-600", "2609": "-1200"},
                }
            ],
            id="with the depreciation of them all",
        ),
    ],
)
def test_a_sale_leaves_the_other_assets_alone(books, machine, three_assets, day, entries):
    update_asset(books, machine, disposal_date=day)
    for lines in entries:
        entry(books, day, lines)
    if day < "2026-12-31":
        left = {"241": Decimal("1800"), "260": Decimal("3600")}
        assert fixed_assets_left(books, "2026-09-15") == left
    left = {"241": Decimal("1200"), "260": Decimal("2400")}
    assert fixed_assets_left(books, "2026-12-31") == left
    assert errors(books, 2026) == []


def test_a_charge_booked_outside_the_register_stays_where_it_is(books, three_assets):
    """2319 is no asset's account: the machine's 1,000 is there, the two others get theirs."""
    entry(books, "2024-12-31", {"6302": "2200", "2319": "-1000", "2609": "-1200"})
    assert fixed_assets_left(books, "2024-12-31") == {
        "2319": Decimal("-1000"),
        "240": Decimal("5000"),
        "241": Decimal("2400"),
        "260": Decimal("4800"),
    }


def test_a_quarter_booked_during_the_year_takes_nothing_from_the_year_before(books, three_assets):
    """It charges 2025. 2024 is still the register's, for the fittings as for the others."""
    entry(books, "2025-03-31", {"6302": "300", "2609": "-300"})
    assert fixed_assets_left(books, "2025-06-15") == {
        "240": Decimal("4000"),
        "241": Decimal("2400"),
        "260": Decimal("4500"),
    }


def test_the_ledger_ends_where_the_balance_sheet_does(books, three_assets):
    """2024's share of the machine is booked on the van's account, and moved in 2025."""
    entry(books, "2024-12-31", {"6302": "1000", "2419": "-1000"})
    entry(books, "2025-03-10", {"2419": "1000", "2409": "-1000"})
    entry(
        books,
        "2025-12-31",
        {"6302": "2200", "6303": "600", "2409": "-1000", "2419": "-600", "2609": "-1200"},
    )

    derived = derived_depreciation_atoms(books, "2024-01-01", "2025-12-31")
    assert [(a.year, a.account_code, a.debit - a.credit) for a in derived] == [
        (2024, "6302", Decimal("1200")),
        (2024, "6303", Decimal("600")),
        (2024, "2409", Decimal("-1000")),
        (2024, "2609", Decimal("-800")),
        (2025, "2409", Decimal("1000")),
        (2025, "2419", Decimal("-600")),
        (2025, "2609", Decimal("-400")),
    ]
    assert fixed_assets_left(books, "2024-12-31") == {
        "240": Decimal("4000"),
        "241": Decimal("2000"),
        "260": Decimal("5200"),
    }
    left = fixed_assets_left(books, "2025-12-31")
    assert left == {"240": Decimal("3000"), "241": Decimal("1800"), "260": Decimal("3600")}
    for account, cost in three_assets.items():
        rows = account_ledger(books, account + "9", from_date="2024-01-01", to_date="2025-12-31")
        assert sum(r.credit - r.debit for r in rows) == cost - left[account]


def test_a_sale_in_a_year_that_closes_in_june(books):
    """Sold on the first day of an exercise: the entry takes off the two before it."""
    set_company(books, {"financial_year_end": "06-30"}, username="t", basis="art. 10")
    entry(books, "2024-07-01", {"240": "5000", "550": "-5000"})
    machine = add_asset(books, "Machine", "240", "6302", "2409", "2024-07-01", "5000", 5)
    update_asset(books, machine, disposal_date="2026-07-01")
    sale(books, "2000", day="2026-07-01")
    for day, left in (
        ("2026-06-30", {"240": Decimal("3000")}),
        ("2026-12-31", {}),
        ("2027-06-30", {}),
    ):
        assert fixed_assets_left(books, day) == left


def test_a_sale_of_an_asset_of_the_opening_balance(books, machine):
    """1,000 came with the opening entry, 2,000 is the register's: the sale takes off both."""
    entry(books, "2024-01-01", {"260": "5000", "2609": "-1000", "1109": "-4000"}, journal="OUV")
    fittings = add_asset(
        books,
        "Fittings",
        "260",
        "6302",
        "2609",
        "2023-01-01",
        "5000",
        5,
        prior_accumulated_depreciation="1000",
        prior_accumulated_through_year=2023,
    )
    update_asset(books, fittings, disposal_date="2026-01-01")
    sale(books, "3000", account="260")
    left = {"240": Decimal("3000"), "260": Decimal("2000")}
    assert fixed_assets_left(books, "2025-12-31") == left
    assert fixed_assets_left(books, "2026-12-31") == {"240": Decimal("2000")}
