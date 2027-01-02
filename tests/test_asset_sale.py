"""The sale of a fixed asset balances, whoever booked its depreciation (issue #62).

A machine of €5,000, bought on 1 January 2024 and depreciated over 5 years, is sold in 2026
for €4,000. The reports add the depreciation that no entry books; the entry of the sale takes
all of it off 2409, booked or not.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from komptine import fixed_assets, year_close
from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.company import set_company
from komptine.exceptions import KomptineError
from komptine.fixed_assets import (
    accumulated_by_account,
    add_asset,
    derived_depreciation_atoms,
    update_asset,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import account_ledger, balance_sheet, profit_and_loss
from komptine.year_close import close_year, integrity_check, mark_bnb_filed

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
    "6301": "expense",
    "6303": "expense",
    "6340": "expense",
    "763": "income",
}
NOTE = "Fixed-asset note vs balance sheet"
REGISTER = "Fixed-asset register vs balance sheet"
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
    metadata["rules"].remove("depreciation_as_charged")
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
    assert errors(books, 2026) == [NOTE, REGISTER]
    with pytest.raises(KomptineError, match=REGISTER):
        close_year(books, 2026, closed_by="t", force_warnings=True)


@pytest.mark.parametrize("form", ["SRL", "PP"])
def test_a_sale_date_without_its_entry_stops_the_close(books, machine, form):
    """5,000 bought, 2,000 depreciated, the sale date recorded and no entry: 3,000 is left.

    The sheet balances, so only the register can tell, for a company as for a sole proprietor.
    """
    set_company(books, {"legal_form": form}, username="t")
    update_asset(books, machine, disposal_date="2026-01-01")
    assert fixed_assets_left(books, "2026-12-31") == {"240": Decimal("3000")}
    with pytest.raises(KomptineError, match=REGISTER) as refused:
        close_year(books, 2026, closed_by="t", force_warnings=True)
    assert "240: balance sheet 5000.00 EUR, register 0.00 EUR" in str(refused.value)
    assert "2409: balance sheet -2000.00 EUR, register 0.00 EUR" in str(refused.value)

    sale(books, "2000")
    close_year(books, 2026, closed_by="t", force_warnings=True)


def test_the_register_is_compared_account_by_account(books, machine):
    """The whole of 22/27 foots, but the machine's 2409 holds 100 of the fittings' 2609."""
    entry(books, "2024-01-01", {"260": "6000", "550": "-6000"})
    add_asset(books, "Fittings", "260", "6302", "2609", "2024-01-01", "6000", 5)
    entry(books, "2024-12-31", {"6302": "2200", "2409": "-1100", "2609": "-1100"})
    assert fixed_assets_left(books, "2024-12-31") == {
        "240": Decimal("3900"),
        "260": Decimal("4900"),
    }
    check = next(c for c in run_audit(books, 2024).checks if str(c.name) == REGISTER)
    assert not check.passed
    assert check.years == ["2024"]
    assert str(check.details) == (
        "2024: 2409: balance sheet -1100.00 EUR, register -1000.00 EUR (diff -100.00); "
        "2024: 2609: balance sheet -1100.00 EUR, register -1200.00 EUR (diff 100.00)"
    )
    assert NOTE not in errors(books, 2024)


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
    assert errors(books, 2026) == [NOTE, REGISTER]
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


#: The fittings' share of 2026 up to 1 July: 181 days of €1,200 a year.
FITTINGS_LAST = "595.07"


def test_two_assets_sold_in_one_entry_each_take_their_last_months(books, machine, three_assets):
    """One 63x line for both: each accumulated account takes its own asset's share."""
    fittings = books.execute("SELECT id FROM fixed_assets WHERE asset_account = '260'").fetchone()
    for asset in (machine, fittings["id"]):
        update_asset(books, asset, disposal_date="2026-07-01")
    both = Decimal(LAST) + Decimal(FITTINGS_LAST)
    entry(
        books,
        "2026-07-01",
        {
            **{"416": "8000", "6302": str(both), "2409": "2000", "2609": "2400"},
            **{"240": "-5000", "260": "-6000", "763": "-2490.96"},
        },
    )
    assert fixed_assets_left(books, "2026-12-31") == {"241": Decimal("1200")}
    year = profit_and_loss(books, "2026-01-01", "2026-12-31")
    assert {r.account_code: r.amount for r in year.rows} == {
        "6302": both,
        "6303": Decimal("600"),
        "763": Decimal("2490.96"),
    }
    assert errors(books, 2026) == []


def test_two_assets_sold_with_other_last_months_are_named(books, machine, three_assets):
    """The entry charges 1,000 for the two: the register cannot share it, and says so."""
    fittings = books.execute("SELECT id FROM fixed_assets WHERE asset_account = '260'").fetchone()
    for asset in (machine, fittings["id"]):
        update_asset(books, asset, disposal_date="2026-07-01")
    entry(
        books,
        "2026-07-01",
        {
            **{"416": "8000", "6302": "1000", "2409": "2000", "2609": "2400"},
            **{"240": "-5000", "260": "-6000", "763": "-2400"},
        },
    )
    fixed_assets_left(books, "2026-12-31")
    assert REGISTER in errors(books, 2026)


def test_a_sheet_the_former_rule_balanced_keeps_its_split(books, three_assets):
    """The van's year is booked on the fittings' account, and 1,000 moved off the machine's.

    The sheet balanced before this rule, and a year deposited with it keeps each rubric:
    the fittings (26) keep the van's 600 beside their own 600, the van (24) takes its year
    from the register, and the machine (24) shows the 1,000 moved to 2319.
    """
    entry(books, "2024-12-31", {"6303": "600", "2609": "-600"})
    entry(books, "2024-12-31", {"2409": "1000", "2319": "-1000"})
    assert fixed_assets_left(books, "2024-12-31") == {
        "2319": Decimal("-1000"),
        "240": Decimal("5000"),
        "241": Decimal("2400"),
        "260": Decimal("4800"),
    }


def misbooked_2024(books):
    """The van's year on 6303 but 2319, and 600 on the fittings' 2609 against 6301.

    Both rules balance this sheet, and split it otherwise: the former counts the 600 on 2609
    as the fittings' own, and gives the van its year from the register.
    """
    entry(books, "2024-12-31", {"6301": "600", "2609": "-600"})
    entry(books, "2024-12-31", {"6303": "600", "2319": "-600"})


FORMER_2024 = {
    "2319": Decimal("-600"),
    "240": Decimal("4000"),
    "241": Decimal("2400"),
    "260": Decimal("4800"),
}


def closed_before_the_rule(books, monkeypatch, year=2024):
    """Close ``year`` as a version before this rule did: the former rows in its snapshot,
    the rule not among those it lists, and no register check before the close."""
    with monkeypatch.context() as before:
        before.setattr(fixed_assets, "_former_years", lambda conn: frozenset({year}))
        before.setattr(
            year_close, "readiness_check", lambda conn, y: {"errors": [], "warnings": []}
        )
        rules = dict(year_close.SNAPSHOT_RULES)
        del rules[fixed_assets.DEPRECIATION_AS_CHARGED]
        before.setattr(year_close, "SNAPSHOT_RULES", rules)
        close_year(books, year, closed_by="t")


def test_a_year_deposited_with_the_former_rows_keeps_them(books, three_assets, monkeypatch):
    """A rule changed after a deposit keeps its old form: 24 and 26 stay as deposited."""
    misbooked_2024(books)
    assert fixed_assets_left(books, "2024-12-31") == {
        **FORMER_2024,
        "241": Decimal("3000"),
        "260": Decimal("4200"),
    }
    closed_before_the_rule(books, monkeypatch)
    assert fixed_assets_left(books, "2024-12-31") != FORMER_2024  # closed, not deposited

    mark_bnb_filed(books, 2024, "t")
    assert fixed_assets_left(books, "2024-12-31") == FORMER_2024
    assert integrity_check(books, 2024)["is_clean"]
    # The next exercise reads the rule, and its ledger starts where the deposit left off.
    left = fixed_assets_left(books, "2025-12-31")
    assert left == {
        "2319": Decimal("-600"),
        "240": Decimal("3000"),
        "241": Decimal("2400"),
        "260": Decimal("3000"),
    }
    for account, cost in three_assets.items():
        rows = account_ledger(books, account + "9", from_date="2024-01-01", to_date="2025-12-31")
        assert sum(r.credit - r.debit for r in rows) == cost - left[account]


def test_a_year_closed_with_the_rule_keeps_it_once_deposited(books, machine):
    close_year(books, 2024, closed_by="t", force_warnings=True)
    [metadata] = books.execute("SELECT metadata_json FROM year_snapshots").fetchone()
    assert fixed_assets.DEPRECIATION_AS_CHARGED in json.loads(metadata)["rules"]
    mark_bnb_filed(books, 2024, "t")
    assert fixed_assets._former_years(books) == frozenset()
    assert integrity_check(books, 2024)["is_clean"]


def test_an_older_trial_balance_is_compared_with_the_former_rows(books, three_assets, monkeypatch):
    """Nothing is sold, yet the former AMO rows credit 2419 and 2609 otherwise than now.

    The recomputed trial balance takes the former rows for this year: no account leaves
    the comparison. Read with this rule, the two accounts would differ.
    """
    misbooked_2024(books)
    closed_before_the_rule(books, monkeypatch)

    def trial_balance_diffs():
        diffs = integrity_check(books, 2024)["diffs"]
        return [d["account_or_grid"] for d in diffs if d["section"] == "trial_balance"]

    assert trial_balance_diffs() == []
    row = books.execute("SELECT metadata_json FROM year_snapshots").fetchone()
    metadata = json.loads(row["metadata_json"])
    metadata["rules"].append(fixed_assets.DEPRECIATION_AS_CHARGED)
    books.execute("UPDATE year_snapshots SET metadata_json = ?", (json.dumps(metadata),))
    books.commit()
    assert trial_balance_diffs() == ["2419/closing_credit", "2609/closing_credit"]


def test_an_older_snapshot_compares_the_accounts_of_the_assets_it_did_not_sell(books, machine):
    """Before the rule, a change on the 2x9 account of an asset nothing sold is reported."""
    close_year(books, 2024, closed_by="t", force_warnings=True)
    row = books.execute("SELECT trial_balance_json, metadata_json FROM year_snapshots").fetchone()
    trial, metadata = (json.loads(column) for column in row)
    [accumulated] = [r for r in trial if r["account_code"] == "2409"]
    assert accumulated["period_credit"] == "1000.00"
    accumulated["period_credit"] = "999.00"
    metadata["rules"].remove("depreciation_as_charged")
    books.execute(
        "UPDATE year_snapshots SET trial_balance_json = ?, metadata_json = ?",
        (json.dumps(trial), json.dumps(metadata)),
    )
    books.commit()
    assert [d["account_or_grid"] for d in integrity_check(books, 2024)["diffs"]] == [
        "2409/closing_credit"
    ]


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
