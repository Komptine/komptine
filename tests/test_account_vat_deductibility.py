"""Dated input VAT decisions for a purchase account, including mixed use."""

import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine import accounts, audit
from komptine.cli import main
from komptine.db import init_db, shipped_path
from komptine.exceptions import ValidationError


@pytest.fixture
def books(db_conn):
    accounts.add_account(db_conn, "612900", "Services", "expense")
    return db_conn


def _decide(conn, **changes):
    fields = {
        "account_code": "612900",
        "rate": Decimal("0.50"),
        "effective_from": "2026-04-01",
        "basis": "  Half business use  ",
        "username": "  agent  ",
    }
    return accounts.set_vat_deductibility(conn, **{**fields, **changes})


def _decisions(conn):
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT account_code, effective_from, rate, basis, username "
            "FROM account_vat_deductibility_periods ORDER BY account_code, effective_from"
        )
    ]


def test_account_policy_preserves_earlier_baseline_and_company_exclusion(books):
    from komptine.vat import load_vat_deductibility_overrides, resolve_vat_deductibility

    books.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate) VALUES ('612900','0.8')"
    )
    _decide(books)
    _decide(books, effective_from="2026-09-01", rate=Decimal("0"))
    overrides = load_vat_deductibility_overrides(books)
    assert resolve_vat_deductibility("612900", overrides, on_date="2026-03-31") == Decimal("0.8")
    assert resolve_vat_deductibility("612900", overrides, on_date="2026-04-01") == Decimal("0.5")
    assert resolve_vat_deductibility("612900", overrides, on_date="2026-09-01") == Decimal("0")
    assert resolve_vat_deductibility("6129001", overrides, on_date="2026-09-01") == Decimal("1")
    assert resolve_vat_deductibility(
        "612900", overrides, on_date="2026-04-01", company_deductible=False
    ) == Decimal("0")


def test_dated_decisions_keep_history_and_audit_each_revision(books):
    assert _decide(books) is True
    assert _decide(books, rate=Decimal("0.5"), username="reviewer") is False
    _decide(books, effective_from="2026-07-01", rate=Decimal("1"), basis="Business use")
    assert _decide(books, rate=Decimal("0.60"), basis="Usage log", username="reviewer") is True
    assert _decisions(books) == [
        ("612900", "2026-04-01", "0.60", "Usage log", "reviewer"),
        ("612900", "2026-07-01", "1", "Business use", "agent"),
    ]
    latest, _, first = audit.get_audit_log(books, "account_vat_deductibility", "612900")
    assert (first["action"], first["username"]) == ("create", "agent")
    assert (latest["action"], latest["username"]) == ("update", "reviewer")
    assert latest["changes"]["effective_from"] == "2026-04-01"
    assert latest["changes"]["rate"] == {"old": "0.50", "new": "0.60"}
    assert latest["changes"]["basis"] == {"old": "Half business use", "new": "Usage log"}


@pytest.mark.parametrize(("code", "kind"), [("2400", "asset"), ("613190", "expense")])
def test_asset_and_prefix_capped_account_can_also_take_a_decision(books, code, kind):
    accounts.add_account(books, code, "Example", kind)
    _decide(books, account_code=code, rate=Decimal("0"))
    assert _decisions(books)[0][:3] == (code, "2026-04-01", "0")


@pytest.mark.parametrize(
    "changes",
    [
        {"account_code": "612999"},
        {"rate": Decimal("-0.01")},
        {"rate": Decimal("1.01")},
        {"rate": Decimal("NaN")},
        {"rate": Decimal("Infinity")},
        {"effective_from": "20260201"},
        {"effective_from": "2026-02-29"},
        {"basis": " "},
        {"username": " "},
    ],
)
def test_invalid_decision_leaves_nothing_in_books_or_audit(books, changes):
    with pytest.raises(ValidationError):
        _decide(books, **changes)
    assert _decisions(books) == []
    assert not audit.get_audit_log(books, "account_vat_deductibility", "612900")


def test_a_failed_audit_rolls_back_the_decision(books, monkeypatch):
    def fail(*args):
        raise RuntimeError("audit failed")

    monkeypatch.setattr(audit, "log_audit", fail)
    with pytest.raises(RuntimeError, match="audit failed"):
        _decide(books)
    assert _decisions(books) == []


def test_decision_leaves_callers_transaction_open(books):
    books.execute("BEGIN")
    assert _decide(books)
    assert _decisions(books)
    books.rollback()
    assert _decisions(books) == []
    assert not audit.get_audit_log(books, "account_vat_deductibility", "612900")


def test_a_filed_quarter_freezes_existing_and_new_decisions_through_its_last_day(books):
    _decide(books, effective_from="2026-01-01")
    books.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2026, 1, '2026-04-15', '{}'), ('quarter', 2026, 2, '', '{}')"
    )
    books.commit()
    for day in ("2026-01-01", "2026-03-31"):
        with pytest.raises(ValidationError, match="2026-03-31"):
            _decide(books, effective_from=day, rate=Decimal("1"))
    _decide(books, rate=Decimal("0.30"))
    assert [row[2] for row in _decisions(books)] == ["0.50", "0.30"]


def test_filed_year_blocks_backdating(books):
    books.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2025, '2026-05-01')")
    books.commit()
    with pytest.raises(ValidationError, match="2025-12-31"):
        _decide(books, effective_from="2025-12-31")
    _decide(books, effective_from="2026-01-01")


@pytest.mark.parametrize("grid", ["82", "83", "88"])
def test_later_invoice_cannot_reprice_a_filed_entry_or_asset(books, grid):
    from komptine.fixed_assets import add_asset
    from tests.test_vat_expansion import _book_purchase

    accounts.add_account(books, "550", "Bank", "asset")
    accounts.add_account(books, "240", "Furniture", "asset")
    asset = grid == "83"
    code = "240" if asset else "612900"
    tx, _ = _book_purchase(
        books,
        "invoice",
        "2026-05-01",
        Decimal("100"),
        Decimal("0" if grid == "88" else "21"),
        vat_rate="0" if grid == "88" else "0.21",
        grid_code=grid,
        target_acct=code,
        pay_date="2026-05-01" if asset else "2025-12-15",
    )
    if asset:
        add_asset(
            books,
            label="Furniture",
            asset_account=code,
            depreciation_account="6304",
            accumulated_account="2490",
            acquisition_date="2025-12-15",
            acquisition_cost=Decimal("121"),
            useful_life_years=5,
            bank_transaction_id=tx,
        )
    books.execute("INSERT INTO annual_filings (year, biztax_filed_at) VALUES (2025, '2026-06-01')")
    with pytest.raises(ValidationError, match="2025"):
        _decide(books, account_code=code)
    assert _decisions(books) == []
    # A decision already in effect at the invoice date fences off an earlier change.
    _decide(books, account_code=code, effective_from="2026-05-01", rate=Decimal("1"))
    _decide(books, account_code=code)


def test_booked_vat_write_off_protects_only_its_account_and_dates(books):
    from komptine.vat import post_vat_write_off
    from tests.test_vat_write_off import EXPIRY, TODAY, _accounts, _unknown_doc

    _accounts(books)
    _unknown_doc(books, "expired", vat="210.00")
    post_vat_write_off(books, EXPIRY, username="tester", basis="Expired", today=TODAY)
    with pytest.raises(ValidationError, match="write-off"):
        _decide(books, account_code="613", effective_from="2021-05-10")
    _decide(books, account_code="613", effective_from="2021-05-11")
    _decide(books, effective_from="2021-05-10")


def test_migration_and_cli_preserve_and_list_the_legacy_rate(tmp_path, monkeypatch):
    def connect():
        conn = sqlite3.connect(tmp_path / "example.db")
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    init_db(conn)
    accounts.add_account(conn, "612900", "Services", "expense")
    conn.execute("DROP TABLE account_vat_deductibility_periods")
    conn.execute(
        "INSERT INTO account_vat_deductibility (account_code, rate, note) "
        "VALUES ('612900', '0.75', 'Prior decision')"
    )
    migration = shipped_path("migrations", "504_account_vat_deductibility.sql").read_text("utf-8")
    conn.executescript(migration)
    conn.executescript(migration)
    conn.close()
    monkeypatch.setattr("komptine.cli.get_connection", connect)
    runner = CliRunner()
    cmd = ["accounts", "set-vat-deductibility", "612900", "0.50"]
    for flag, value in [
        ("--effective-from", "2026-04-01"),
        ("--username", "agent"),
        ("--basis", "Usage log"),
    ]:
        result = runner.invoke(main, cmd)
        assert result.exit_code != 0 and flag in result.output
        cmd += [flag, value]
    done = runner.invoke(main, cmd)
    assert done.exit_code == 0, done.output
    result = runner.invoke(main, ["accounts", "list-vat-deductibility"])
    assert result.exit_code == 0, result.output
    assert all(
        word in result.output
        for word in ("0.75", "Prior decision", "2026-04-01", "0.50", "Usage log", "agent")
    )
