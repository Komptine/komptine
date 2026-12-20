"""Class 11 apport follows the PCMN (11 «Apport hors capital», CNC 2019/14):
110 disponible = 1100 + 1109, 111 indisponible = 1110 + 1119.

The SRL (app) rubrics 110 / 111 read those accounts, the NV (kap) sub-rubrics
pair them by nature (1100/10 = 1100 + 1110, 1109/19 = 1109 + 1119), and an
SRL's apport still on a capital account 10x reads as 110 but gates the export
of an unfiled year until the ledger says disponible or indisponible.
"""

from __future__ import annotations

import csv
from collections import namedtuple
from decimal import Decimal
from pathlib import Path

import pytest

from komptine.accounts import add_account
from komptine.bnb import (
    _BS_PASSIVA_PCMN,
    _BS_PASSIVA_PCMN_APP,
    _BS_PASSIVA_SUMS,
    _BS_PASSIVA_SUMS_APP,
    _aggregate_bs_rows,
    _under,
    bnb_identification_status,
    compute_annual_accounts,
    legacy_capital_apport,
    save_filing_data,
    write_xbrl,
)
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.test_bnb import _complete_director, _complete_identification, _seed_company_info

PCMN_CSV = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"

Row = namedtuple("Row", "account_code balance")


def _rows(balances: dict[str, str]) -> list[Row]:
    return [Row(code, Decimal(amount)) for code, amount in balances.items()]


def _je(conn, date, lines):
    return create_journal_entry(conn, date, "OD", "t", lines)


def _line(account, debit="0", credit="0"):
    return JournalEntryLine(account, Decimal(debit), Decimal(credit))


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def test_kap_sub_rubrics_count_each_leaf_once():
    passiva = _aggregate_bs_rows(
        _rows({"1100": "100", "1109": "20", "1110": "3", "1119": "0.40"}),
        _BS_PASSIVA_PCMN,
        _BS_PASSIVA_SUMS,
    )
    assert passiva["1100/10"] == Decimal("103")  # primes d'émission: 1100 + 1110
    assert passiva["1109/19"] == Decimal("20.40")  # autres: 1109 + 1119
    assert passiva["11"] == Decimal("123.40")
    # Read as ranges, 1109 and 1110 counted in both: 123 + 23.40 ≠ 123.40.
    assert passiva["1100/10"] + passiva["1109/19"] == passiva["11"]


def test_kap_six_digit_sub_accounts_follow_their_leaf():
    passiva = _aggregate_bs_rows(
        _rows({"110000": "500", "111900": "7"}), _BS_PASSIVA_PCMN, _BS_PASSIVA_SUMS
    )
    assert passiva["1100/10"] == Decimal("500")
    assert passiva["1109/19"] == Decimal("7")


def test_app_rubrics_split_by_availability_and_read_legacy_10x_as_disponible():
    passiva = _aggregate_bs_rows(
        _rows({"100": "15000", "1100": "100", "1109": "20", "1110": "3", "1119": "0.40"}),
        _BS_PASSIVA_PCMN_APP,
        _BS_PASSIVA_SUMS_APP,
    )
    assert passiva["110"] == Decimal("15120")
    assert passiva["111"] == Decimal("3.40")
    assert passiva["10/11"] == Decimal("15123.40")


def test_legacy_capital_apport_lists_non_zero_10x_balances():
    rows = [("100", "15000"), ("101", "-2000.00"), ("10", "0"), ("1109", "5")]
    assert legacy_capital_apport(rows) == {"100": Decimal("15000"), "101": Decimal("-2000.00")}


# ---------------------------------------------------------------------------
# Seeded chart
# ---------------------------------------------------------------------------


def _reading(code: str, pcmn_map: dict, rubrics: tuple[str, ...]) -> list[str]:
    return [r for r in rubrics if _under(code, pcmn_map[r])]


def test_seeded_chart_carries_the_pcmn_class_11():
    with open(PCMN_CSV, encoding="utf-8", newline="") as f:
        chart = {r["code"]: r for r in csv.DictReader(f) if r["code"].startswith("11")}
    assert {code: chart[code]["parent_code"] for code in chart} == {
        "11": "1",
        "110": "11",
        "1100": "110",
        "1109": "110",
        "111": "11",
        "1110": "111",
        "1119": "111",
    }
    assert {chart[code]["account_type"] for code in chart} == {"equity"}


@pytest.mark.parametrize(
    ("code", "app", "kap"),
    [
        ("1100", "110", "1100/10"),
        ("1109", "110", "1109/19"),
        ("1110", "111", "1100/10"),
        ("1119", "111", "1109/19"),
    ],
)
def test_each_seeded_leaf_lands_in_one_rubric_per_model(code, app, kap):
    assert _reading(code, _BS_PASSIVA_PCMN_APP, ("110", "111")) == [app]
    assert _reading(code, _BS_PASSIVA_PCMN, ("1100/10", "1109/19")) == [kap]


# ---------------------------------------------------------------------------
# compute_annual_accounts
# ---------------------------------------------------------------------------


@pytest.fixture
def srl_db(db_conn):
    """An SRL with the seeded apport accounts, the legacy capital account and a bank."""
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('legal_form', 'app')")
    for code, label in (
        ("100", "Capital souscrit"),
        ("1109", "Autres apports disponibles"),
        ("1119", "Autres apports indisponibles"),
    ):
        add_account(db_conn, code, label, "equity")
    add_account(db_conn, "550", "Banque", "asset")
    db_conn.commit()
    return db_conn


def _srl(conn, **kwargs):
    return compute_annual_accounts(
        conn, 2025, schema="micro", legal_form="app", fy_start="2024-06-01", **kwargs
    )


def test_srl_apport_on_1109_is_disponible(srl_db):
    _je(srl_db, "2025-01-01", [_line("550", debit="18600"), _line("1109", credit="18600")])
    data = _srl(srl_db)
    passiva = data["sections"]["3.2"]
    assert (passiva["110"], passiva["111"], passiva["10/11"]) == ("18600.00", "0.00", "18600.00")
    assert data["legacy_apport"] == {}


def test_srl_apport_on_1119_is_indisponible(srl_db):
    _je(srl_db, "2025-01-01", [_line("550", debit="18600"), _line("1119", credit="18600")])
    passiva = _srl(srl_db)["sections"]["3.2"]
    assert (passiva["110"], passiva["111"]) == ("0.00", "18600.00")


def test_srl_legacy_capital_apport_reads_as_110_and_is_reported(srl_db):
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    data = _srl(srl_db)
    assert data["sections"]["3.2"]["110"] == "15000.00"
    assert data["legacy_apport"] == {"100": "15000.00"}


def test_kap_capital_is_never_legacy_apport(db_conn):
    add_account(db_conn, "100", "Capital souscrit", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(db_conn, "2025-01-01", [_line("550", debit="61500"), _line("100", credit="61500")])
    data = compute_annual_accounts(db_conn, 2025, schema="micro", fy_start="2024-06-01")
    assert data["sections"]["3.2"]["100"] == "61500.00"
    assert data["legacy_apport"] == {}


def test_kap_11x_balance_outside_the_pcmn_leaves_is_warned(db_conn):
    add_account(db_conn, "1101", "Apport non appelé (-)", "equity")
    add_account(db_conn, "1109", "Autres apports disponibles", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(
        db_conn,
        "2025-01-01",
        [_line("550", debit="1500"), _line("1101", credit="1000"), _line("1109", credit="500")],
    )
    data = compute_annual_accounts(db_conn, 2025, schema="micro", fy_start="2024-06-01")
    passiva = data["sections"]["3.2"]
    assert (passiva["11"], passiva["1100/10"], passiva["1109/19"]) == ("1500.00", "0.00", "500.00")
    flagged = [w for w in data["warnings"] if "rubric 11 but in neither" in w]
    assert len(flagged) == 1
    assert flagged[0].startswith("Account 1101 (1000")


# ---------------------------------------------------------------------------
# Export gate
# ---------------------------------------------------------------------------


def _complete_filing_identity(conn):
    _seed_company_info(conn)
    save_filing_data(conn, 2025, "identification", _complete_identification())
    save_filing_data(conn, 2025, "2.1", {"directors": [_complete_director()]})


def _status(conn, **kwargs):
    return bnb_identification_status(conn, 2025, legal_form="app", fy_start="2024-06-01", **kwargs)


def test_readiness_names_the_legacy_apport_until_rebooked(srl_db):
    _complete_filing_identity(srl_db)
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    status = _status(srl_db)
    assert status.is_complete is False
    [entry] = [m for m in status.missing if m.startswith("apport:")]
    assert "100 = 15000.00" in entry
    assert "1109" in entry and "1119" in entry

    # Rebooked on the PCMN account the statutes name: the figure stays, the gap goes.
    _je(srl_db, "2025-12-31", [_line("100", debit="15000"), _line("1109", credit="15000")])
    assert _status(srl_db).is_complete is True
    assert _srl(srl_db)["sections"]["3.2"]["110"] == "15000.00"


def test_readiness_uses_the_callers_legacy_apport(srl_db):
    _complete_filing_identity(srl_db)
    status = _status(srl_db, passiva={}, legacy_apport={"100": "15000.00"})
    assert [m for m in status.missing if m.startswith("apport: 100 = 15000.00")]


def test_readiness_exempts_a_filed_year(srl_db):
    """A deposited year is what it is: regenerating it must stay possible."""
    _complete_filing_identity(srl_db)
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    srl_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, 'x', 'tester')"
    )
    assert _status(srl_db).is_complete is True


def test_xbrl_export_refuses_an_unfiled_legacy_apport_year(srl_db, tmp_path):
    _complete_filing_identity(srl_db)
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    data = _srl(srl_db)
    with pytest.raises(ValidationError, match="apport: 100 = 15000.00"):
        write_xbrl(data, tmp_path / "gate.xbrl", schema="micro", legal_form="app")
    assert not (tmp_path / "gate.xbrl").exists()

    _je(srl_db, "2025-12-31", [_line("100", debit="15000"), _line("1119", credit="15000")])
    data = _srl(srl_db)
    assert data["legacy_apport"] == {}
    assert data["sections"]["3.2"]["111"] == "15000.00"
    write_xbrl(data, tmp_path / "ok.xbrl", schema="micro", legal_form="app")
    assert (tmp_path / "ok.xbrl").exists()


def test_xbrl_export_of_a_filed_legacy_apport_year_is_not_gated(srl_db, tmp_path):
    _complete_filing_identity(srl_db)
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    srl_db.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, 'x', 'tester')"
    )
    data = _srl(srl_db)
    assert data["bnb_filed"] is True
    write_xbrl(data, tmp_path / "filed.xbrl", schema="micro", legal_form="app")
    assert (tmp_path / "filed.xbrl").exists()


# ---------------------------------------------------------------------------
# Review of 27/10: every 11x lands, one source, visible warnings, stale N-1
# ---------------------------------------------------------------------------


def test_app_every_other_11x_balance_lands_in_111():
    """The header 11, a pre-CSA «11 Primes d'émission», 112–119: read nowhere,
    they would drop out of 10/11 and the deposit would stop balancing."""
    passiva = _aggregate_bs_rows(
        _rows(
            {
                "11": "300",
                "1120": "200",
                "119": "100",
                "1100": "50",
                "1109": "1000",
                "1119": "400",
                "100": "25",
            }
        ),
        _BS_PASSIVA_PCMN_APP,
        _BS_PASSIVA_SUMS_APP,
    )
    assert passiva["110"] == Decimal("1075")
    assert passiva["111"] == Decimal("1000")
    assert passiva["10/11"] == Decimal("2075")


@pytest.mark.parametrize(("code", "rubric"), [("11", "111"), ("110", "110"), ("111", "111")])
def test_the_seeded_class_11_headers_land_in_one_srl_rubric(code, rubric):
    assert _reading(code, _BS_PASSIVA_PCMN_APP, ("110", "111")) == [rubric]


def test_srl_balance_outside_110_and_111_still_balances_the_deposit(srl_db):
    add_account(srl_db, "11", "Apport hors capital", "equity")
    add_account(srl_db, "112", "Primes d'émission (ancien plan)", "equity")
    _je(
        srl_db,
        "2025-01-01",
        [_line("550", debit="900"), _line("11", credit="400"), _line("112", credit="500")],
    )
    data = _srl(srl_db)
    passiva, assets = data["sections"]["3.2"], data["sections"]["3.1"]
    assert (passiva["110"], passiva["111"], passiva["10/11"]) == ("0.00", "900.00", "900.00")
    assert passiva["10/49"] == assets["20/58"] == "900.00"
    assert not [w for w in data["warnings"] if "no BNB rubric mapping" in w]


def test_readiness_and_export_read_the_apport_from_the_same_books(srl_db, tmp_path):
    """A sanctioned correction 100 → 1109 in a closed year moves the ledger, not
    the snapshot: the readiness check and the export must agree on it."""
    from komptine.year_close import close_year, post_closed_year_correction

    _complete_filing_identity(srl_db)
    _je(srl_db, "2025-01-01", [_line("550", debit="15000"), _line("100", credit="15000")])
    srl_db.commit()
    close_year(srl_db, 2025, closed_by="Jean Exemple", force_warnings=True)

    assert [m for m in _status(srl_db).missing if m.startswith("apport: 100")]
    with pytest.raises(ValidationError, match="apport: 100"):
        write_xbrl(_srl(srl_db), tmp_path / "gate.xbrl", schema="micro", legal_form="app")

    post_closed_year_correction(
        srl_db,
        [
            {
                "entry_date": "2025-12-31",
                "description": "Apport disponible selon les statuts",
                "lines": [
                    {"account_code": "100", "debit": "15000"},
                    {"account_code": "1109", "credit": "15000"},
                ],
            }
        ],
        created_by="Jean Exemple",
    )
    assert not [m for m in _status(srl_db).missing if m.startswith("apport:")]
    data = _srl(srl_db)
    assert data["legacy_apport"] == {}
    write_xbrl(data, tmp_path / "ok.xbrl", schema="micro", legal_form="app")
    assert (tmp_path / "ok.xbrl").exists()


@pytest.fixture
def nv_db(db_conn):
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('legal_form', 'kap')")
    add_account(db_conn, "100", "Capital souscrit", "equity")
    add_account(db_conn, "1101", "Apport non appelé (-)", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(
        db_conn,
        "2025-01-01",
        [_line("550", debit="62500"), _line("100", credit="61500"), _line("1101", credit="1000")],
    )
    db_conn.commit()
    return db_conn


def test_readiness_shows_the_class_11_warning_without_blocking(nv_db):
    _complete_filing_identity(nv_db)
    status = bnb_identification_status(nv_db, 2025, legal_form="kap", fy_start="2024-06-01")
    assert status.is_complete is True
    [warning] = status.warnings
    assert warning.startswith("Account 1101 (1000.00) is in rubric 11 but in neither")
    data = compute_annual_accounts(nv_db, 2025, schema="micro", fy_start="2024-06-01")
    assert warning in data["warnings"]


def test_cli_status_prints_the_readiness_warnings(nv_db, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    _complete_filing_identity(nv_db)

    class _Shared:
        """The test connection, which the command must not close."""

        def __getattr__(self, name):
            return getattr(nv_db, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: _Shared())
    result = CliRunner().invoke(
        main, ["bnb", "status", "--year", "2025", "--schema", "micro", "--fy-start", "2024-06-01"]
    )
    assert result.exit_code == 0, result.output
    assert "warning: Account 1101 (1000.00) is in rubric 11" in result.output


def test_the_export_page_and_the_api_show_the_readiness_warnings(nv_db, tmp_path, monkeypatch):
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.api import create_app

    db_file = tmp_path / "export.db"
    target = sqlite3.connect(str(db_file))
    nv_db.backup(target)
    target.close()

    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for target_module in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{target_module}.get_connection", _get_connection)
    with TestClient(create_app()) as client:
        status = client.get(
            "/bnb/status", params={"year": 2025, "schema": "micro", "fy_start": "2024-06-01"}
        ).json()
        assert status["warnings"][0].startswith("Account 1101 (1000.00)")
        page = client.get(
            "/dashboard/export", params={"year": 2025, "schema": "micro", "fy_start": "2024"}
        )
        assert page.status_code == 200
        assert 'id="bnb-readiness-warnings"' in page.text
        assert "Account 1101 (1000.00) is in rubric 11" in page.text


def _derived_2025_prior_override(conn, passiva: dict, **extra) -> None:
    save_filing_data(
        conn,
        2025,
        "prior_override",
        {"assets": {"20/58": "500.00"}, "passiva": passiva, "pnl": {}, **extra},
    )


@pytest.fixture
def srl_two_years(srl_db):
    """An SRL whose 2024 apport sits on 1100 (disponible), with 2025 open."""
    add_account(srl_db, "1100", "Primes d'émission disponibles", "equity")
    _je(srl_db, "2024-03-01", [_line("550", debit="500"), _line("1100", credit="500")])
    srl_db.commit()
    return srl_db


def test_a_prior_override_with_the_old_class_11_split_is_stale(srl_two_years):
    """A 2025 comparative derived with 2024's 1100 in 111 is stale: the books give 110."""
    old = {"110": "0.00", "111": "500.00", "10/11": "500.00", "10/49": "500.00"}
    _derived_2025_prior_override(srl_two_years, old)
    data = compute_annual_accounts(srl_two_years, 2025, schema="micro", legal_form="app")
    [stale] = [w for w in data["warnings"] if "class-11 split" in w]
    assert "110 0.00 → 500.00; 111 500.00 → 0.00" in stale
    assert "ensure_prior_override(conn, 2025, force=True)" in stale
    status = bnb_identification_status(srl_two_years, 2025, legal_form="app")
    assert stale in status.warnings


def test_a_re_derived_or_imported_prior_override_is_not_stale(srl_two_years):
    from komptine.bnb import ensure_prior_override

    old = {"110": "0.00", "111": "500.00", "10/11": "500.00", "10/49": "500.00"}
    # A deposit imported from its XBRL is the filed truth, whatever komptine reads now.
    _derived_2025_prior_override(srl_two_years, old, source_file="2024.xbrl")
    data = compute_annual_accounts(srl_two_years, 2025, schema="micro", legal_form="app")
    assert not [w for w in data["warnings"] if "STALE" in w]

    _derived_2025_prior_override(srl_two_years, old)
    ensure_prior_override(srl_two_years, 2025, schema="micro", legal_form="app", force=True)
    data = compute_annual_accounts(srl_two_years, 2025, schema="micro", legal_form="app")
    assert not [w for w in data["warnings"] if "STALE" in w]
    assert data["sections"]["3.2_prior"]["110"] == "500.00"


def test_an_nv_prior_override_counting_1109_twice_is_stale(db_conn):
    add_account(db_conn, "1109", "Autres apports disponibles", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    _je(db_conn, "2024-03-01", [_line("550", debit="300"), _line("1109", credit="300")])
    db_conn.commit()
    # The old ranges put 1109 in both 1100/10 and 1109/19.
    save_filing_data(
        db_conn,
        2025,
        "prior_override",
        {
            "assets": {},
            "passiva": {"11": "300.00", "1100/10": "300.00", "1109/19": "300.00"},
            "pnl": {},
        },
    )
    data = compute_annual_accounts(db_conn, 2025, schema="micro")
    [stale] = [w for w in data["warnings"] if "class-11 split" in w]
    assert "1100/10 300.00 → 0.00" in stale


def test_comparatives_of_a_year_before_komptines_books_are_never_stale(db_conn):
    """The books start on 1 January 2025; the 2024 comparatives came from the filing.

    Stored without a source file (entered by hand), they are not komptine's derivation:
    the 2024 books would give nothing, and re-deriving would wipe the share premium.
    """
    add_account(db_conn, "1100", "Primes d'émission", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [_line("550", debit="8000"), _line("1100", credit="8000")],
    )
    db_conn.commit()
    save_filing_data(
        db_conn,
        2025,
        "prior_override",
        {
            "assets": {"20/58": "8000.00"},
            "passiva": {"11": "8000.00", "1100/10": "8000.00"},
            "pnl": {},
        },
    )
    data = compute_annual_accounts(db_conn, 2025, schema="micro")
    assert not [w for w in data["warnings"] if "class-11 split" in w]


def test_a_filed_years_comparatives_are_never_stale(srl_two_years):
    """A deposited year keeps the comparatives it was filed with; re-deriving is refused."""
    old = {"110": "0.00", "111": "500.00", "10/11": "500.00", "10/49": "500.00"}
    _derived_2025_prior_override(srl_two_years, old)
    srl_two_years.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (2025, 'x', 'tester')"
    )
    data = compute_annual_accounts(srl_two_years, 2025, schema="micro", legal_form="app")
    assert not [w for w in data["warnings"] if "class-11 split" in w]
