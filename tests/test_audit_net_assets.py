"""The net-assets alarm-bell audit check (art. 7:228 / 7:229 / 5:153 CSA)."""

from __future__ import annotations

import json
from dataclasses import asdict
from decimal import Decimal

from komptine.accounts import add_account
from komptine.audit import _check_net_assets_alarm, net_assets, run_audit
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet
from komptine.year_close import readiness_check


def _je(conn, date, lines):
    return create_journal_entry(conn, date, "OD", "t", lines)


def _line(account, debit="0", credit="0"):
    return JournalEntryLine(account, Decimal(debit), Decimal(credit))


def _setup(conn, legal_form, *, capital, loss_2025, formation="0"):
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('legal_form', ?)", (legal_form,)
    )
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("200", "Frais de constitution", "asset"),
        ("550", "Banque", "asset"),
        ("179", "Dettes diverses", "liability"),
        ("6110", "Entretien", "expense"),
    ):
        add_account(conn, code, label, kind)
    _je(conn, "2024-01-01", [_line("550", debit=capital), _line("100", credit=capital)])
    if Decimal(formation):
        _je(conn, "2024-01-02", [_line("200", debit=formation), _line("550", credit=formation)])
    _je(conn, "2025-03-01", [_line("550", debit=loss_2025), _line("179", credit=loss_2025)])
    _je(conn, "2025-06-01", [_line("6110", debit=loss_2025), _line("550", credit=loss_2025)])
    conn.commit()


def test_net_assets_are_equity_less_formation_costs(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="10000", formation="3000")
    bs = balance_sheet(db_conn, "2025-12-31")
    assert net_assets(
        [(r.account_code, r.balance) for r in bs.liabilities_equity],
        [(r.account_code, r.balance) for r in bs.assets],
    ) == Decimal("87000.00")


def test_nv_above_every_threshold_passes(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="10000")
    assert _check_net_assets_alarm(db_conn).passed


def test_nv_below_half_capital_names_the_year_and_the_article(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="60000")
    check = _check_net_assets_alarm(db_conn)
    assert not check.passed
    assert check.severity == "warning"
    assert check.years == ["2025"]
    assert "7:228 al. 1" in check.details
    assert "7:228 al. 4" not in check.details
    assert "7:229" in check.details  # 40.000 < 61.500


def test_nv_below_a_quarter(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="80000")
    assert "7:228 al. 4" in _check_net_assets_alarm(db_conn).details


def test_max_year_excludes_later_years(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="80000")
    assert _check_net_assets_alarm(db_conn, max_year=2024).passed


def test_srl_only_trips_on_negative_net_assets(db_conn):
    _setup(db_conn, "app", capital="1000", loss_2025="900")
    assert _check_net_assets_alarm(db_conn).passed
    _je(db_conn, "2025-07-01", [_line("6110", debit="200"), _line("179", credit="200")])
    db_conn.commit()
    check = _check_net_assets_alarm(db_conn)
    assert not check.passed and "5:153" in check.details


def test_unknown_legal_form_fails_loudly(db_conn):
    _setup(db_conn, "kap", capital="100000", loss_2025="10000")
    db_conn.execute("DELETE FROM company_info WHERE key = 'legal_form'")
    check = _check_net_assets_alarm(db_conn)
    assert not check.passed and "legal_form" in check.details


def test_it_runs_in_the_audit_but_never_gates_the_year_close(db_conn):
    """A company may trip it year after year: as a close gate it would only teach overriding."""
    _setup(db_conn, "kap", capital="100000", loss_2025="80000")
    assert any("7:228" in c.name for c in run_audit(db_conn).checks if not c.passed)
    result = readiness_check(db_conn, 2025)
    assert not any("7:228" in w["name"] for w in result["warnings"] + result["errors"])


def test_a_closed_year_is_read_from_its_snapshot(db_conn):
    """The snapshot holds the figures the accounts were filed on: a closed year's
    verdict comes from it, not from a recomputation (which also costs tens of
    seconds per year on the remote DB)."""
    _setup(db_conn, "kap", capital="100000", loss_2025="10000")
    assert _check_net_assets_alarm(db_conn).passed
    frozen = asdict(balance_sheet(db_conn, "2025-12-31"))
    frozen["liabilities_equity"].append(
        {"account_code": "141", "account_label": "Perte reportée", "balance": "-80000"}
    )
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (2025, 'now', ?, '{}', '[]', '[]')",
        (json.dumps(frozen, default=str),),
    )
    db_conn.commit()
    check = _check_net_assets_alarm(db_conn)
    assert not check.passed and check.years == ["2025"]
