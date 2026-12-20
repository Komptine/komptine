"""The year-end debt-maturity decision: a recorded human answer that
gates the BNB export and is asserted by a standing audit check."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.audit import _check_debt_maturity_reassessed, run_audit
from komptine.bnb import (
    DEBT_MATURITY_SECTION,
    bnb_identification_status,
    clear_debt_maturity,
    compute_annual_accounts,
    debt_maturity_status,
    debt_rubrics_at_year_end,
    load_debt_maturity,
    save_debt_maturity,
    save_filing_data,
    write_xbrl,
)
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.test_bnb import _complete_director, _complete_identification, _seed_company_info


def _je(conn, date, lines):
    return create_journal_entry(conn, date, "OD", "t", lines)


def _line(account, debit="0", credit="0"):
    return JournalEntryLine(account, Decimal(debit), Decimal(credit))


@pytest.fixture
def debt_db(db_conn):
    """An NV with €100.000 of capital, €50.000 in 179 and €4.600 of deposits in 488."""
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('legal_form', 'kap')")
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("179", "Dettes diverses à plus d'un an", "liability"),
        ("423", "Dettes à plus d'un an échéant dans l'année", "liability"),
        ("488", "Cautionnements reçus", "liability"),
        ("550", "Banque", "asset"),
    ):
        add_account(db_conn, code, label, kind)
    _je(db_conn, "2025-01-01", [_line("550", debit="100000"), _line("100", credit="100000")])
    _je(db_conn, "2025-03-01", [_line("550", debit="50000"), _line("179", credit="50000")])
    _je(db_conn, "2025-04-01", [_line("550", debit="4600"), _line("488", credit="4600")])
    db_conn.commit()
    return db_conn


def _record(conn, year=2025, **overrides):
    kwargs = dict(
        within_one_year="0",
        one_to_five_years="50000",
        over_five_years="0",
        current_accounts_reassessed=True,
        basis="Prêt de l'actionnaire sans échéance écrite; cautionnements à la sortie",
        username="tester",
    )
    kwargs.update(overrides)
    return save_debt_maturity(conn, year, **kwargs)


# ---------------------------------------------------------------------------
# Rubrics
# ---------------------------------------------------------------------------


def test_rubrics_read_the_live_balance_sheet(debt_db):
    rubrics = debt_rubrics_at_year_end(debt_db, 2025)
    assert rubrics["17"] == Decimal("50000.00")
    assert rubrics["42"] == Decimal("0")
    assert rubrics["42/48"] == Decimal("4600.00")


def test_rubrics_prefer_the_current_snapshot(debt_db):
    """A closed year is read from the frozen figures its accounts were filed on."""
    bs = {"liabilities_equity": [{"account_code": "179", "balance": "12345.00"}], "assets": []}
    debt_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2025, '2026-01-01', ?, '{}', '[]', '{}')",
        (json.dumps(bs),),
    )
    assert debt_rubrics_at_year_end(debt_db, 2025)["17"] == Decimal("12345.00")


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


def test_save_and_load_roundtrip_is_audited(debt_db):
    decision = _record(debt_db)
    loaded = load_debt_maturity(debt_db, 2025)
    assert loaded == decision
    assert loaded.one_to_five_years == Decimal("50000.00")
    assert loaded.recorded_by == "tester"
    assert loaded.recorded_at
    row = debt_db.execute(
        "SELECT action, entity_type, entity_id, changes FROM audit_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (row["action"], row["entity_type"], row["entity_id"]) == (
        "create",
        "bnb_filing_data",
        f"2025/{DEBT_MATURITY_SECTION}",
    )
    assert json.loads(row["changes"])["data"]["new"]["basis"].startswith("Prêt")


def test_second_write_is_an_update(debt_db):
    _record(debt_db)
    _record(debt_db, basis="Convention signée le 2025-03-01 : remboursable en 2030")
    actions = [
        r["action"]
        for r in debt_db.execute(
            "SELECT action FROM audit_log WHERE entity_type = 'bnb_filing_data' ORDER BY id"
        ).fetchall()
    ]
    assert actions == ["create", "update"]
    assert load_debt_maturity(debt_db, 2025).basis.startswith("Convention")


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"basis": "  "}, "requires a basis"),
        ({"username": ""}, "requires a username"),
        ({"current_accounts_reassessed": False}, "must be confirmed as reassessed"),
        ({"one_to_five_years": "-1"}, "cannot be negative"),
        ({"one_to_five_years": "abc"}, "is not an amount"),
    ],
)
def test_writer_refuses_incomplete_answers(debt_db, overrides, message):
    with pytest.raises(ValueError, match=message):
        _record(debt_db, **overrides)
    assert load_debt_maturity(debt_db, 2025) is None


def test_split_must_foot_to_rubric_17(debt_db):
    with pytest.raises(ValueError, match="must equal rubric 17"):
        _record(debt_db, one_to_five_years="40000", over_five_years="0")
    # 1–5 + > 5 = 17 is what matters, not how the two share it
    decision = _record(debt_db, one_to_five_years="20000", over_five_years="30000")
    assert decision.over_five_years == Decimal("30000.00")


def test_within_one_year_must_be_booked_on_42x(debt_db):
    """Saying 10.000 falls due within the year while it still sits in 179 is refused —
    the decision never patches the books."""
    with pytest.raises(ValueError, match="rubric 42"):
        _record(debt_db, within_one_year="10000")
    # after the 179 → 423 reclassification the same answer foots
    _je(debt_db, "2025-12-31", [_line("179", debit="10000"), _line("423", credit="10000")])
    decision = _record(debt_db, within_one_year="10000", one_to_five_years="40000")
    assert decision.within_one_year == Decimal("10000.00")
    assert debt_maturity_status(debt_db, 2025).missing == []


def test_generic_section_writer_refuses_the_section(debt_db):
    with pytest.raises(KomptineError, match="dedicated writer"):
        save_filing_data(debt_db, 2025, DEBT_MATURITY_SECTION, {"basis": "x"})


def test_clear_requires_reason_and_is_audited(debt_db):
    _record(debt_db)
    with pytest.raises(ValueError, match="reason"):
        clear_debt_maturity(debt_db, 2025, username="tester", reason=" ")
    clear_debt_maturity(debt_db, 2025, username="tester", reason="terms renegotiated, redo")
    assert load_debt_maturity(debt_db, 2025) is None
    row = debt_db.execute(
        "SELECT action, changes FROM audit_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row["action"] == "delete"
    assert json.loads(row["changes"])["reason"]["new"] == "terms renegotiated, redo"
    with pytest.raises(KomptineError, match="no debt_maturity decision"):
        clear_debt_maturity(debt_db, 2025, username="tester", reason="again")


def test_writer_is_filed_lock_exempt_but_footing_checked(debt_db):
    debt_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, 'x', 'tester')"
    )
    _record(debt_db)  # documents the deposited classification
    with pytest.raises(ValueError, match="must equal rubric 17"):
        _record(debt_db, one_to_five_years="1")


# ---------------------------------------------------------------------------
# Status + the export gate
# ---------------------------------------------------------------------------


def test_debt_free_year_needs_no_answer(db_conn):
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(db_conn, "2025-01-01", [_line("550", debit="1000"), _line("100", credit="1000")])
    status = debt_maturity_status(db_conn, 2025)
    assert status.required is False
    assert status.missing == []


def test_unanswered_year_with_debt_is_missing(debt_db):
    status = debt_maturity_status(debt_db, 2025)
    assert status.required is True
    assert status.decision is None
    assert len(status.missing) == 1
    assert "non réexaminée au 2025-12-31" in status.missing[0]
    assert "17 = 50000.00" in status.missing[0]


def test_books_moving_under_a_decision_is_reported(debt_db):
    _record(debt_db)
    _je(debt_db, "2025-12-30", [_line("550", debit="1000"), _line("179", credit="1000")])
    status = debt_maturity_status(debt_db, 2025)
    assert any("≠ rubrique 17 = 51000.00" in m for m in status.missing)


def test_debts_due_within_the_year_alone_need_an_answer(db_conn):
    """No long-term debt, only a deposit received: rubric 17 is empty, 42/48 is not,
    and the year still needs its reassessment."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "488", "Cautionnements reçus", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    _je(db_conn, "2025-01-01", [_line("550", debit="1000"), _line("100", credit="1000")])
    _je(db_conn, "2025-02-01", [_line("550", debit="300"), _line("488", credit="300")])
    status = debt_maturity_status(db_conn, 2025)
    assert (status.rubric_17, status.required) == (Decimal("0"), True)
    assert len(status.missing) == 1
    assert "42/48 = 300.00" in status.missing[0]


def test_a_reclassification_after_the_decision_is_reported(debt_db):
    """The decision said 10.000 falls due within the year; 1.000 more moved to 423
    since: rubric 42 does not match it any more."""
    _je(debt_db, "2025-12-31", [_line("179", debit="10000"), _line("423", credit="10000")])
    _record(debt_db, within_one_year="10000", one_to_five_years="40000")
    _je(debt_db, "2025-12-31", [_line("179", debit="1000"), _line("423", credit="1000")])
    status = debt_maturity_status(debt_db, 2025)
    assert any(
        "échéant dans l'année = 10000.00 ≠ rubrique 42 = 11000.00" in m for m in status.missing
    )


def test_abridged_debts_note_must_agree_with_the_decision(debt_db):
    _record(debt_db, one_to_five_years="20000", over_five_years="30000")
    save_filing_data(debt_db, 2025, "debts", {"8802": "50000"})  # all of it on 8912
    status = debt_maturity_status(debt_db, 2025, debts_note={"8802": "50000"})
    assert any("8912 = 50000.00 ≠ décision 1–5 ans = 20000.00" in m for m in status.missing)
    assert any("8913 = 0.00 ≠ décision > 5 ans = 30000.00" in m for m in status.missing)


def test_status_can_read_the_passiva_the_deposit_prints(debt_db):
    status = debt_maturity_status(
        debt_db, 2025, passiva={"17": "50000.00", "42": "0.00", "42/48": "4600.00"}
    )
    assert status.rubric_17 == Decimal("50000.00")
    assert status.required is True


def _complete_filing_identity(conn):
    _seed_company_info(conn)
    save_filing_data(conn, 2025, "identification", _complete_identification())
    save_filing_data(conn, 2025, "2.1", {"directors": [_complete_director()]})


def test_readiness_names_the_decision_until_recorded(debt_db):
    _complete_filing_identity(debt_db)
    status = bnb_identification_status(debt_db, 2025, fy_start="2024-06-01")
    assert status.is_complete is False
    assert [m for m in status.missing if m.startswith("debt_maturity")]
    _record(debt_db)
    assert bnb_identification_status(debt_db, 2025, fy_start="2024-06-01").is_complete is True


def test_readiness_exempts_a_filed_year(debt_db):
    """A deposited year is what it is: regenerating it must stay possible."""
    _complete_filing_identity(debt_db)
    debt_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, 'x', 'tester')"
    )
    assert bnb_identification_status(debt_db, 2025, fy_start="2024-06-01").is_complete is True


def test_xbrl_export_refuses_an_unanswered_year(debt_db, tmp_path):
    _complete_filing_identity(debt_db)
    data = compute_annual_accounts(debt_db, 2025, schema="micro", fy_start="2024-06-01")
    assert data["bnb_filed"] is False
    assert data["debt_maturity"]["required"] is True
    assert data["debt_maturity"]["decision"] is None
    with pytest.raises(ValidationError, match="debt_maturity"):
        write_xbrl(data, tmp_path / "gate.xbrl", schema="micro")
    assert not (tmp_path / "gate.xbrl").exists()

    _record(debt_db)
    data = compute_annual_accounts(debt_db, 2025, schema="micro", fy_start="2024-06-01")
    assert data["debt_maturity"]["missing"] == []
    write_xbrl(data, tmp_path / "ok.xbrl", schema="micro")
    root = ET.parse(tmp_path / "ok.xbrl").getroot()
    assert root is not None


def test_hand_built_data_without_the_status_is_not_gated(tmp_path):
    """Emission-mechanics tests build ``data`` by hand; only compute_annual_accounts
    carries the status, so its absence gates nothing."""
    from tests.test_bnb import TestWriteXbrlGuard

    data = TestWriteXbrlGuard()._complete_data()
    assert "debt_maturity" not in data
    write_xbrl(data, tmp_path / "plain.xbrl")
    assert (tmp_path / "plain.xbrl").exists()


# ---------------------------------------------------------------------------
# Audit check
# ---------------------------------------------------------------------------


def test_audit_passes_without_debt(db_conn):
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(db_conn, "2025-01-01", [_line("550", debit="1000"), _line("100", credit="1000")])
    assert _check_debt_maturity_reassessed(db_conn).passed


def test_audit_warns_and_names_the_unanswered_year(debt_db):
    check = _check_debt_maturity_reassessed(debt_db)
    assert check.passed is False
    assert check.severity == "warning"
    assert check.years == ["2025"]
    assert "2025: 17 = 50000.00" in check.details
    assert "no recorded decision" in check.details


def test_audit_passes_once_recorded_and_errors_when_it_stops_footing(debt_db):
    _record(debt_db)
    assert _check_debt_maturity_reassessed(debt_db).passed
    _je(debt_db, "2025-12-30", [_line("550", debit="1000"), _line("179", credit="1000")])
    check = _check_debt_maturity_reassessed(debt_db)
    assert check.passed is False
    assert check.severity == "error"
    assert "≠ rubrique 17 = 51000.00" in check.details


def test_audit_reads_a_closed_year_from_its_snapshot(debt_db):
    bs = {"liabilities_equity": [{"account_code": "100", "balance": "100.00"}], "assets": []}
    debt_db.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2025, '2026-01-01', ?, '{}', '[]', '{}')",
        (json.dumps(bs),),
    )
    # the frozen deposit carries no debt, so nothing is owed for 2025
    assert _check_debt_maturity_reassessed(debt_db).passed


def test_audit_is_part_of_run_audit(debt_db):
    names = {c.name for c in run_audit(debt_db).checks}
    assert "Debt maturity reassessed (rubrics 17 / 42 / 42-48)" in names


# ---------------------------------------------------------------------------
# REST + dashboard round trips
# ---------------------------------------------------------------------------


def _local_get_connection(db_file):
    import sqlite3

    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


@pytest.fixture
def web(tmp_path, monkeypatch):
    """A TestClient over an on-disk DB carrying the debt_db ledger, auth disabled."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from tests.dbtemplate import apply_schema

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    db_file = tmp_path / "debt.db"
    fake = _local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)
    conn = fake()
    apply_schema(conn)
    conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('legal_form', 'kap')")
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("179", "Dettes diverses à plus d'un an", "liability"),
        ("550", "Banque", "asset"),
    ):
        add_account(conn, code, label, kind)
    _je(conn, "2025-01-01", [_line("550", debit="100000"), _line("100", credit="100000")])
    _je(conn, "2025-03-01", [_line("550", debit="50000"), _line("179", credit="50000")])
    conn.commit()
    conn.close()
    with TestClient(create_app()) as c:
        yield c


def test_api_status_put_and_clear(web):
    before = web.get("/bnb/debt-maturity", params={"year": 2025}).json()
    assert before["required"] is True and before["decision"] is None
    assert before["rubric_17"] == "50000.00"

    bad = web.put(
        "/bnb/debt-maturity",
        params={"year": 2025},
        json={
            "within_one_year": "0",
            "one_to_five_years": "1",
            "over_five_years": "0",
            "current_accounts_reassessed": True,
            "basis": "x",
        },
    )
    assert bad.status_code == 400
    assert "rubric 17" in bad.json()["detail"]

    ok = web.put(
        "/bnb/debt-maturity",
        params={"year": 2025},
        json={
            "within_one_year": "0",
            "one_to_five_years": "50000",
            "over_five_years": "0",
            "current_accounts_reassessed": True,
            "basis": "Prêt actionnaire, pas d'échéance écrite",
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["missing"] == []
    assert ok.json()["decision"]["recorded_by"] == "system"

    readiness = web.get("/bnb/status", params={"year": 2025, "schema": "micro"}).json()
    assert not [m for m in readiness["missing"] if m.startswith("debt_maturity")]

    cleared = web.put(
        "/bnb/debt-maturity", params={"year": 2025}, json={"clear": True, "reason": "redo"}
    )
    assert cleared.status_code == 200
    assert cleared.json()["decision"] is None
    assert (
        web.put("/bnb/debt-maturity", params={"year": 2025}, json={"clear": True}).status_code
        == 400
    )


def test_dashboard_export_page_offers_and_records_the_decision(web):
    page = web.get("/dashboard/export", params={"year": 2025, "schema": "micro"})
    assert page.status_code == 200
    assert "Debt maturities" in page.text
    assert "debt maturity not reassessed at 2025-12-31" in page.text
    assert 'action="/dashboard/export/debt-maturity"' in page.text

    refused = web.post(
        "/dashboard/export/debt-maturity",
        data={
            "year": "2025",
            "schema": "micro",
            "within_one_year": "0",
            "one_to_five_years": "50000",
            "over_five_years": "0",
            "basis": "no terms",
        },
        follow_redirects=False,
    )
    assert refused.status_code == 400  # the reassessment box was not ticked

    saved = web.post(
        "/dashboard/export/debt-maturity",
        data={
            "year": "2025",
            "schema": "micro",
            "within_one_year": "0",
            "one_to_five_years": "50000",
            "over_five_years": "0",
            "current_accounts_reassessed": "on",
            "basis": "Prêt actionnaire, pas d'échéance écrite",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = web.get("/dashboard/export", params={"year": 2025, "schema": "micro"})
    assert "non réexaminée" not in page.text
    assert "Prêt actionnaire" in page.text

    cleared = web.post(
        "/dashboard/export/debt-maturity/clear",
        data={"year": "2025", "schema": "micro", "reason": "redo"},
        follow_redirects=False,
    )
    assert cleared.status_code == 303
    assert web.get("/bnb/debt-maturity", params={"year": 2025}).json()["decision"] is None
