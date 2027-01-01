"""A financial year closing on another date than 31 December (komptine.exercise)."""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
from decimal import Decimal

import pytest

import komptine.dashboard
from komptine.accounts import add_account
from komptine.company import load_company, set_company
from komptine.db import shipped_path
from komptine.exceptions import MissingRateError, ValidationError, YearClosedError
from komptine.exercise import CALENDAR, Closing, load_closing, parse_closing, require_calendar_year
from komptine.fixed_assets import (
    accumulated_depreciation,
    add_asset,
    depreciation_for_year,
    list_assets,
)
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet, profit_and_loss

JUNE = Closing(6)
D = Decimal


@pytest.fixture
def june_db(db_conn):
    """« Exemple SRL », closing on 30 June, with an opening and two exercises of entries."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("241", "Matériel", "asset"),
        ("2419", "Amortissements", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6100", "Loyer", "expense"),
        ("6302", "Dotations", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    set_company(db_conn, {"name": "Exemple SRL", "legal_form": "app"}, username="test")
    set_company(
        db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10 of the statutes"
    )
    db_conn.commit()
    return db_conn


def _book(conn, date, debit, credit, amount, journal="OD"):
    amount = D(amount)
    return create_journal_entry(
        conn,
        date,
        journal,
        f"{debit} / {credit}",
        [
            JournalEntryLine(account_code=debit, debit=amount, credit=D("0")),
            JournalEntryLine(account_code=credit, debit=D("0"), credit=amount),
        ],
    )


def _two_exercises(conn):
    _book(conn, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(conn, "2024-09-10", "550", "700", "5000")
    _book(conn, "2025-06-30", "6100", "550", "1000")  # last day of exercise 2025
    _book(conn, "2025-07-01", "6100", "550", "300")  # first day of exercise 2026
    _book(conn, "2026-02-15", "550", "700", "2000")


# --- the dates -----------------------------------------------------------------------------


def test_calendar_company_reads_dates_as_before():
    assert CALENDAR.bounds(2025) == ("2025-01-01", "2025-12-31")
    assert CALENDAR.year_of("2025-01-01") == CALENDAR.year_of("2025-12-31") == 2025
    assert CALENDAR.quarters_ending_in(2025) == [(2025, 1), (2025, 2), (2025, 3), (2025, 4)]
    assert CALENDAR.assessment_year(2025) == 2026
    assert CALENDAR.sql_year("d") == "CAST(SUBSTR(d, 1, 4) AS INTEGER)"


def test_june_exercise_is_named_after_the_year_it_closes_in():
    assert JUNE.bounds(2026) == ("2025-07-01", "2026-06-30")
    assert JUNE.year_of("2025-06-30") == 2025
    assert JUNE.year_of("2025-07-01") == JUNE.year_of("2026-06-30") == 2026
    assert JUNE.quarters_ending_in(2026) == [(2025, 3), (2025, 4), (2026, 1), (2026, 2)]
    assert JUNE.assessment_year(2026) == 2026
    assert list(JUNE.exercises_within("2025-07-01", "2026-06-29")) == []
    assert list(JUNE.exercises_within("2024-01-01", "2026-12-31")) == [2025, 2026]


@pytest.mark.parametrize("month", range(1, 13))
def test_exercises_follow_each_other_without_a_gap(month):
    """Leap years included: every day belongs to exactly one exercise, in Python and in SQL."""
    closing = Closing(month)
    conn = sqlite3.connect(":memory:")
    for year in range(2023, 2029):
        start, end = closing.bounds(year)
        assert closing.year_of(start) == closing.year_of(end) == year
        after = datetime.date.fromisoformat(end) + datetime.timedelta(days=1)
        assert after.isoformat() == closing.start(year + 1)
        assert closing.days(year) in (365, 366)
        for date in (start, end):
            assert (
                conn.execute(f"SELECT {closing.sql_year(':d')}", {"d": date}).fetchone()[0] == year
            )


def test_the_months_are_numbered_from_the_first_of_the_exercise():
    assert [JUNE.month_of(f"2026-{m:02d}-01") for m in (7, 12, 1, 6)] == [1, 6, 7, 12]
    assert [CALENDAR.month_of(f"2026-{m:02d}-01") for m in (1, 7, 12)] == [1, 7, 12]


def test_february_closing_takes_the_leap_day():
    assert Closing(2).end(2024) == "2024-02-29"
    assert Closing(2).year_of("2024-02-29") == 2024
    assert parse_closing("02-29") == parse_closing("02-28") == Closing(2)
    assert Closing(2).month_day == "02-28"


@pytest.mark.parametrize("value", ["30-06", "06-29", "13-31", "6-30", "2026-06-30", "", "00-00"])
def test_a_closing_date_is_the_last_day_of_a_month(value):
    with pytest.raises(ValidationError):
        parse_closing(value)


# --- the setting ---------------------------------------------------------------------------


def test_setting_needs_a_basis_and_is_audited(db_conn):
    with pytest.raises(ValidationError, match="basis"):
        set_company(db_conn, {"financial_year_end": "06-30"}, username="test")
    assert load_closing(db_conn) == CALENDAR
    set_company(db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10")
    assert load_closing(db_conn) == JUNE
    assert load_company(db_conn)["financial_year_end"] == "06-30"
    logged = db_conn.execute(
        "SELECT changes FROM audit_log WHERE entity_id = 'financial_year_end'"
    ).fetchone()
    assert "art. 10" in logged["changes"] and "06-30" in logged["changes"]


def test_setting_is_refused_once_a_year_is_closed(june_db):
    june_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json,"
        " trial_balance_json, vat_snapshots_json, metadata_json)"
        " VALUES (2025, '2025-09-01', 'test', '{}', '{}', '[]', '[]', '{}')"
    )
    with pytest.raises(ValidationError, match="closed years"):
        set_company(june_db, {"financial_year_end": "12-31"}, username="test", basis="art. 10")
    # Writing the same date again changes nothing, so it is not refused.
    assert not set_company(
        june_db, {"financial_year_end": "06-30"}, username="test", basis="art. 10"
    )


def test_a_calendar_company_is_never_refused(db_conn):
    require_calendar_year(db_conn, "anything")


def _change_closing(conn, to="09-30"):
    set_company(conn, {"financial_year_end": to}, username="test", basis="new statutes")


def test_a_reopened_year_holds_the_closing_date(june_db):
    """Reopening keeps the snapshot, superseded: it still names an exercise by its number."""
    from komptine.year_close import reopen_year

    _two_exercises(june_db)
    _close_2025(june_db)
    reopen_year(june_db, 2025, reopened_by="test", reason="a late invoice")
    with pytest.raises(ValidationError, match="closed years"):
        _change_closing(june_db)


@pytest.mark.parametrize(
    ("held", "statement"),
    [
        (
            "answers about the wages of a year",
            "INSERT INTO wage_reconciliation_waivers"
            " (year, item_type, ref_id, amount, explanation, validated_by)"
            " VALUES (2025, 'no_payroll', '62', '900', 'no staff', 'test')",
        ),
        (
            "accepted differences with a closed year",
            "INSERT INTO integrity_waivers (year, section, account_or_grid, snapshot_value,"
            " computed_value, delta, waiver_type, reason, waived_by)"
            " VALUES (2025, 'bs', '550', '1', '2', '1', 'correction', 'why', 'test')",
        ),
        (
            "data for the 275F",
            "INSERT INTO form_275f_data (year, section_key, data)"
            " VALUES (2025, 'payment_natures', '{}')",
        ),
        (
            "a corporate tax write-off",
            "INSERT INTO tax_write_offs (year, aer_reference, enrolled_amount, computed_total,"
            " amount, entry_id, booked_year, basis, created_by)"
            " SELECT 2024, 'AER', '100', '90', '10', id, 2025, 'why', 'test'"
            " FROM journal_entries LIMIT 1",
        ),
    ],
    ids=["wages", "integrity", "275F", "tax write-off"],
)
def test_what_is_recorded_by_exercise_holds_the_closing_date(june_db, held, statement):
    _two_exercises(june_db)
    assert june_db.execute(statement).rowcount == 1
    with pytest.raises(ValidationError, match=held):
        _change_closing(june_db)


def test_a_whole_first_annuity_holds_the_closing_date(db_conn):
    """Whole in the second exercise under 31 December, it would fall in the first under 30 June."""
    from komptine.biztax import save_constitution_date

    for code, label, kind in (
        ("241", "Matériel", "asset"),
        ("2419", "Amortissements", "asset"),
        ("6302", "Dotations", "expense"),
    ):
        add_account(db_conn, code, label, kind)
    set_company(db_conn, {"name": "Jean Exemple", "legal_form": "pp"}, username="test")
    save_constitution_date(db_conn, "2025-09-15", basis="the KBO", username="test")
    _asset(db_conn, "2026-03-01", full_first_year=True)
    with pytest.raises(ValidationError, match="assets with a whole first annuity"):
        _change_closing(db_conn, "06-30")


# --- the figures ---------------------------------------------------------------------------


def test_result_and_balance_sheet_follow_the_exercise(june_db):
    _two_exercises(june_db)
    first = profit_and_loss(june_db, *JUNE.bounds(2025))
    second = profit_and_loss(june_db, *JUNE.bounds(2026))
    assert first.result_before_tax == D("4000")
    assert second.result_before_tax == D("1700")
    # The year's tax lands on the exercise that earned it, once.
    assert [t.year for t in first.tax_details] == [2025]
    assert [t.year for t in second.tax_details] == [2026]
    assert first.tax_details[0].taxable_base == D("4000.00")
    for end in ("2025-06-30", "2026-06-30", "2025-12-31"):
        bs = balance_sheet(june_db, end)
        assert bs.total_assets == bs.total_liabilities_equity


def test_loss_is_carried_from_one_exercise_to_the_next(june_db):
    _book(june_db, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(june_db, "2025-03-01", "6100", "550", "900")
    _book(june_db, "2025-07-01", "550", "700", "1500")
    second = profit_and_loss(june_db, *JUNE.bounds(2026)).tax_details[0]
    assert second.opening_fiscal_losses == D("900.00")
    assert second.taxable_base == D("600.00")


def _asset(conn, acquired, **more):
    return add_asset(
        conn,
        label="Machine",
        asset_account="241",
        depreciation_account="6302",
        accumulated_account="2419",
        acquisition_date=acquired,
        acquisition_cost=D("3650"),
        useful_life_years=5,
        **more,
    )


def test_depreciation_is_pro_rata_from_the_purchase_to_30_june(june_db):
    _asset(june_db, "2026-06-01")
    (asset,) = list_assets(june_db)
    assert depreciation_for_year(asset, 2025) == D("0")
    assert depreciation_for_year(asset, 2026) == D("60.00")  # 730 a year x 30 / 365 days
    assert depreciation_for_year(asset, 2027) == D("730.00")
    assert sum(depreciation_for_year(asset, y) for y in range(2026, 2033)) == D("3650.00")
    assert accumulated_depreciation(asset, 2027) == D("790.00")


def test_depreciation_moves_result_and_balance_sheet_together(june_db):
    _two_exercises(june_db)
    _asset(june_db, "2025-07-01")
    _book(june_db, "2025-07-01", "241", "550", "3650")
    assert profit_and_loss(june_db, *JUNE.bounds(2025)).result_before_tax == D("4000")
    assert profit_and_loss(june_db, *JUNE.bounds(2026)).result_before_tax == D("970")
    bs = balance_sheet(june_db, "2026-06-30")
    assert bs.total_assets == bs.total_liabilities_equity


# --- closing and its locks -----------------------------------------------------------------


def _close_2025(conn):
    from komptine.year_close import close_year

    close_year(conn, 2025, "test", force_warnings=True)


def test_closing_locks_the_exercise_and_not_the_calendar_year(june_db):
    from komptine.year_close import integrity_check

    _two_exercises(june_db)
    _close_2025(june_db)
    assert integrity_check(june_db, 2025)["diffs"] == []
    with pytest.raises(YearClosedError):
        _book(june_db, "2025-06-30", "6100", "550", "1")
    with pytest.raises(YearClosedError):
        _book(june_db, "2024-07-01", "6100", "550", "1")
    _book(june_db, "2025-07-01", "6100", "550", "1")
    _book(june_db, "2025-12-31", "6100", "550", "1")


def test_triggers_lock_the_exercise_under_raw_sql(june_db):
    """The database refuses by itself, on both sides of 30 June."""
    _two_exercises(june_db)
    _close_2025(june_db)
    insert = (
        "INSERT INTO journal_entries (entry_date, journal_code, description) VALUES (?, 'OD', 'x')"
    )
    for date in ("2024-07-01", "2024-12-31", "2025-06-30"):
        with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
            june_db.execute(insert, (date,))
    for date in ("2024-06-30", "2025-07-01"):
        june_db.execute(insert, (date,))
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        june_db.execute(
            "UPDATE journal_entries SET entry_date = '2025-06-30' WHERE entry_date = '2025-07-01'"
        )
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        june_db.execute("DELETE FROM journal_entries WHERE entry_date = '2025-06-30'")


def test_snapshot_keeps_the_four_quarters_of_the_exercise(june_db):
    import json

    _two_exercises(june_db)
    _close_2025(june_db)
    row = june_db.execute("SELECT vat_snapshots_json AS v FROM year_snapshots").fetchone()
    periods = [(v["year"], v["period"]) for v in json.loads(row["v"])]
    assert periods == [(2024, 3), (2024, 4), (2025, 1), (2025, 2)]


def test_audit_reads_the_exercise(june_db):
    from komptine.audit import run_audit

    _two_exercises(june_db)
    failed = [
        c.key for c in run_audit(june_db, 2025).checks if not c.passed and c.severity == "error"
    ]
    assert failed == []


def test_doctor_opens_on_the_exercise_that_is_over(june_db):
    from komptine.doctor import default_year, diagnose

    _two_exercises(june_db)
    today = datetime.date(2025, 8, 1)
    assert default_year(june_db, today) == 2025
    diagnosis = diagnose(june_db, 2026, today=today, linked_conn=None)
    assert {s.step: s.status for s in diagnosis.steps}["07"] == "not_yet"
    assert "2026" in str(diagnosis.steps[6].findings[0].message)


def test_an_exercise_that_is_over_asks_for_its_wage_redistribution(june_db, monkeypatch):
    """Closed on 30 June 2025, exercise 2025 is no longer running in the rest of 2025."""
    from click.testing import CliRunner

    from komptine.audit import _check_wage_redistribution
    from komptine.cli import main

    add_account(june_db, "62", "Rémunérations", "expense")
    _book(june_db, "2025-03-01", "62", "550", "900")
    _book(june_db, "2025-08-01", "62", "550", "300")
    last_day = _check_wage_redistribution(june_db, today=datetime.date(2025, 6, 30))
    assert last_day.passed and "2025: 900 still running" in str(last_day.details)
    over = _check_wage_redistribution(june_db, today=datetime.date(2025, 7, 1))
    assert not over.passed and "2025: 900" in str(over.details)
    assert "2026" not in str(over.details)  # the exercise that began on 1 July

    class September(datetime.date):
        @classmethod
        def today(cls):
            return cls(2025, 9, 1)

    monkeypatch.setattr(datetime, "date", September)
    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: june_db)
    result = CliRunner().invoke(main, ["wage", "status"])
    assert result.exit_code == 0, result.output
    ended, running = result.output.strip().splitlines()
    assert ended.startswith("2025") and "UNRESOLVED" in ended
    assert running.startswith("2026") and "still running" in running


def test_the_handover_covers_the_lost_vat_written_off_in_its_exercise(june_db):
    """Lost VAT is written off on 31 December of its expiry year, a calendar year: exercise
    2026 holds 31 December 2025, and the pool of 2026 belongs to exercise 2027."""
    from komptine.doctor import books_fingerprint

    _two_exercises(june_db)
    entry = june_db.execute("SELECT MIN(id) FROM journal_entries").fetchone()[0]

    def decisions(expiry_year):
        doc_id = f"lapsed-{expiry_year}"
        june_db.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
            " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
            " source_file) VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, '100', '21',"
            " '121', 'f.pdf')",
            (doc_id, doc_id, doc_id, f"{expiry_year - 3}-05-01"),
        )
        return (
            (
                "INSERT INTO lost_deduction_confirmations"
                " (document_id, expiry_year, basis, confirmed_by) VALUES (?, ?, 'b', 'test')",
                (doc_id, expiry_year),
            ),
            (
                "INSERT INTO lost_vat_rate_overrides (document_id, rate, basis, decided_by)"
                " VALUES (?, '0.5', 'b', 'test')",
                (doc_id,),
            ),
            (
                "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount,"
                " document_count, breakdown_json, entry_id, basis, created_by)"
                " VALUES (?, '21', '0', '21', 1, '[]', ?, 'b', 'test')",
                (expiry_year, entry),
            ),
        )

    for expiry_year, reopens in ((2026, False), (2025, True)):
        for statement, params in decisions(expiry_year):
            before = books_fingerprint(june_db, 2026, "09")
            june_db.execute(statement, params)
            changed = books_fingerprint(june_db, 2026, "09") != before
            assert changed is reopens, (expiry_year, statement)


# --- migration -----------------------------------------------------------------------------


def test_migration_gives_the_triggers_of_the_schema():
    """An older database gets, by migration 507, the triggers a new one is created with."""

    from komptine.db import get_memory_connection, init_db, migrate, shipped_path

    def triggers(conn):
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master"
            " WHERE type = 'trigger' AND name LIKE '%closed_year%'"
        )
        return {r["name"]: " ".join(r["sql"].replace("IF NOT EXISTS ", "").split()) for r in rows}

    fresh, older = get_memory_connection(), get_memory_connection()
    init_db(fresh)
    init_db(older)
    for name in triggers(older):
        older.execute(f"DROP TRIGGER {name}")
    older.execute("INSERT INTO _migrations (name) VALUES ('100_other.sql')")
    migrate(older, shipped_path("migrations"))
    assert triggers(older) == triggers(fresh) and len(triggers(fresh)) == 6


# --- the web pages and exports -------------------------------------------------------------


def _web(tmp_path, monkeypatch, closing_date):
    """A client over the same two exercises, for a company closing on ``closing_date``."""
    from fastapi.testclient import TestClient

    from komptine.accounts import seed_accounts
    from komptine.api import create_app
    from tests.test_dashboard import _make_local_get_connection, apply_schema

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    fake = _make_local_get_connection(tmp_path / f"web_{closing_date}.db")
    for module in ("db", "api", "dashboard"):
        monkeypatch.setattr(f"komptine.{module}.get_connection", fake)
    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, shipped_path("data", "pcmn_accounts.csv"))
    set_company(conn, {"name": "Exemple SRL", "legal_form": "app"}, username="test")
    if closing_date != "12-31":
        set_company(conn, {"financial_year_end": closing_date}, username="test", basis="art. 10")
    held = {r["code"] for r in conn.execute("SELECT code FROM accounts WHERE is_active = 1")}
    if "6100" not in held:
        add_account(conn, "6100", "Loyer", "expense")
    _two_exercises(conn)
    conn.commit()
    conn.close()
    return TestClient(create_app(), raise_server_exceptions=False)


def _pages():
    from komptine.dashboard import router

    pages = sorted(
        {r.path for r in router.routes if "GET" in (r.methods or ()) and "{" not in r.path}
    )
    assert len(pages) > 40, "the routes were not found: nothing would be tested"
    return pages


def test_every_page_works_for_a_june_closing_as_for_a_december_one(tmp_path, monkeypatch):
    def statuses(closing_date):
        client = _web(tmp_path, monkeypatch, closing_date)
        return {p: client.get(p, params={"year": 2026}, follow_redirects=False) for p in _pages()}

    june, december = statuses("06-30"), statuses("12-31")
    assert not {p for p in june if june[p].status_code != december[p].status_code}
    assert not {p for p, page in june.items() if "not supported yet" in page.text}


def test_pages_and_exports_carry_the_exercise_dates(tmp_path, monkeypatch):
    client = _web(tmp_path, monkeypatch, "06-30")
    page = client.get("/dashboard/balance-sheet", params={"year": 2026}).text
    assert "2026-06-30" in page and "2026-12-31" not in page
    page = client.get("/dashboard/pnl", params={"year": 2026}).text
    assert "from=2025-07-01&to=2026-06-30" in page.replace("&amp;", "&")
    page = client.get("/dashboard/export", params={"year": 2026}).text
    assert "/dashboard/export/annual-accounts.xbrl?year=2026" in page.replace("&amp;", "&")
    good = client.get("/export/pnl.xlsx", params={"from": "2025-07-01", "to": "2026-06-30"})
    assert good.status_code == 200
    calendar = client.get("/export/pnl.xlsx", params={"from": "2025-01-01", "to": "2025-12-31"})
    assert calendar.status_code == 400
    assert client.get("/export/balance-sheet.xlsx?date=2026-06-30").status_code == 200
    assert client.get("/export/balance-sheet.xlsx?date=2026-12-31").status_code == 400


def test_a_long_first_exercise_needs_a_31_december_closing(tmp_path, monkeypatch):
    route, body = "/company-info/pnl_year_groups", {"value": "[[2025, 2026]]"}
    june = _web(tmp_path, monkeypatch, "06-30")
    refused = june.put(route, json=body)
    assert refused.status_code == 400
    assert "not supported yet for a financial year closing on 06-30" in refused.json()["detail"]
    assert june.get(route).status_code == 404
    assert _web(tmp_path, monkeypatch, "12-31").put(route, json=body).status_code == 200


def test_cli_records_the_closing_date(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main
    from tests.test_dashboard import _make_local_get_connection, apply_schema

    fake = _make_local_get_connection(tmp_path / "cli.db")
    conn = fake()
    apply_schema(conn)
    conn.commit()
    conn.close()
    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: fake())
    args = ["company", "set", "--year-end", "06-30", "--username", "test"]
    refused = CliRunner().invoke(main, args)
    assert refused.exit_code == 1 and "basis" in refused.output
    done = CliRunner().invoke(main, [*args, "--basis", "art. 10 of the statutes"])
    assert done.exit_code == 0 and "financial_year_end: — → 06-30" in done.output


# --- the year end of an exercise closing on 30 June ---------------------------------------


@pytest.fixture
def june_trade(june_db):
    """« Exemple SRL » (30 June) with one customer, its rule, and sales in two exercises."""
    from komptine.matching import add_rule

    for code, label, kind in (
        ("400", "Clients", "asset"),
        ("409", "Réductions de valeur", "asset"),
        ("604", "Achats de marchandises", "expense"),
        ("703", "Services", "income"),
    ):
        add_account(june_db, code, label, kind)
    june_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    june_db.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'customer')")
    june_db.commit()
    add_rule(june_db, entity_id=1, account_code="703")
    june_db.commit()
    _book(june_db, "2024-07-01", "550", "100", "10000", journal="OUV")
    _book(june_db, "2024-09-10", "550", "700", "5000")
    return june_db


def _sale(conn, doc_id, day, gross, *, due=None):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'sale_invoice', 'Alpha NV', ?, ?, ?, ?, '0', ?, 'f.pdf', 1)",
        (doc_id, "hash-" + doc_id, doc_id.upper(), day, due, gross, gross),
    )
    conn.commit()


def _entry_dates(conn, entry_id):
    return conn.execute(
        "SELECT entry_date FROM journal_entries WHERE id = ?", (entry_id,)
    ).fetchone()["entry_date"]


def test_an_invoice_unpaid_on_30_june_is_booked_then_and_settled_in_the_next_exercise(
    june_trade,
):
    from komptine import open_items
    from komptine.matching import auto_book_bank_to_account

    _sale(june_trade, "s1", "2025-06-10", "1210.00")
    _sale(june_trade, "s2", "2025-12-10", "500.00")  # exercise 2026: not unpaid on 30 June
    assert open_items.closing_span(june_trade, 2026) == ("2025-07-01", "2026-06-30")
    assert [d.document_id for d in open_items.unpaid_at_closing(june_trade, 2025)] == ["s1"]

    result = open_items.book_unpaid(june_trade, 2025, username="test")
    ((_doc, entry),) = result.booked
    assert _entry_dates(june_trade, entry) == "2025-06-30"
    assert profit_and_loss(june_trade, *JUNE.bounds(2025)).result_before_tax == D("6210")

    june_trade.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', '2025-07-15', '2025-07-15', '1210.00', 'Alpha NV', 'R1', 'b', "
        "'550', 1)"
    )
    june_trade.commit()
    settled = auto_book_bank_to_account(june_trade, year=2026, username="test").settled
    assert [(s.document_id, s.account_code) for s in settled] == [("s1", "400")]
    # Paid in July, it stays in the exercise that sold it, once.
    assert profit_and_loss(june_trade, *JUNE.bounds(2026)).result_before_tax == D("0")
    assert open_items.inconsistencies(june_trade) == []


def test_booking_the_unpaid_invoices_checks_the_exercise_not_the_calendar_year(june_trade):
    from komptine import open_items

    _close_2025(june_trade)  # exercise 2025: to 30 June 2025
    _sale(june_trade, "s1", "2026-03-10", "800.00")
    # Exercise 2026 starts in calendar 2025, which holds the closed exercise's last months.
    result = open_items.book_unpaid(june_trade, 2026, username="test")
    assert [_entry_dates(june_trade, e) for _d, e in result.booked] == ["2026-06-30"]
    with pytest.raises(YearClosedError):
        open_items.book_unpaid(june_trade, 2025, username="test")


def test_the_stock_is_booked_on_30_june(june_trade):
    from komptine import year_end

    _book(june_trade, "2025-03-01", "604", "550", "2000")
    assert year_end.stock_question_due(june_trade, 2025)
    answer = year_end.set_stock(
        june_trade, 2025, counts={"goods": D("700")}, basis="count of 30 June", username="test"
    )
    assert _entry_dates(june_trade, answer.entry_id) == "2025-06-30"
    assert profit_and_loss(june_trade, *JUNE.bounds(2025)).result_before_tax == D("3700")


def test_a_taxed_write_down_starts_the_reserve_of_the_exercise_from_zero(june_trade):
    from komptine import open_items, year_end
    from komptine.biztax import compute_tax_return

    _sale(june_trade, "old", "2025-02-10", "3000.00", due="2025-03-10")
    open_items.book_unpaid(june_trade, 2025, username="test")
    assert [i.document_id for i in year_end.receivables_to_review(june_trade, 2025)] == ["old"]

    done = year_end.set_write_down(
        june_trade,
        "old",
        2025,
        amount=D("1000"),
        reason="no answer from the customer",
        tax_treatment="taxed",
        tax_basis="no event particular to this receivable",
        username="test",
    )
    assert _entry_dates(june_trade, done.entry_id) == "2025-06-30"
    fiscal = compute_tax_return(june_trade, 2025).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (
        D("0.00"),
        D("1000.00"),
    )
    assert fiscal.taxable_base == fiscal.pretax_result + D("1000.00")
    assert [w.document_id for w in year_end.write_downs_standing(june_trade, "2025-06-30")] == [
        "old"
    ]
    assert year_end.write_downs_standing(june_trade, "2025-06-29") == ()


def test_the_doctor_names_the_closing_date_of_the_exercise(june_trade):
    from komptine.doctor import _year_end_answers

    _book(june_trade, "2025-03-01", "604", "550", "2000")
    texts = " ".join(f.message for f in _year_end_answers(june_trade, 2025))
    assert "30 June 2025" in texts and "31 December" not in texts


def test_a_year_end_answer_holds_the_closing_date(june_trade):
    from komptine import year_end

    year_end.set_provisions(june_trade, 2025, items=None, basis="none pending", username="test")
    with pytest.raises(ValidationError, match="stock or provisions answered"):
        set_company(
            june_trade, {"financial_year_end": "12-31"}, username="test", basis="new statutes"
        )


# --- VAT decisions and locks beside a closing date of 30 June -----------------------------


def test_a_vat_rate_is_locked_through_the_closing_date_not_31_december(june_trade):
    """Exercise 2025 closed: a deduction rate may start on 1 July 2025, not before."""
    from komptine.accounts import set_vat_deductibility

    add_account(june_trade, "6154", "Abonnements", "expense")
    _close_2025(june_trade)

    def decide(day):
        set_vat_deductibility(
            june_trade, "6154", D("0.5"), effective_from=day, basis="half use", username="test"
        )

    with pytest.raises(ValidationError, match="locked through 2025-06-30"):
        decide("2025-06-30")
    decide("2025-07-01")


def test_a_document_is_in_a_locked_period_by_its_exercise(june_trade):
    from komptine.documents import _locked_period_check

    _close_2025(june_trade)
    is_locked = _locked_period_check(june_trade)
    assert is_locked("2025-06-30") and is_locked("2024-07-01")
    assert not is_locked("2025-07-01") and not is_locked("2024-06-30")


# --- the hold on locked years, and whole annuities ------------------------------------------


def _paid_sale(conn, doc_id, sold, paid):
    """A sale of 1,210.00 dated ``sold``, matched to its payment of ``paid``, not booked."""
    _sale(conn, doc_id, sold, "1210.00")
    tx = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES ('BE-TEST', ?, ?, '1210.00', 'Alpha NV', ?, 'b', '550', 1)",
        (paid, paid, "R-" + doc_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '1210.00')",
        (tx, doc_id),
    )
    conn.commit()
    return tx


def test_the_years_a_write_reaches_are_exercises(june_trade):
    from komptine.locked_years import years_read_through

    tx = _paid_sale(june_trade, "s1", "2025-06-10", "2025-08-01")
    entry = create_journal_entry(
        june_trade,
        "2025-08-01",
        "FIN",
        "Alpha NV",
        [
            JournalEntryLine(account_code="550", debit=D("1210"), credit=D("0")),
            JournalEntryLine(account_code="703", debit=D("0"), credit=D("1210")),
        ],
        bank_transaction_id=tx,
    )
    # One calendar year, two exercises.
    assert years_read_through(june_trade, entry_ids=[entry]) == {2025, 2026}
    assert years_read_through(june_trade, document_ids=["s1"]) == {2025, 2026}


def test_a_filed_exercise_answers_for_its_document_paid_in_the_next_one(june_trade):
    from komptine.journal import (
        _filed_years_its_documents_answer_for,
        _years_a_new_entry_reaches,
    )

    tx = _paid_sale(june_trade, "s1", "2025-06-10", "2025-08-01")
    june_trade.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2025, '2025-12-01', 'test')"
    )
    assert _filed_years_its_documents_answer_for(june_trade, "2025-08-01", tx) == {2025}
    # Paid before 30 June, the document is of the entry's own exercise.
    assert _filed_years_its_documents_answer_for(june_trade, "2025-06-20", tx) == frozenset()
    assert _years_a_new_entry_reaches(june_trade, "2025-08-01", None) == {2026}


def test_grid_83_leaves_out_the_documents_of_a_closed_exercise_only(june_trade):
    from komptine.fixed_assets import _outside_grid_83

    _close_2025(june_trade)
    before = _paid_sale(june_trade, "p1", "2025-06-10", "2025-06-20")
    after = _paid_sale(june_trade, "p2", "2025-07-10", "2025-07-20")
    for doc_id in ("p1", "p2"):
        june_trade.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, '21', '1000.00', '210.00', '82')",
            (doc_id,),
        )
    june_trade.commit()
    assert _outside_grid_83(june_trade, before).lines == []
    assert [line[0] for line in _outside_grid_83(june_trade, after).lines] == ["p2"]


def test_the_first_annuity_is_limited_in_the_exercise_the_activity_starts():
    from komptine.fixed_assets import starting_year_limits_first_annuity as limited

    assert limited("2025-09-15", "2026-03-01", JUNE)
    assert not limited("2025-07-15", "2026-03-01", JUNE)  # the first month is counted whole
    assert not limited("2025-03-01", "2025-09-01", JUNE)  # started an exercise earlier
    assert limited("2025-03-01", "2025-09-01", CALENDAR)
    assert not limited("2025-01-20", "2025-09-01", CALENDAR)
    assert not limited(None, "2025-09-01", CALENDAR)


# --- the deferrals and the advance payments of an exercise ----------------------------------


def _form_labels(page):
    """The labels of the four advance payments in the tax page's form."""
    return re.findall(r"<label>(VA[1-4] — [^<]+?)\s*<input", page)


def test_a_deferral_names_the_exercises_it_links(tmp_path, monkeypatch):
    """A premium paid in May 2026, half of it for the exercise starting on 1 July 2026."""
    from komptine.year_close import create_accrual

    client = _web(tmp_path, monkeypatch, "06-30")
    conn = komptine.dashboard.get_connection()
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    tx = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code) VALUES "
        "('BE-TEST', '2026-05-10', '2026-05-10', '-600.00', 'Alpha NV', 'R1', 'b', '550')"
    ).lastrowid
    create_journal_entry(
        conn,
        "2026-05-10",
        "FIN",
        "Alpha NV",
        [
            JournalEntryLine(account_code="6100", debit=D("600"), credit=D("0")),
            JournalEntryLine(account_code="550", debit=D("0"), credit=D("600")),
        ],
        bank_transaction_id=tx,
    )
    create_accrual(conn, tx, "forward", D("50"), username="test", reason="half is for next year")
    conn.commit()
    conn.close()

    # Both entries are dated 2026: 30 June and 1 July.
    paid = client.get("/dashboard/year-end", params={"year": 2026}).text
    assert "Deferred to 2027" in paid and "Received from" not in paid
    borne = client.get("/dashboard/year-end", params={"year": 2027}).text
    assert "Received from 2026" in borne and "Deferred to" not in borne


def test_the_advance_payments_follow_the_months_of_the_exercise():
    from komptine.biztax import va_deadline_labels, va_deadlines

    assert va_deadlines(CALENDAR, 2026) == ("2026-04-10", "2026-07-10", "2026-10-10", "2026-12-20")
    assert va_deadlines(JUNE, 2026) == ("2025-10-10", "2026-01-10", "2026-04-10", "2026-06-20")
    # One calendar year needs no year beside the date; an exercise over two says which.
    assert va_deadline_labels(CALENDAR, 2026) == (
        "10 avril",
        "10 juillet",
        "10 octobre",
        "20 décembre",
    )
    assert [label.render("en") for label in va_deadline_labels(JUNE, 2026)] == [
        "10 October 2025",
        "10 January 2026",
        "10 April 2026",
        "20 June 2026",
    ]


@pytest.mark.parametrize(
    ("closing_date", "labels"),
    [
        (
            "12-31",
            ["VA1 — 10 April", "VA2 — 10 July", "VA3 — 10 October", "VA4 — 20 December"],
        ),
        (
            "06-30",
            [
                "VA1 — 10 October 2025",
                "VA2 — 10 January 2026",
                "VA3 — 10 April 2026",
                "VA4 — 20 June 2026",
            ],
        ),
    ],
)
def test_the_tax_page_asks_the_advance_payments_by_their_dates(
    tmp_path, monkeypatch, closing_date, labels
):
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    client = _web(tmp_path, monkeypatch, closing_date)
    conn = komptine.dashboard.get_connection()
    save_va_majoration(conn, 2026, rate_pct="9", basis="published for the year")
    save_biztax_filing_data(conn, 2026, "X", {"va2": "150.00"})
    conn.commit()
    conn.close()
    page = client.get("/dashboard/biztax", params={"year": 2026}).text
    assert _form_labels(page) == labels
    assert 'name="va2" value="150.00"' in page
    # The same dates in the computation above the form.
    assert all(f"{label.replace(' — ', ' (')})" in page for label in labels)


# --- the annual accounts of an exercise -----------------------------------------------------

#: The dates of exercise 2026 and the one before it: closing on 30 June, and on 31 December.
_JUNE_DATES = ("2024-07-01", "2025-06-30", "2025-07-01", "2026-06-30")
_DECEMBER_DATES = ("2025-01-01", "2025-12-31", "2026-01-01", "2026-12-31")
#: The day of each exercise's sale.
_JUNE_SALES = ("2024-09-10", "2026-02-15")
_DECEMBER_SALES = ("2025-03-10", "2026-08-15")
#: The day of each exercise's trades in other currencies.
_JUNE_TRADES = ("2024-10-01", "2025-11-03")
_DECEMBER_TRADES = ("2025-04-01", "2026-05-03")


def _srl(conn, closing_date):
    """« Exemple SRL » with the shipped chart, two exercises of books and a machine.

    The books of a 31 December company are those of a 30 June one, each date moved to the
    same place in its exercise: whatever the closing date, the same figures must come out.
    """
    from komptine.accounts import seed_accounts

    june = closing_date == "06-30"
    seed_accounts(conn, shipped_path("data", "pcmn_accounts.csv"))
    held = {r["code"] for r in conn.execute("SELECT code FROM accounts")}
    for code, label, kind in (
        ("1119", "Apport indisponible", "equity"),
        ("231000", "Machines", "asset"),
        ("231900", "Amortissements sur machines", "asset"),
        ("550", "Banque", "asset"),
        ("6100", "Loyer", "expense"),
        ("6302", "Dotations", "expense"),
        ("700", "Ventes", "income"),
    ):
        if code not in held:
            add_account(conn, code, label, kind)
    settings = {"name": "Exemple SRL", "legal_form": "app", "vat_number": "BE0123456749"}
    set_company(conn, settings, username="test")
    if june:
        set_company(conn, {"financial_year_end": closing_date}, username="test", basis="art. 10")
    opening, last, first, _closing = _JUNE_DATES if june else _DECEMBER_DATES
    sale, next_sale = _JUNE_SALES if june else _DECEMBER_SALES
    _book(conn, opening, "550", "1119", "10000", journal="OUV")
    _book(conn, sale, "550", "700", "5000")
    _book(conn, last, "6100", "550", "1000")
    _book(conn, first, "6100", "550", "300")
    _book(conn, first, "231000", "550", "2000")
    _book(conn, next_sale, "550", "700", "4000")
    add_asset(conn, "Machine", "231000", "6302", "231900", first, "2000", useful_life_years=5)
    conn.commit()
    return conn


@pytest.fixture
def twins():
    """The same books in two companies, one closing on 30 June and one on 31 December."""
    from komptine.db import get_memory_connection, init_db

    conns = {}
    for closing_date in ("06-30", "12-31"):
        conns[closing_date] = get_memory_connection()
        init_db(conns[closing_date])
        _srl(conns[closing_date], closing_date)
    yield conns["06-30"], conns["12-31"]
    for conn in conns.values():
        conn.close()


def _as_december(text):
    """A document of the 30 June company, with the dates of the 31 December one."""
    dates = zip(
        _JUNE_DATES + _JUNE_SALES + _JUNE_TRADES,
        _DECEMBER_DATES + _DECEMBER_SALES + _DECEMBER_TRADES,
        strict=True,
    )
    for june, december in dates:
        text = text.replace(june, december)
    return text


@pytest.mark.parametrize("schema", ["micro", "abridged"])
def test_the_annual_accounts_are_those_of_the_exercise(twins, tmp_path, schema):
    from komptine.bnb import compute_annual_accounts, write_ixbrl, write_xbrl

    june, december = (
        compute_annual_accounts(conn, 2026, schema=schema, legal_form="app") for conn in twins
    )
    assert june["financial_year"] == {"from": "2025-07-01", "to": "2026-06-30"}
    assert june["prior_year"] == {"from": "2024-07-01", "to": "2025-06-30"}
    assert june["sections"]["4"]["70"] == "4000.00"
    assert june["sections"]["3.1_prior"]["20/58"] == "14000.00"
    assert june["sections"] == december["sections"]

    # The files differ by those four dates only: the facts, their contexts, the taxonomy.
    for suffix, write in (("xbrl", write_xbrl), ("html", write_ixbrl)):
        texts = []
        for name, data in (("june", june), ("december", december)):
            out = tmp_path / f"{name}.{suffix}"
            write(data, out, schema=schema, legal_form="app", allow_incomplete=True)
            texts.append(out.read_text(encoding="utf-8"))
        assert set(re.findall(r"\d{4}-\d\d-\d\d", texts[0])) >= set(_JUNE_DATES)
        assert _as_december(texts[0]) == texts[1]


def test_the_first_exercise_has_no_comparatives(twins):
    """Founded in November 2025: exercise 2026 is the first, and is declared from that day."""
    from komptine.biztax import save_constitution_date
    from komptine.bnb import compute_annual_accounts

    june, _december = twins
    june.execute("DELETE FROM journal_entry_lines")
    june.execute("DELETE FROM journal_entries")
    june.execute("DELETE FROM fixed_assets")
    save_constitution_date(june, "2025-11-03", username="test", basis="the deed")
    _book(june, "2025-11-03", "550", "1119", "10000")
    accounts = compute_annual_accounts(june, 2026, schema="micro", legal_form="app")
    assert accounts["first_fiscal_year"] is True and accounts["prior_year"] is None
    assert accounts["financial_year"] == {"from": "2025-11-03", "to": "2026-06-30"}


def test_an_apport_on_a_capital_account_is_told_at_the_closing_date(june_db):
    from komptine.bnb import bnb_identification_status

    _two_exercises(june_db)
    missing = bnb_identification_status(june_db, 2026, schema="micro", legal_form="app").missing
    assert [str(m) for m in missing if "100 = 10000.00" in str(m) and "2026-06-30" in str(m)]


def _deposit_of_2025(conn, folder, name):
    """Exercise 2025 as filed: the XBRL komptine writes of it."""
    from komptine.bnb import compute_annual_accounts, write_xbrl

    path = folder / f"{name}.xbrl"
    accounts = compute_annual_accounts(conn, 2025, schema="micro", legal_form="app")
    write_xbrl(accounts, path, schema="micro", legal_form="app", allow_incomplete=True)
    return path


def test_a_deposit_closing_on_30_june_gives_the_comparatives_and_the_opening(
    twins, db_conn, tmp_path
):
    """A company that starts with komptine on 1 July 2025, from its accountant's last deposit."""
    from komptine.bnb import compute_annual_accounts
    from komptine.bnb_import import (
        import_prior_comparatives,
        import_prior_xbrl,
        opening_draft,
        parse_cbso_xbrl,
    )

    june, december = twins
    filed = _deposit_of_2025(june, tmp_path, "june")
    settings = {"name": "Exemple SRL", "legal_form": "app", "vat_number": "BE0123456749"}
    set_company(db_conn, settings, username="test")
    set_company(db_conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10")
    result = import_prior_xbrl(db_conn, filed, username="test")
    assert (result.filed.year, result.comparatives_year) == (2025, 2026)
    assert opening_draft(parse_cbso_xbrl(filed)).opening_date == "2025-07-01"
    accounts = compute_annual_accounts(db_conn, 2026, schema="micro", legal_form="app")
    assert accounts["prior_year"] == {"from": "2024-07-01", "to": "2025-06-30"}
    assert accounts["sections"]["3.1_prior"]["20/58"] == "14000.00"

    # The same figures closed on 31 December are of other months: both imports refuse them.
    other = _deposit_of_2025(december, tmp_path, "december")
    for record in (
        lambda: import_prior_xbrl(db_conn, other, username="test", replace=True),
        lambda: import_prior_comparatives(
            db_conn, other, year=2026, source_name=other.name, username="test"
        ),
    ):
        with pytest.raises(ValidationError, match="closes on 2025-12-31.* closes on 2025-06-30"):
            record()


# --- the tax return's forms -----------------------------------------------------------------


def _pdf(path):
    from tests.test_biztax_pdf import _pdf_text

    return " ".join(_pdf_text(path).split())


def _recorded_rate(conn):
    """The art. 218 rate of exercise 2026, which the computation's PDF cannot do without."""
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    save_va_majoration(conn, 2026, rate_pct="9", basis="published for the year")
    save_biztax_filing_data(conn, 2026, "X", {"va1": "10.00", "va4": "40.00"})


def test_the_tax_computation_as_a_pdf_is_dated_by_the_exercise(twins, tmp_path):
    from komptine.biztax import save_constitution_date
    from komptine.biztax_pdf import write_biztax_pdf_file

    texts = []
    for name, conn in zip(("june", "december"), twins, strict=True):
        _recorded_rate(conn)
        write_biztax_pdf_file(conn, tmp_path / f"{name}.pdf", 2026)
        texts.append(_pdf(tmp_path / f"{name}.pdf"))
    june, december = texts
    # A closing before 31 December: the assessment year is the year it closes in.
    assert "Exercice d'imposition 2026 - exercice comptable du 01/07/2025 au 30/06/2026" in june
    assert "Exercice d'imposition 2027 - exercice comptable du 01/01/2026 au 31/12/2026" in december
    paid = ("10 octobre 2025", "10 janvier 2026", "10 avril 2026", "20 juin 2026")
    assert all(f"VA{q} - {date}" in june for q, date in enumerate(paid, start=1))
    paid = ("10 avril 2026", "10 juillet 2026", "10 octobre 2026", "20 décembre 2026")
    assert all(f"VA{q} - {date}" in december for q, date in enumerate(paid, start=1))
    # The figures are the same: the year's advance payments give the same majoration.
    assert _amounts(june) == _amounts(december)

    save_constitution_date(twins[0], "2025-11-03", username="test", basis="the deed")
    write_biztax_pdf_file(twins[0], tmp_path / "first.pdf", 2026)
    assert "exercice comptable du 03/11/2025 au 30/06/2026" in _pdf(tmp_path / "first.pdf")


def _amounts(text):
    return re.findall(r"-?[\d.]+,\d\d\b", text)


def test_the_investment_deduction_form_is_that_of_the_exercise(twins):
    from komptine.biztax import save_small_company
    from komptine.fixed_assets import set_deduction_category
    from komptine.form275u import compute_275u

    for conn in twins:
        (asset,) = list_assets(conn)
        set_deduction_category(conn, asset.id, "standard", username="test", reason="a machine")
        save_small_company(conn, 2026, applies=True, basis="no threshold exceeded")
    june, december = (compute_275u(conn, 2026) for conn in twins)
    assert (june.assessment_year, june.period_from, june.period_to) == (
        2026,
        "2025-07-01",
        "2026-06-30",
    )
    assert june.codes["8315"] == D("200.00") and june.emittable
    assert june.codes == december.codes


def test_an_exercise_closed_on_30_june_2025_declares_both_regimes(june_db):
    """Purchases of November 2024 (8 %) and March 2025 (the 10 % of the new regime)."""
    from komptine.form275u import compute_275u, recap_rows

    _two_exercises(june_db)
    for day in ("2024-11-04", "2025-03-01"):
        _asset(june_db, day, deduction_category="standard")
    form = compute_275u(june_db, 2025)
    assert form.assessment_year == 2025
    assert (form.codes["8310"], form.codes["8315"]) == (D("292.00"), D("365.00"))
    assert [(c.reformed, c.rate) for c in form.columns] == [(False, D("8")), (True, D("10"))]
    assert {line.code for line, _amount in recap_rows(form)} == set(form.codes)


def test_the_275f_declares_the_payments_of_the_exercise(twins, tmp_path):
    """EUR 100,000 to one beneficiary within twelve months, over two calendar years."""
    from komptine.form275f import compute_275f, mark_275f_filed, write_form275f_pdf_file

    conn, _december = twins
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    entity = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Alpha Ltd', 'supplier')"
    ).lastrowid
    conn.execute(
        "INSERT INTO form_275f_beneficiaries (entity_id, jurisdiction_code, address)"
        " VALUES (?, 'KY', '1 Example Street')",
        (entity,),
    )
    for ref, (day, amount, currency) in enumerate(
        (
            ("2025-06-30", "-99000.00", "EUR"),  # the exercise before
            ("2025-07-01", "-50000.00", "EUR"),
            ("2026-01-15", "-10000.00", "USD"),
            ("2026-06-30", "-41000.00", "EUR"),
            ("2026-07-01", "-99000.00", "EUR"),  # the exercise after
        )
    ):
        conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, currency,"
            " counterparty_name, bank_ref, import_batch, account_code, entity_id)"
            " VALUES ('BE-TEST', ?, ?, ?, ?, 'Alpha Ltd', ?, 'b', '550', ?)",
            (day, day, amount, currency, f"R{ref}", entity),
        )
    # No rate near the payment day: the closing date's is the fallback, not 31 December's.
    for day, rate in (("2026-06-30", "0.90"), ("2026-12-31", "0.10")):
        conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source)"
            " VALUES ('USD', 'EUR', ?, ?, 'test')",
            (day, rate),
        )
    form = compute_275f(conn, 2026)
    (line,) = form.declarable
    assert [p.tx_date for p in line.payments] == ["2025-07-01", "2026-01-15", "2026-06-30"]
    assert [p.fx_method for p in line.payments] == ["eur", "year_end", "eur"]
    assert form.total_declarable_eur == D("100000.00")
    out = tmp_path / "275f.pdf"
    write_form275f_pdf_file(conn, out, 2026)
    assert "EXERCICE D'IMPOSITION 2026 (Exercice comptable du 01/07/2025 au 30/06/2026)" in _pdf(
        out
    )
    mark_275f_filed(conn, 2026)


# --- the cars -------------------------------------------------------------------------------


def _car(conn):
    """60 g/km, ordered during the phase-out of the law of 25 November 2021: 90 % by the
    formula, then at most 75, 50 and 25 %. Its insurance is on 6141."""
    from komptine.vehicles import add_expense_account, add_vehicle

    add_account(conn, "6141", "Assurance voiture", "expense")
    car = add_vehicle(
        conn, description="Car", fuel_type="diesel", co2_gkm=60, acquisition_date="2024-07-01"
    )
    add_expense_account(conn, car, "6141")
    return car


def test_a_car_takes_the_rate_of_the_year_its_exercise_starts_in(june_db):
    """The 75 % is for a period that starts in 2025 at the earliest: closing on 30 June, 2026."""
    from komptine.vehicles import compute_vehicle_dna, vehicle_income_deductibility_overrides

    _car(june_db)
    rates = [
        vehicle_income_deductibility_overrides(june_db, year)["6141"] for year in range(2025, 2030)
    ]
    assert rates == [D("0.90"), D("0.75"), D("0.50"), D("0.25"), D("0")]
    for day, amount in (
        ("2025-06-30", "100"),
        ("2025-07-01", "400"),
        ("2026-06-30", "600"),
        ("2026-07-01", "100"),
    ):
        _book(june_db, day, "6141", "550", amount)
    costs = compute_vehicle_dna(june_db, 2026)
    assert (costs.total_expense, costs.total_non_deductible) == (D("1000.00"), D("250.00"))


def test_a_car_sold_is_settled_in_the_exercise_of_its_sale(june_db):
    """Kept for the exercise 2025 at 90 %, sold in the next one: the loss at that ratio."""
    from komptine.fixed_assets import set_disposal_proceeds, update_asset
    from komptine.reports import dna_report
    from komptine.vehicles import set_asset_vehicle, vehicle_disposals

    car = _car(june_db)
    asset = _asset(june_db, "2024-07-01")
    set_asset_vehicle(june_db, asset, car, username="test", reason="the car itself")
    update_asset(june_db, asset, disposal_date="2025-07-01")
    set_disposal_proceeds(june_db, asset, "1920", basis="the invoice", username="test")
    assert vehicle_disposals(june_db, 2025).computed == ()
    (sale,) = vehicle_disposals(june_db, 2026).computed
    assert (sale.booked_depreciation, sale.accepted_depreciation) == (D("730.00"), D("657.00"))
    assert (sale.result, sale.non_deductible_loss) == (D("-1000.00"), D("100.00"))
    (row,) = [r for r in dna_report(june_db, 2026).rows if r.asset_id == asset]
    assert row.non_deductible_amount == D("100.00")


def test_the_lost_vat_of_a_car_cost_takes_the_rate_of_its_exercise(june_db):
    """Two invoices of 2025, one time limit: March is in exercise 2025, September in 2026."""
    from komptine.vat import lost_vat_breakdown

    _car(june_db)
    for doc_id, day in (("march", "2025-03-01"), ("september", "2025-09-01")):
        june_db.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
            " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
            " source_file) VALUES (?, ?, 'purchase_invoice', 'Alpha NV', ?, ?, '100', '21',"
            " '121', 'f.pdf')",
            (doc_id, doc_id, doc_id, day),
        )
        june_db.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
            " vat_grid_code) VALUES (?, '21', '100', '21', '82')",
            (doc_id,),
        )
        june_db.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
            " VALUES (?, ?, '121', ?)",
            (_book(june_db, day, "6141", "550", "121"), doc_id, day),
        )
    pool = lost_vat_breakdown(june_db, today=datetime.date(2029, 2, 1))[2028]
    assert {d.document_id: d.rate for d in pool.documents} == {
        "march": D("0.9000"),
        "september": D("0.7500"),
    }


def test_the_register_and_its_page_show_the_rate_of_the_exercise(tmp_path, monkeypatch):
    client = _web(tmp_path, monkeypatch, "06-30")
    car = {
        "description": "Car",
        "fuel_type": "diesel",
        "co2_gkm": 60,
        "acquisition_date": "2024-07-01",
    }
    assert client.post("/vehicles", json=car).status_code == 201
    (shown,) = client.get("/vehicles", params={"year": 2026}).json()
    assert shown["deductibility_pct"] == "0.75"
    one = client.get(f"/vehicles/{shown['id']}", params={"year": 2026}).json()
    assert one["deductibility_pct"] == "0.75"
    page = client.get("/dashboard/vehicles", params={"year": 2026}).text
    assert re.search(r"75(\.0+)?\s*%", page) and not re.search(r"50(\.0+)?\s*%", page)


# --- the return: the fill sheet and the facts for the tax advice ----------------------------


def test_the_fill_sheet_is_that_of_the_exercise(twins):
    from komptine.biztax_fillsheet import compute_fill_sheet

    june, december = (compute_fill_sheet(conn, 2026).as_dict() for conn in twins)
    assert (june["assessment_year"], december["assessment_year"]) == (2026, 2027)
    assert (june["period_from"], june["period_to"]) == ("2025-07-01", "2026-06-30")
    del june["assessment_year"], december["assessment_year"]
    assert json.loads(_as_december(json.dumps(june))) == december
    amounts = {line["code"]: line["amount"] for s in june["sections"] for line in s["lines"]}
    # The bank (15 700) and the machine after a first annuity (1 600).
    assert amounts["1874"] == "17300,00" and amounts["1873"] == "4000,00"


def test_the_lost_vat_is_declared_in_the_exercise_of_31_december(june_db):
    """The pool of 2025 is booked on 31 December 2025, in the exercise that closes in 2026."""
    from komptine.biztax_fillsheet import compute_fill_sheet

    _two_exercises(june_db)
    add_account(june_db, "6404", "TVA forclose (DNA)", "expense")
    entry = _book(june_db, "2025-12-31", "6404", "550", "21")
    june_db.execute(
        "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount,"
        " document_count, breakdown_json, entry_id, basis, created_by)"
        " VALUES (2025, '21', '0', '21', 1, ?, ?, 'b', 'test')",
        ('[{"document_id": "restaurant", "dna": "21.00", "accounts": ["6130"]}]', entry),
    )
    assert compute_fill_sheet(june_db, 2026).line("1208").amount == D("21.00")


def test_the_tax_advice_reads_the_quarters_of_the_exercise(june_db):
    from komptine.tax_advice import tax_facts

    _two_exercises(june_db)
    for year, quarter in ((2025, 2), (2025, 3), (2025, 4), (2026, 1), (2026, 2), (2026, 3)):
        june_db.execute(
            "INSERT INTO vat_submissions (year, period, period_type, submission_date, grid_data)"
            " VALUES (?, ?, 'quarter', '2026-10-20', '{}')",
            (year, quarter),
        )
    facts = tax_facts(june_db, 2026, linked_conn=None)
    assert facts["exercise"]["from"] == "2025-07-01" and facts["exercise"]["to"] == "2026-06-30"
    assert facts["exercise"]["assessment_year"] == 2026
    assert facts["accounts"]["result_before_tax"] == "1700.00"
    assert [r["period"] for r in facts["vat_returns"]] == [
        "2025-Q3",
        "2025-Q4",
        "2026-Q1",
        "2026-Q2",
    ]
    assert not [b for b in facts["blockers"] if "cannot be computed" in b]


# --- the SAF-T file -------------------------------------------------------------------------


def test_the_saft_file_covers_the_exercise(twins, tmp_path):
    from komptine.saft import write_saft_xml

    texts = []
    for name, conn in zip(("june", "december"), twins, strict=True):
        write_saft_xml(conn, tmp_path / f"{name}.xml", 2026)
        texts.append((tmp_path / f"{name}.xml").read_text(encoding="utf-8"))
    june, december = texts
    assert "<SelectionStartDate>2025-07-01</SelectionStartDate>" in june
    assert "<SelectionEndDate>2026-06-30</SelectionEndDate>" in june
    assert "<Period>1</Period>" in june and "<Period>8</Period>" in june
    assert set(re.findall(r"<PeriodYear>(\d+)</PeriodYear>", june)) == {"2026"}
    assert _as_december(june) == december


# --- positions in other currencies ----------------------------------------------------------


def _trade(conn, date, *legs):
    """An entry of ``(account, amount, currency)`` legs, a debit positive."""
    lines = [
        JournalEntryLine(
            account_code=account,
            debit=max(D(amount), D("0")),
            credit=max(-D(amount), D("0")),
            original_currency=currency,
            original_amount=None if currency is None else abs(D(amount)),
        )
        for account, amount, currency in legs
    ]
    return create_journal_entry(conn, date, "OD", "trade", lines)


def _trades(conn):
    """1 000 dollars earned then 400 sold, 0.1 bitcoin bought then 0.04 sold."""
    from komptine.fx import set_rate
    from komptine.positions import create_closure, create_position

    closing = load_closing(conn)
    first, second = _DECEMBER_TRADES if closing.is_calendar else _JUNE_TRADES
    add_account(conn, "5511", "Banque en dollars", "asset")
    add_account(conn, "5110", "Crypto-actifs", "asset")
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('non_monetary_currencies', '[\"BTC\"]')"
    )
    for year, dollar, bitcoin in ((2025, "0.90", "80000"), (2026, "0.85", "50000")):
        set_rate(conn, "USD", "EUR", closing.end(year), D(dollar))
        set_rate(conn, "BTC", "EUR", closing.end(year), D(bitcoin))
    earned = _trade(conn, first, ("5511", "1000", "USD"), ("700", "-1000", "USD"))
    bought = _trade(conn, first, ("5110", "0.1", "BTC"), ("550", "-6000", None))
    dollars = create_position(
        conn, "5511", "USD", first, D("1000"), D("0.92"), "mark_to_market", journal_entry_id=earned
    )
    bitcoin = create_position(
        conn, "5110", "BTC", first, D("0.1"), D("60000"), "impairment_only", journal_entry_id=bought
    )
    changed = _trade(conn, second, ("550", "340", None), ("5511", "-400", "USD"))
    create_closure(conn, dollars, second, D("400"), journal_entry_id=changed)
    sold = _trade(conn, second, ("550", "3000", None), ("5110", "-0.04", "BTC"))
    create_closure(conn, bitcoin, second, D("0.04"), journal_entry_id=sold)
    conn.commit()
    return dollars, bitcoin


def test_a_position_is_valued_at_the_closing_date(twins, tmp_path):
    from komptine.biztax_fillsheet import compute_fill_sheet
    from komptine.fx import balance_by_currency, set_rate
    from komptine.positions import compute_all_position_values, position_yearly_pnl
    from komptine.saft import write_saft_xml

    def figures(conn):
        positions, closing = _trades(conn), load_closing(conn)
        # The rate of a day that closes no exercise counts nowhere.
        set_rate(conn, "USD", "EUR", "2025-09-30", D("0.10"))
        out = {}
        for year in (2025, 2026):
            start, end = closing.bounds(year)
            report, bs = profit_and_loss(conn, start, end), balance_sheet(conn, end)
            assert bs.total_assets == bs.total_liabilities_equity
            out[year] = (
                {r.account_code: r.amount for r in report.rows},
                {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity},
                compute_all_position_values(conn, end),
                balance_by_currency(conn, year),
            )
        out["yearly"] = [
            y for p in positions for y in position_yearly_pnl(conn, p) if y.year <= 2026
        ]
        out["sheet"] = {**compute_fill_sheet(conn, 2026).as_dict(), "assessment_year": None}
        write_saft_xml(conn, tmp_path / "saft.xml", 2026)
        out["saft"] = (tmp_path / "saft.xml").read_text(encoding="utf-8")
        return out

    june, december = (figures(conn) for conn in twins)
    result, balance, *_ = june[2026]
    # 1 000 dollars from 0.90 to 0.85, 400 of them sold at 0.85.
    assert balance["5511"] == D("510.00") and result["655"] == D("50.00")
    # 0.04 bitcoin of 2 400 sold for 3 000; 0.06 of 3 600 worth 3 000 at the closing date.
    assert balance["5110"] == D("3000.00")
    assert result["752"] == D("600.00") and result["651"] == D("600.00")
    for part in (2025, 2026, "yearly"):
        assert june[part] == december[part]
    assert json.loads(_as_december(json.dumps(june["sheet"]))) == december["sheet"]
    assert _as_december(june["saft"]) == december["saft"]


def test_a_closed_exercise_holds_its_positions_and_their_rates(june_db):
    from komptine.fx import set_rate
    from komptine.positions import all_position_carrying, create_position
    from komptine.year_close import integrity_check

    for code, label, kind in (
        ("651", "Réductions de valeur", "expense"),
        ("655", "Écarts de conversion", "expense"),
        ("752", "Plus-values", "income"),
        ("755", "Écarts de conversion", "income"),
    ):
        add_account(june_db, code, label, kind)
    _two_exercises(june_db)
    _trades(june_db)
    _close_2025(june_db)
    assert integrity_check(june_db, 2025)["diffs"] == []

    def open_position(date):
        return create_position(june_db, "5511", "USD", date, D("1"), D("0.9"), "mark_to_market")

    with pytest.raises(YearClosedError):
        open_position("2025-06-30")
    with pytest.raises(YearClosedError):
        set_rate(june_db, "USD", "EUR", "2025-06-30", D("0.95"))
    set_rate(june_db, "USD", "EUR", "2025-12-31", D("0.95"))
    open_position("2025-07-01")
    # A rate that is missing is asked for at the closing date.
    with pytest.raises(MissingRateError, match="EUR at 2027-06-30.*fx set USD EUR 2027-06-30"):
        all_position_carrying(june_db, "2026-09-01")


def test_the_yearly_rates_are_those_of_the_closing_date(june_db):
    from komptine.fx import list_rates, seed_known_year_end_rates, set_yearly_reporting_rates

    set_yearly_reporting_rates(june_db, 2026, D("1.25"))
    assert {(r.from_currency, r.rate_date, r.rate) for r in list_rates(june_db)} == {
        ("EUR", "2026-06-30", D("1.25")),
        ("USD", "2026-06-30", D("0.80")),
    }
    # komptine ships the rates of 31 December: none is one this company is valued at.
    with pytest.raises(ValidationError, match="31 December.*closing on 06-30.*fx set-yearly"):
        seed_known_year_end_rates(june_db)


def test_an_amount_in_dollars_is_read_at_the_rate_of_its_exercise(june_db):
    """Where a euro figure only informs: the allocation audit and the current account."""
    from komptine.fx import set_rate
    from komptine.matching import allocation_audit
    from komptine.reports import compte_courant_by_currency

    set_rate(june_db, "USD", "EUR", "2026-06-30", D("0.50"))
    june_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE-TEST', 'EUR', '550')"
    )
    june_db.execute(
        "INSERT INTO bank_transactions (id, tx_date, booking_date, bank_account, currency, amount,"
        " bank_ref, import_batch, account_code)"
        " VALUES (1, '2025-09-12', '2025-09-12', 'BE-TEST', 'EUR', '-1000', 'R1', 'test', '550')"
    )
    june_db.execute(
        "INSERT INTO documents (id, composite_hash, source_file, document_type, document_number,"
        " document_date, supplier_or_customer, amount_excl_vat, vat_amount, amount_incl_vat,"
        " currency) VALUES ('usd', 'h', 'f', 'purchase_invoice', 'F1', '2025-09-10', 'Alpha Inc',"
        " '1000', '0', '1000', 'USD')"
    )
    june_db.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount)"
        " VALUES (1, 'usd', '1000')"
    )
    (over,) = allocation_audit(june_db)["errors"]["doc_over_allocated"]
    assert over["amount"] == "500.00 (from USD 1000)"

    add_account(june_db, "416", "Compte courant", "asset")
    _trade(june_db, "2025-09-15", ("416", "100", "USD"), ("700", "-100", "USD"))
    (row,) = compte_courant_by_currency(june_db, "2026-06-30")
    assert row.eur_equivalent == D("50.00")


def test_the_position_pages_show_the_closing_date(tmp_path, monkeypatch):
    client = _web(tmp_path, monkeypatch, "06-30")
    conn = komptine.dashboard.get_connection()
    dollars, _bitcoin = _trades(conn)
    conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate)"
        " VALUES ('USD', 'EUR', '2026-12-31', '0.10')"
    )
    conn.commit()
    conn.close()
    page = client.get("/dashboard/positions", params={"year": 2026}).text
    assert "2026-06-30" in page and "510.00" in page
    assert client.get(f"/dashboard/position/{dollars}").status_code == 200
    valuation = client.get(f"/positions/{dollars}").json()["latest_valuation"]
    assert valuation["as_of_date"] == "2026-06-30" and valuation["market_eur"] == "510.00"
