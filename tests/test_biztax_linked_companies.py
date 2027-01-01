"""Code 1871 (société liée) and the consolidated size codes 1872–1874.

The 1871 answer is a recorded decision (art. 1:20 CSA turns on control and
consortium facts outside the ledger); once « linked », the fill sheet sums the
size figures with the linked company's own database — a simple sum, no
intragroup netting — and never falls back to standalone figures silently.
Also: ``company_info.constituted_before`` answering code 1496 without an exact
constitution date.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account
from komptine.biztax import (
    art218_exemption_window,
    clear_linked_companies,
    delete_biztax_filing_data,
    load_linked_companies,
    normalize_enterprise_number,
    save_biztax_filing_data,
    save_constituted_before,
    save_constitution_date,
    save_linked_companies,
)
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.db import get_memory_connection, init_db
from komptine.exceptions import KomptineError
from komptine.journal import JournalEntryLine, create_journal_entry
from tests.synthetic import fake_vat


def _dotted(vat: str) -> str:
    """``BE0123456789`` written ``0123.456.789``, the form the decision stores."""
    digits = vat.removeprefix("BE")
    return f"{digits[:4]}.{digits[4:7]}.{digits[7:]}"


# Two synthetic companies (tests/synthetic.py): the one filing, and the one linked to it.
ALPHA_VAT = fake_vat(1)
BETA_VAT = fake_vat(2)
ALPHA = _dotted(ALPHA_VAT)
BETA = _dotted(BETA_VAT)


def _je(conn, date, lines):
    return create_journal_entry(conn, date, "OD", "t", lines)


def _line(account, debit="0", credit="0"):
    return JournalEntryLine(account, Decimal(debit), Decimal(credit))


def _company(conn, name, vat, *, capital, sales, fte):
    conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', ?)", (name,))
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', ?)", (vat,)
    )
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("550", "Banque", "asset"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)
    _je(conn, "2025-01-01", [_line("550", debit=capital), _line("100", credit=capital)])
    _je(conn, "2025-06-01", [_line("550", debit=sales), _line("700", credit=sales)])
    if fte is not None:
        conn.execute(
            "INSERT INTO bnb_filing_data (year, section_key, data) VALUES (2025, 'social', ?)",
            (json.dumps({"1003": fte}),),
        )
    conn.commit()


@pytest.fixture
def alpha(db_conn):
    _company(db_conn, "Alpha NV", f"BE{ALPHA}", capital="2000", sales="300", fte="0.3")
    return db_conn


@pytest.fixture
def beta():
    conn = get_memory_connection()
    init_db(conn)
    _company(conn, "Beta SRL", f"BE{BETA}", capital="400", sales="80", fte="0.7")
    yield conn
    conn.close()


def _link(conn, *numbers, linked=True):
    return save_linked_companies(
        conn,
        2025,
        linked=linked,
        enterprise_numbers=list(numbers),
        basis="consortium (art. 1:19 CSA)",
        username="tester",
    )


def test_enterprise_number_normalisation():
    assert normalize_enterprise_number(BETA_VAT) == BETA
    assert normalize_enterprise_number(BETA[1:]) == BETA  # the 9-digit legacy form
    with pytest.raises(ValueError):
        normalize_enterprise_number("12345")


def test_no_decision_leaves_1871_to_answer_and_declares_the_company_alone(alpha):
    sheet = compute_fill_sheet(alpha, 2025)
    assert sheet.line("1871").answer is None
    assert sheet.line("1872").answer == "0,3"
    assert sheet.line("1873").amount == Decimal("300.00")
    assert sheet.line("1874").amount == Decimal("2300.00")
    assert any("1871" in note for note in sheet.notes)


def test_not_linked_answers_non_with_standalone_figures(alpha):
    _link(alpha, linked=False)
    sheet = compute_fill_sheet(alpha, 2025)
    assert sheet.line("1871").answer == "Non"
    assert sheet.line("1874").amount == Decimal("2300.00")
    assert not any("1871" in note for note in sheet.notes)


def test_linked_sums_the_size_codes_with_the_linked_company(alpha, beta):
    """Simple consolidation: FTE, turnover and balance-sheet totals added, no netting."""
    _link(alpha, BETA)
    sheet = compute_fill_sheet(alpha, 2025, linked_conn=beta)
    assert sheet.line("1871").answer == "Oui"
    assert sheet.line("1872").answer == "1,0"
    assert sheet.line("1873").amount == Decimal("380.00")
    assert sheet.line("1874").amount == Decimal("2780.00")
    assert "Beta SRL" in sheet.line("1874").source
    assert not sheet.blockers


def test_a_linked_company_closing_on_another_date_gives_its_last_closed_exercise(alpha, beta):
    """Beta closes on 30 June: on 31 December 2025 its last accounts are those of 30 June."""
    beta.execute("INSERT INTO company_info (key, value) VALUES ('financial_year_end', '06-30')")
    _je(beta, "2025-09-01", [_line("550", debit="1000"), _line("700", credit="1000")])
    _link(alpha, BETA)
    sheet = compute_fill_sheet(alpha, 2025, linked_conn=beta)
    assert sheet.line("1873").amount == Decimal("380.00")
    assert sheet.line("1874").amount == Decimal("2780.00")
    (note,) = [n for n in sheet.notes if "1872 à 1874" in n]
    assert "2025-06-30" in note and "2025-12-31" in note


def test_social_sans_objet_is_zero_fte_in_the_consolidated_sum(alpha, beta):
    """A bilan social filed « sans objet » (no staff) counts as 0 FTE, not unknown."""
    alpha.execute(
        "UPDATE bnb_filing_data SET data = ? WHERE year = 2025 AND section_key = 'social'",
        (json.dumps({"sans_objet": True}),),
    )
    alpha.commit()
    _link(alpha, BETA)
    sheet = compute_fill_sheet(alpha, 2025, linked_conn=beta)
    assert sheet.line("1872").answer == "0,7"
    assert "0 + 0,7" in sheet.line("1872").source


def test_linked_without_a_connection_blocks_instead_of_declaring_standalone(alpha):
    _link(alpha, BETA)
    sheet = compute_fill_sheet(alpha, 2025)
    assert sheet.line("1871").answer == "Oui"
    assert sheet.line("1873").amount is None
    assert sheet.line("1874").amount is None
    assert any("INTERCOMPANY_DB_URL" in b for b in sheet.blockers)


def test_linked_to_a_different_company_than_the_connection_blocks(alpha, beta):
    _link(alpha, "0999.999.999")
    sheet = compute_fill_sheet(alpha, 2025, linked_conn=beta)
    assert sheet.line("1874").amount is None
    assert any(BETA in b for b in sheet.blockers)


def test_missing_linked_fte_leaves_1872_to_complete(alpha):
    other = get_memory_connection()
    init_db(other)
    _company(other, "Beta SRL", f"BE{BETA}", capital="400", sales="80", fte=None)
    _link(alpha, BETA)
    sheet = compute_fill_sheet(alpha, 2025, linked_conn=other)
    other.close()
    assert sheet.line("1872").answer is None
    assert sheet.line("1874").amount == Decimal("2780.00")


def test_writer_requires_basis_and_names(alpha):
    with pytest.raises(ValueError, match="basis"):
        save_linked_companies(
            alpha, 2025, linked=True, enterprise_numbers=[BETA], basis=" ", username="tester"
        )
    with pytest.raises(ValueError, match="name the companies"):
        _link(alpha)
    with pytest.raises(ValueError, match="unlinked"):
        _link(alpha, BETA, linked=False)


def test_writer_is_audited_and_clear_keeps_the_old_value(alpha):
    _link(alpha, BETA_VAT)
    decision = load_linked_companies(alpha, 2025)
    assert decision.linked and decision.enterprise_numbers == (BETA,)
    clear_linked_companies(alpha, 2025, username="tester", reason="test")
    assert load_linked_companies(alpha, 2025) is None
    actions = [
        r["action"]
        for r in alpha.execute(
            "SELECT action FROM audit_log WHERE entity_id = '2025/linked_companies' ORDER BY id"
        ).fetchall()
    ]
    assert actions == ["create", "delete"]


def test_generic_writer_and_deleter_refuse_the_section(alpha):
    with pytest.raises(KomptineError):
        save_biztax_filing_data(alpha, 2025, "linked_companies", {"linked": "1"})
    _link(alpha, BETA)
    with pytest.raises(KomptineError):
        delete_biztax_filing_data(
            alpha, 2025, "linked_companies", username="tester", reason="cleanup"
        )


def test_constituted_before_answers_1496_non(alpha):
    assert compute_fill_sheet(alpha, 2025).line("1496").answer is None
    save_constituted_before(alpha, "2000-01-01", basis="KBO", username="tester")
    window = art218_exemption_window(alpha, 2025)
    assert window.predates_books and not window.within
    assert compute_fill_sheet(alpha, 2025).line("1496").answer == "Non"


def test_exact_constitution_date_replaces_the_bound_and_is_audited(alpha):
    from komptine.biztax import load_constituted_before, load_constitution_date

    save_constituted_before(alpha, "2000-01-01", basis="KBO", username="tester")
    with pytest.raises(ValueError, match="contradicts"):
        save_constitution_date(alpha, "2001-05-01", basis="deed", username="tester")
    save_constitution_date(alpha, "1997-03-14", basis="deed", username="tester")
    assert load_constitution_date(alpha) == "1997-03-14"
    assert load_constituted_before(alpha) is None
    assert art218_exemption_window(alpha, 2025).predates_books
    assert compute_fill_sheet(alpha, 2025).line("1496").answer == "Non"
    row = alpha.execute(
        "SELECT changes FROM audit_log WHERE entity_id = 'constitution_date'"
    ).fetchone()
    assert json.loads(row["changes"])["constituted_before"] == {"old": "2000-01-01", "new": None}


def test_constituted_before_inside_the_books_decides_nothing(alpha):
    save_constituted_before(alpha, "2025-06-01", basis="KBO", username="tester")
    assert not art218_exemption_window(alpha, 2025).predates_books
    assert compute_fill_sheet(alpha, 2025).line("1496").answer is None


def test_cli_set_linked(alpha, monkeypatch):
    from komptine import cli

    monkeypatch.setattr(cli, "_get_conn", lambda ctx: _Unclosable(alpha))
    result = CliRunner().invoke(
        cli.main,
        [
            "biztax",
            "set-linked",
            "--year",
            "2025",
            "--with",
            BETA,
            "--basis",
            "consortium",
            "--username",
            "tester",
        ],
    )
    assert result.exit_code == 0, result.output
    assert load_linked_companies(alpha, 2025).enterprise_numbers == (BETA,)


class _Unclosable:
    """The fixture owns the in-memory connection; the CLI's close() must not drop it."""

    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)
