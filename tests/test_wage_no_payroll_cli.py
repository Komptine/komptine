"""Tests for `komptine wage` — answering "did this company pay wages that year?".

The audit cannot derive the answer from the books, so this CLI is
how the answer gets recorded. See :mod:`komptine.year_close`.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.cli import main
from komptine.db import init_db
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.year_close import load_no_payroll_declaration


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    """File-backed SQLite DB, reachable through the CLI's get_connection."""
    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    init_db(seed)
    add_account(seed, "550", "Banque", "asset")
    add_account(seed, "62", "Rémunérations", "expense")
    create_journal_entry(
        seed,
        "2022-03-01",
        "FIN",
        "Bank: Exemple",
        [
            JournalEntryLine("62", Decimal("900"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("900")),
        ],
    )
    seed.commit()
    seed.close()

    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def test_declare_records_the_reason_and_the_amount(cli_db):
    result = CliRunner().invoke(
        main,
        [
            "wage",
            "no-payroll",
            "--year",
            "2022",
            "--reason",
            "Payments on 62 that are not wages; no staff",
            "--by",
            "tester",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "900" in result.output

    conn = cli_db()
    declaration = load_no_payroll_declaration(conn, 2022)
    conn.close()
    assert declaration["validated_by"] == "tester"
    assert declaration["amount"] == "900"
    assert "no staff" in declaration["explanation"]


def test_reason_is_mandatory(cli_db):
    result = CliRunner().invoke(main, ["wage", "no-payroll", "--year", "2022"])
    assert result.exit_code != 0
    assert "--reason" in result.output


def test_status_shows_unresolved_then_resolved(cli_db):
    runner = CliRunner()
    result = runner.invoke(main, ["wage", "status"])
    assert result.exit_code == 0, result.output
    assert "2022" in result.output
    assert "UNRESOLVED" in result.output

    runner.invoke(
        main,
        ["wage", "no-payroll", "--year", "2022", "--reason", "No staff", "--by", "tester"],
    )
    result = runner.invoke(main, ["wage", "status"])
    assert result.exit_code == 0, result.output
    assert "payroll-free per tester" in result.output
    assert "UNRESOLVED" not in result.output


def test_status_does_not_call_a_running_year_unresolved(cli_db):
    """The audit passes the current year as still running — status must agree."""
    import datetime

    from komptine.accounts import add_account

    conn = cli_db()
    if not conn.execute("SELECT 1 FROM accounts WHERE code = '550'").fetchone():
        add_account(conn, "550", "Banque", "asset")
    create_journal_entry(
        conn,
        f"{datetime.date.today().year}-03-01",
        "FIN",
        "Bank: Exemple",
        [
            JournalEntryLine("62", Decimal("712.40"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("712.40")),
        ],
    )
    conn.commit()
    conn.close()

    result = CliRunner().invoke(main, ["wage", "status"])
    assert result.exit_code == 0, result.output
    running = [ln for ln in result.output.splitlines() if str(datetime.date.today().year) in ln]
    assert len(running) == 1
    assert "still running" in running[0]
    assert "UNRESOLVED" not in running[0]


def test_clear_puts_the_year_back_in_question(cli_db):
    runner = CliRunner()
    runner.invoke(
        main,
        ["wage", "no-payroll", "--year", "2022", "--reason", "No staff", "--by", "tester"],
    )
    result = runner.invoke(main, ["wage", "clear-no-payroll", "--year", "2022"])
    assert result.exit_code == 0, result.output

    conn = cli_db()
    assert load_no_payroll_declaration(conn, 2022) is None
    conn.close()

    result = runner.invoke(main, ["wage", "status"])
    assert "UNRESOLVED" in result.output
