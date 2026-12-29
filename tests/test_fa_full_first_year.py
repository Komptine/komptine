"""A sole proprietor's full first annuity.

Art. 196 §2 CIR92 makes a company depreciate pro rata temporis in the year of acquisition. It
sits in the corporate-tax title: a sole proprietor may take the whole annuity that year. The
choice is the asset's own (``fixed_assets.full_first_year``), pro rata unless it says so, and a
company's books refuse it.
"""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from komptine import company
from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.cli import main
from komptine.db import get_connection
from komptine.exceptions import ValidationError, YearClosedError
from komptine.fixed_assets import (
    add_asset,
    depreciation_schedule,
    get_asset,
    import_register_csv,
    update_asset,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet, profit_and_loss
from tests.synthetic import valid_vat

D = Decimal
PRO_RATA = [(2025, D("133.70")), (2026, D("400.00")), (2027, D("400.00")), (2028, D("266.30"))]
FULL = [(2025, D("400.00")), (2026, D("400.00")), (2027, D("400.00"))]


def _accounts(conn) -> None:
    add_account(conn, "240", "Mobilier", "asset")
    add_account(conn, "2409", "Amortissements sur mobilier", "asset")
    add_account(conn, "6302", "Dotations aux amortissements", "expense")


@pytest.fixture
def pp_db(db_conn):
    company.set_company(db_conn, {"legal_form": "PP"}, username="setup")
    _accounts(db_conn)
    return db_conn


@pytest.fixture
def company_db(db_conn):
    company.set_company(db_conn, {"legal_form": "SRL"}, username="setup")
    _accounts(db_conn)
    return db_conn


def _laptop(conn, **options) -> int:
    """1,200.00 bought on 1 September 2025, three years: 122 of the year's 365 days are left."""
    return add_asset(
        conn,
        label="Laptop",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-09-01",
        acquisition_cost=D("1200.00"),
        useful_life_years=3,
        **options,
    )


def _charges(conn, asset_id: int) -> list[tuple[int, Decimal]]:
    return [
        (r.year, r.annual_depreciation) for r in depreciation_schedule(get_asset(conn, asset_id))
    ]


def test_pro_rata_stays_the_default(pp_db):
    asset_id = _laptop(pp_db)
    assert get_asset(pp_db, asset_id).full_first_year is False
    assert _charges(pp_db, asset_id) == PRO_RATA


def test_a_full_first_year_charges_the_whole_annuity_and_adds_no_tail_year(pp_db):
    asset_id = _laptop(pp_db, full_first_year=True)
    assert get_asset(pp_db, asset_id).full_first_year is True
    assert _charges(pp_db, asset_id) == FULL


def test_a_rate_runs_its_own_number_of_whole_years(pp_db):
    asset_id = add_asset(
        pp_db,
        label="Machine",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-12-15",
        acquisition_cost=D("1000.00"),
        useful_life_years=5,
        depreciation_rate=D("20"),
        full_first_year=True,
    )
    assert _charges(pp_db, asset_id) == [(year, D("200.00")) for year in range(2025, 2030)]


def test_the_books_charge_the_cost_once_and_the_balance_sheet_follows(pp_db):
    """What a full annuity booked by hand next to a pro rata register could not give: the
    profit and loss account then charged 1,466.30 for an asset of 1,200.00."""
    add_account(pp_db, "109", "Compte de l'exploitant", "equity")
    create_journal_entry(
        pp_db,
        "2025-09-01",
        "OD",
        "Laptop",
        [
            JournalEntryLine("240", D("1200.00"), D("0")),
            JournalEntryLine("109", D("0"), D("1200.00")),
        ],
    )
    _laptop(pp_db, full_first_year=True)

    charged, book_value = [], []
    for year in range(2025, 2029):
        pnl = profit_and_loss(pp_db, f"{year}-01-01", f"{year}-12-31")
        charged.append(sum((r.amount for r in pnl.rows if r.account_code == "6302"), D("0")))
        assets = balance_sheet(pp_db, f"{year}-12-31").assets
        book_value.append(sum((r.balance for r in assets if r.account_code == "240"), D("0")))
        failed = {str(check.name) for check in run_audit(pp_db, year).checks if not check.passed}
        assert not failed & {"Derived component symmetry", "Fixed-asset depreciation booked"}
    assert charged == [D("400.00"), D("400.00"), D("400.00"), D("0")]
    assert book_value == [D("800.00"), D("400.00"), D("0"), D("0")]


def test_a_disposal_year_still_counts_the_days_held(pp_db):
    asset_id = _laptop(pp_db, full_first_year=True)
    update_asset(pp_db, asset_id, disposal_date="2026-03-01")
    # 59 days of 2026 before the transfer: 400.00 × 59 / 365.
    assert _charges(pp_db, asset_id) == [(2025, D("400.00")), (2026, D("64.66"))]


def test_a_company_cannot_take_it(company_db):
    with pytest.raises(ValidationError, match="art. 196"):
        _laptop(company_db, full_first_year=True)
    asset_id = _laptop(company_db)
    with pytest.raises(ValidationError, match="art. 196"):
        update_asset(company_db, asset_id, full_first_year=True)
    assert _charges(company_db, asset_id) == PRO_RATA
    # Saying "pro rata" on a company's asset changes nothing and is no error.
    update_asset(company_db, asset_id, full_first_year=False)


def test_an_asset_with_no_first_year_here_cannot_take_it(pp_db):
    with pytest.raises(ValidationError, match="carried over"):
        _laptop(
            pp_db,
            full_first_year=True,
            prior_accumulated_depreciation=D("400.00"),
            prior_accumulated_through_year=2025,
        )
    with pytest.raises(ValidationError, match="does not depreciate"):
        _laptop(pp_db, full_first_year=True, is_depreciable=False)
    carried = _laptop(
        pp_db, prior_accumulated_depreciation=D("400.00"), prior_accumulated_through_year=2025
    )
    with pytest.raises(ValidationError, match="carried over"):
        update_asset(pp_db, carried, full_first_year=True)


def test_an_existing_asset_changes_while_its_year_is_open(pp_db):
    asset_id = _laptop(pp_db)
    update_asset(pp_db, asset_id, full_first_year=True)
    assert _charges(pp_db, asset_id) == FULL
    update_asset(pp_db, asset_id, full_first_year=False)
    assert _charges(pp_db, asset_id) == PRO_RATA
    with pytest.raises(ValidationError, match="true or false"):
        update_asset(pp_db, asset_id, full_first_year="yes")

    pp_db.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        " trial_balance_json, vat_snapshots_json) "
        "VALUES (2025, '2026-01-01T00:00:00', 'tester', '{}', '{}', '{}', '{}')"
    )
    pp_db.commit()
    with pytest.raises(YearClosedError):
        update_asset(pp_db, asset_id, full_first_year=True)
    assert _charges(pp_db, asset_id) == PRO_RATA


def test_the_books_stay_a_sole_proprietors_while_an_asset_takes_it(pp_db):
    asset_id = _laptop(pp_db, full_first_year=True)
    with pytest.raises(ValidationError, match="full first"):
        company.set_company(pp_db, {"legal_form": "SRL"}, username="setup")
    assert company.is_sole_proprietor(pp_db)
    update_asset(pp_db, asset_id, full_first_year=False)
    company.set_company(pp_db, {"legal_form": "SRL"}, username="setup")
    assert not company.is_sole_proprietor(pp_db)


def test_the_opening_table_reads_the_column(pp_db, tmp_path):
    header = (
        "label,asset_account,depreciation_account,accumulated_account,"
        "acquisition_date,acquisition_cost,useful_life_years,full_first_year"
    )
    table = tmp_path / "register.csv"
    table.write_text(
        "\n".join(
            [
                header,
                "Laptop,240,6302,2409,2025-09-01,1200.00,3,yes",
                "Desk,240,6302,2409,2025-09-01,1200.00,3,",
                "Chair,240,6302,2409,2025-09-01,1200.00,3,perhaps",
            ]
        ),
        encoding="utf-8",
    )
    result = import_register_csv(pp_db, table)
    assert result.inserted == 2
    assert len(result.warnings) == 1 and "full_first_year" in result.warnings[0]
    by_label = {
        row["label"]: bool(row["full_first_year"])
        for row in pp_db.execute("SELECT label, full_first_year FROM fixed_assets")
    }
    assert by_label == {"Laptop": True, "Desk": False}


def _workspace(tmp_path, monkeypatch) -> None:
    from komptine.workspace import workspace

    result = CliRunner().invoke(
        main,
        [
            "setup",
            "alpha",
            "--workspaces",
            str(tmp_path),
            "--company-name",
            "Jean Exemple",
            "--legal-form",
            "PP",
            "--enterprise-number",
            valid_vat(7)[2:],
        ],
    )
    assert result.exit_code == 0, result.output
    for key, value in workspace("alpha", tmp_path).environment().items():
        monkeypatch.setenv(key, value)


_ADD = [
    "fa",
    "add",
    "--label",
    "Laptop",
    "--asset-account",
    "240",
    "--depreciation-account",
    "6302",
    "--accumulated-account",
    "2409",
    "--acquisition-date",
    "2025-09-01",
    "--cost",
    "1200.00",
    "--life",
    "3",
]


def test_the_commands(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    runner = CliRunner()
    added = runner.invoke(main, [*_ADD, "--full-first-year"])
    assert added.exit_code == 0, added.output
    with closing(get_connection()) as conn:
        asset_id = conn.execute("SELECT id FROM fixed_assets").fetchone()["id"]
        assert _charges(conn, asset_id) == FULL
    shown = runner.invoke(main, ["fa", "show", str(asset_id)])
    assert "full annuity" in shown.output, shown.output

    changed = runner.invoke(main, ["fa", "set-first-year", str(asset_id), "pro-rata"])
    assert changed.exit_code == 0, changed.output
    assert "133.70" in changed.output
    with closing(get_connection()) as conn:
        assert _charges(conn, asset_id) == PRO_RATA
    shown = runner.invoke(main, ["fa", "show", str(asset_id)])
    assert "pro rata" in shown.output, shown.output

    back = runner.invoke(main, ["fa", "set-first-year", str(asset_id), "full"])
    assert back.exit_code == 0 and "400.00" in back.output, back.output


def test_the_api(tmp_path, monkeypatch):
    from komptine.api import create_app

    _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    body = {
        "label": "Laptop",
        "asset_account": "240",
        "depreciation_account": "6302",
        "accumulated_account": "2409",
        "acquisition_date": "2025-09-01",
        "acquisition_cost": "1200.00",
        "useful_life_years": 3,
        "full_first_year": True,
    }
    with TestClient(create_app(), base_url="http://localhost") as client:
        created = client.post("/fixed-assets", json=body)
        assert created.status_code == 201, created.text
        asset_id = created.json()["id"]
        one = client.get(f"/fixed-assets/{asset_id}").json()
        assert one["asset"]["full_first_year"] is True
        assert [row["year"] for row in one["schedule"]] == [2025, 2026, 2027]

        changed = client.patch(f"/fixed-assets/{asset_id}", json={"full_first_year": False})
        assert changed.status_code == 200, changed.text
        one = client.get(f"/fixed-assets/{asset_id}").json()
        assert one["asset"]["full_first_year"] is False
        assert [row["year"] for row in one["schedule"]] == [2025, 2026, 2027, 2028]

        guide = client.get("/guide").text
        assert guide.count("full_first_year") >= 3


def test_the_dashboard_form(tmp_path, monkeypatch):
    """The pending purchase of a sole proprietor is registered with the box ticked."""
    from komptine.api import create_app

    _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with closing(get_connection()) as conn:
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code) "
            "VALUES ('BE123', 'EUR', '550')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(bank_account, tx_date, booking_date, amount, counterparty_name, "
            "bank_ref, import_batch, account_code) "
            "VALUES ('BE123', '2025-09-01', '2025-09-01', '-1200.00', 'Alpha NV', "
            "'REF-LAPTOP', 'b1', '550')"
        )
        tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        create_journal_entry(
            conn,
            "2025-09-01",
            "FIN",
            "Laptop",
            [
                JournalEntryLine("240", D("1200.00"), D("0")),
                JournalEntryLine("550", D("0"), D("1200.00")),
            ],
            bank_transaction_id=tx_id,
        )
        conn.commit()
    with TestClient(create_app(), base_url="http://localhost") as client:
        page = client.get("/dashboard/fixed-assets", params={"year": "2025"})
        assert page.status_code == 200 and 'name="full_first_year"' in page.text
        posted = client.post(
            "/dashboard/fixed-assets/register",
            data={
                "bank_transaction_id": str(tx_id),
                "useful_life_years": "3",
                "full_first_year": "1",
            },
            follow_redirects=False,
        )
        assert posted.status_code == 303 and "error" not in posted.headers["location"]
    with closing(get_connection()) as conn:
        asset_id = conn.execute("SELECT id FROM fixed_assets").fetchone()["id"]
        assert _charges(conn, asset_id) == FULL
