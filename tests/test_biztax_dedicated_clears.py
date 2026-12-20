"""Dedicated decisions must be withdrawn with a trace and a filing guard."""

import json

import pytest

from komptine import biztax
from komptine.exceptions import KomptineError

CASES = [
    ("linked_companies", "clear_linked_companies"),
    ("sme_rate", "clear_sme_rate"),
    ("va_majoration", "clear_va_majoration"),
    ("enrolled_tax", "clear_enrolled_tax"),
    ("liberalites", "clear_liberalites"),
    ("car_benefit", "clear_car_benefit"),
    ("loss_deduction", "clear_loss_deduction_block"),
    ("opening_losses", "clear_opening_fiscal_losses"),
]


@pytest.mark.parametrize("section,clear_name", CASES)
def test_dedicated_clear_audits_and_requires_identity(db_conn, section, clear_name):
    payload = {"basis": "synthetic decision"}
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data) VALUES (?, ?, ?)",
        (2025, section, json.dumps(payload)),
    )
    clear = getattr(biztax, clear_name)
    for username, reason in [("", "reason"), ("user", " ")]:
        with pytest.raises((ValueError, KomptineError)):
            clear(db_conn, 2025, username=username, reason=reason)
        assert biztax.load_biztax_filing_data(db_conn, 2025, section) == payload
    with pytest.raises(KomptineError):
        biztax.delete_biztax_filing_data(db_conn, 2025, section, username="user", reason="reason")
    clear(db_conn, 2025, username="user", reason="reason")
    row = db_conn.execute(
        "SELECT username, changes FROM audit_log WHERE action = 'delete' "
        "AND entity_type = ? AND entity_id = ?",
        ("biztax_filing_data", f"2025/{section}"),
    ).fetchone()
    assert row["username"] == "user"
    assert json.loads(row["changes"]) == {
        "data": {"old": payload, "new": None},
        "reason": {"old": None, "new": "reason"},
    }
    clear(db_conn, 2025, username="user", reason="reason")
    assert (
        db_conn.execute("SELECT count(*) FROM audit_log WHERE action = 'delete'").fetchone()[0] == 1
    )


@pytest.mark.parametrize(
    "section,clear_name", [case for case in CASES if case[0] != "enrolled_tax"]
)
def test_dedicated_clear_refuses_filed_year(db_conn, section, clear_name):
    payload = {"basis": "synthetic decision"}
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data) VALUES (?, ?, ?)",
        (2025, section, json.dumps(payload)),
    )
    db_conn.execute(
        "INSERT INTO annual_filings (year, biztax_filed_at) VALUES (?, ?)", (2025, "2026-01-01")
    )
    with pytest.raises(KomptineError, match="filed"):
        getattr(biztax, clear_name)(db_conn, 2025, username="user", reason="reason")
    assert biztax.load_biztax_filing_data(db_conn, 2025, section) == payload


def test_enrolled_tax_clear_remains_available_after_filing(db_conn):
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data) VALUES (?, ?, ?)",
        (2025, "enrolled_tax", json.dumps({"basis": "assessment"})),
    )
    db_conn.execute(
        "INSERT INTO annual_filings (year, biztax_filed_at) VALUES (?, ?)", (2025, "2026-01-01")
    )
    biztax.clear_enrolled_tax(db_conn, 2025, username="user", reason="correction")
    assert biztax.load_biztax_filing_data(db_conn, 2025, "enrolled_tax") is None
    assert (
        db_conn.execute("SELECT count(*) FROM audit_log WHERE action = 'delete'").fetchone()[0] == 1
    )


@pytest.mark.parametrize("command", ["clear-car-benefit", "clear-linked"])
def test_cli_clear_with_blank_reason_prints_an_error(db_conn, monkeypatch, command):
    """A blank --reason is a usage error, not a traceback."""
    from click.testing import CliRunner

    from komptine import cli

    class _Unclosable:
        def __init__(self, conn):
            self._conn = conn

        def close(self):
            pass

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(cli, "_get_conn", lambda ctx: _Unclosable(db_conn))
    result = CliRunner().invoke(
        cli.main,
        ["biztax", command, "--year", "2025", "--reason", " ", "--username", "user"],
    )
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "reason" in result.output
