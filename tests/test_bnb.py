"""Tests for BNB XBRL export module."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.bnb import (
    _BS11_ALL_CODES,
    _BS11_CELLS,
    _BS_ASSETS_PCMN,
    _BS_ASSETS_SUMS,
    _BS_PASSIVA_DIMS,
    _BS_PASSIVA_DIMS_APP,
    _BS_PASSIVA_PCMN,
    _BS_PASSIVA_PCMN_APP,
    _BS_PASSIVA_SUMS,
    _BS_PASSIVA_SUMS_APP,
    _CAPITAL_DIMS,
    _CSA_DIMS,
    _DISPLAY_BS_PASSIVA_APP,
    _KAP_ONLY_PASSIVA_RUBRICS,
    _LEGAL_FORM_LABELS,
    _METRIC_OVERRIDES,
    _MODEL_NAMES,
    _RESULTS_DIMS,
    ZERO,
    IdentificationStatus,
    _aggregate_bs_rows,
    _compute_pnl_rubrics,
    _schema_ref,
    bnb_identification_status,
    clear_pnl_disclosure,
    compute_annual_accounts,
    default_fy_start,
    ensure_prior_override,
    filing_section_status,
    load_all_filing_data,
    load_directors,
    load_filing_data,
    load_identification,
    load_pnl_disclosure,
    parse_filed_xbrl,
    parse_joint_committees,
    save_filing_data,
    save_pnl_disclosure,
    write_ixbrl,
    write_xbrl,
)
from komptine.bnb_identity import seed_identification_from_prior
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import BalanceSheetRow, TrialBalanceRow
from tests.synthetic import fake_vat

#: A synthetic enterprise number (tests/synthetic.py), as the XBRL entity carries it.
ENTERPRISE_NUMBER = fake_vat(1).removeprefix("BE")


@pytest.fixture
def bnb_db(db_conn):
    """DB with accounts and periods for BNB tests."""
    add_account(db_conn, "100", "Geplaatst kapitaal", "equity")
    add_account(db_conn, "101", "Niet-opgevraagd kapitaal", "equity")
    add_account(db_conn, "130", "Wettelijke reserve", "equity")
    add_account(db_conn, "14", "Overgedragen winst", "equity")
    add_account(db_conn, "200", "Oprichtingskosten", "asset")
    add_account(db_conn, "211", "Software", "asset")
    add_account(db_conn, "221", "Gebouwen", "asset")
    add_account(db_conn, "400", "Handelsvorderingen", "asset")
    add_account(db_conn, "440", "Leveranciers", "liability")
    add_account(db_conn, "550", "Bankrekening", "asset")
    add_account(db_conn, "6110", "Onderhoud", "expense")
    add_account(db_conn, "6200", "Bezoldigingen", "expense")
    add_account(db_conn, "6300", "Afschrijvingen", "expense")
    add_account(db_conn, "700", "Omzet", "income")
    add_account(db_conn, "750", "Financiële opbrengsten", "income")
    return db_conn


# ---------------------------------------------------------------------------
# Filing data CRUD
# ---------------------------------------------------------------------------


class TestFilingData:
    def test_save_and_load(self, db_conn):
        save_filing_data(db_conn, 2025, "1", {"name": "TestCo", "legal_form": "NV"})
        data = load_filing_data(db_conn, 2025, "1")
        assert data == {"name": "TestCo", "legal_form": "NV"}

    def test_load_missing(self, db_conn):
        assert load_filing_data(db_conn, 2025, "99") is None

    def test_upsert(self, db_conn):
        save_filing_data(db_conn, 2025, "1", {"name": "Old"})
        save_filing_data(db_conn, 2025, "1", {"name": "New"})
        data = load_filing_data(db_conn, 2025, "1")
        assert data["name"] == "New"

    def test_load_all(self, db_conn):
        save_filing_data(db_conn, 2025, "1", {"name": "Co"})
        save_filing_data(db_conn, 2025, "2.2", {"verified": True})
        save_filing_data(db_conn, 2024, "1", {"name": "Wrong year"})
        all_data = load_all_filing_data(db_conn, 2025)
        assert "1" in all_data
        assert "2.2" in all_data
        assert len(all_data) == 2


# ---------------------------------------------------------------------------
# Turnover disclosure (rubrics 70 + 60/61 vs. confidential gross-margin fold)
# ---------------------------------------------------------------------------


def _pnl_disclosure_data(disclose: bool) -> dict:
    """Minimal data dict whose P&L carries turnover (70) + cost of sales (60/61)."""
    return {
        "model": "MIC-kap",
        "pnl_disclose_turnover": disclose,
        "entity": {"enterprise_number": "0123456789", "name": "Test NV", "legal_form": "NV"},
        "financial_year": {"from": "2021-01-01", "to": "2021-12-31"},
        "prior_year": {"from": "2020-01-01", "to": "2020-12-31"},
        "sections": {
            "3.1": {"20/58": "60000.00", "550": "60000.00"},
            "3.1_prior": {"20/58": "50000.00"},
            "3.2": {"10/49": "60000.00", "100": "50000.00", "14": "10000.00"},
            "3.2_prior": {"10/49": "50000.00"},
            "4": {"9900": "-23456.78", "70": "34567.89", "60/61": "98765.43"},
            "4_prior": {"9900": "45678.91"},
            "5": {},
            "5_prior": {},
            "6.1.1": {},
            "6.1.2": {},
            "6.1.3": {},
            "capital": {},
            "debts": {},
            "results": {},
            "results_prior": {},
            "obs": {},
            "obs_texts": {},
            "related": {},
            "csa": {},
            "csa_prior": {},
        },
        "warnings": [],
    }


def _emitted_bas_members(path) -> set[str]:
    """Every bas: member carried by a context that a met: fact references."""
    root = ET.parse(path).getroot()
    ns = {
        "xbrli": "http://www.xbrl.org/2003/instance",
        "xbrldi": "http://xbrl.org/2006/xbrldi",
    }
    by_ctx: dict[str, set[str]] = {}
    for ctx in root.findall("xbrli:context", ns):
        members = set()
        scen = ctx.find("xbrli:scenario", ns)
        if scen is not None:
            for m in scen.findall("xbrldi:explicitMember", ns):
                members.add((m.text or "").strip())
        by_ctx[ctx.get("id")] = members
    met_ns = "{http://www.nbb.be/be/fr/cbso/dict/met}"
    referenced: set[str] = set()
    for el in root:
        if el.tag.startswith(met_ns) and el.get("contextRef"):
            referenced |= by_ctx.get(el.get("contextRef"), set())
    return referenced


class TestTurnoverDisclosure:
    # bas:m53 = rubric 70 (Omzet); bas:m119 = rubric 60/61; bas:m118 = 9900 marge brute.
    def test_folded_by_default(self, tmp_path):
        out = tmp_path / "fold.xbrl"
        write_xbrl(_pnl_disclosure_data(False), out, schema="micro", allow_incomplete=True)
        members = _emitted_bas_members(out)
        assert "bas:m53" not in members  # turnover not disclosed
        assert "bas:m119" not in members  # cost of sales not disclosed
        assert "bas:m118" in members  # gross margin (9900) still emitted

    def test_disclosed_when_flag_set(self, tmp_path):
        out = tmp_path / "disclose.xbrl"
        write_xbrl(_pnl_disclosure_data(True), out, schema="micro", allow_incomplete=True)
        members = _emitted_bas_members(out)
        assert "bas:m53" in members  # 70 Omzet disclosed
        assert "bas:m119" in members  # 60/61 disclosed
        assert "bas:m118" in members  # 9900 still emitted
        # the disclosed values survive intact
        text = out.read_text(encoding="utf-8")
        assert "34567.89" in text
        assert "98765.43" in text

    def test_ixbrl_folds_by_default(self, tmp_path):
        # The human-readable render must confide exactly what the deposit
        # confides — a folded filing shows no 70/60-61 rows or values.
        data = _pnl_disclosure_data(False)
        data["identification"] = {"name": "Test NV", "legal_form": "NV"}
        data["directors"] = []
        out = tmp_path / "fold.html"
        write_ixbrl(data, out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "34567.89" not in content.replace(",", "")
        assert "Chiffre d" not in content  # no Chiffre d'affaires row
        assert "Omzet" not in content
        assert "9900" in content  # gross margin still shown

    def test_ixbrl_discloses_when_flag_set(self, tmp_path):
        data = _pnl_disclosure_data(True)
        data["identification"] = {"name": "Test NV", "legal_form": "NV"}
        data["directors"] = []
        out = tmp_path / "disclose.html"
        write_ixbrl(data, out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8").replace(",", "")
        assert "34567.89" in content
        assert "98765.43" in content

    def test_save_load_roundtrip(self, db_conn):
        assert load_pnl_disclosure(db_conn, 2021) is False  # default
        save_pnl_disclosure(db_conn, 2021, True)
        assert load_pnl_disclosure(db_conn, 2021) is True
        save_pnl_disclosure(db_conn, 2021, False)
        assert load_pnl_disclosure(db_conn, 2021) is False

    def test_clear_reverts_to_default(self, db_conn):
        save_pnl_disclosure(db_conn, 2021, True)
        clear_pnl_disclosure(db_conn, 2021)
        assert load_pnl_disclosure(db_conn, 2021) is False

    def test_generic_writer_refuses_section(self, db_conn):
        with pytest.raises(KomptineError, match="dedicated writer"):
            save_filing_data(db_conn, 2021, "pnl_disclosure", {"disclose_turnover": True})

    def test_filed_lock_exempt(self, db_conn):
        # Simulate a filed BNB year: the dedicated writer must still work
        # (presentation metadata reproducing the deposit), while the generic
        # writer is blocked for every other section.
        db_conn.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (?, datetime('now'), ?)",
            (2021, "tester"),
        )
        save_pnl_disclosure(db_conn, 2021, True)  # must not raise
        assert load_pnl_disclosure(db_conn, 2021) is True
        with pytest.raises(KomptineError, match="filed"):
            save_filing_data(db_conn, 2021, "1", {"name": "blocked"})


# ---------------------------------------------------------------------------
# PCMN → rubric aggregation
# ---------------------------------------------------------------------------


def _make_tb_row(code: str, closing_debit: str = "0", closing_credit: str = "0") -> TrialBalanceRow:
    return TrialBalanceRow(
        account_code=code,
        account_label=code,
        opening_debit=ZERO,
        opening_credit=ZERO,
        period_debit=Decimal(closing_debit),
        period_credit=Decimal(closing_credit),
        closing_debit=Decimal(closing_debit),
        closing_credit=Decimal(closing_credit),
    )


class TestAggregation:
    def test_single_asset_account(self):
        rows = [BalanceSheetRow("200", "Synthetic account", Decimal("1000"))]
        result = _aggregate_bs_rows(rows, _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert result["20"] == Decimal("1000")

    def test_asset_sum_rollup(self):
        rows = [
            BalanceSheetRow("211", "Synthetic account", Decimal("5000")),
            BalanceSheetRow("221", "Synthetic account", Decimal("10000")),
            BalanceSheetRow("280", "Synthetic account", Decimal("3000")),
        ]
        result = _aggregate_bs_rows(rows, _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert result["21"] == Decimal("5000")
        assert result["22"] == Decimal("10000")
        assert result["28"] == Decimal("3000")
        assert result["21/28"] == Decimal("5000") + Decimal("10000") + Decimal("3000")

    def test_passiva_credit_normal(self):
        rows = [BalanceSheetRow("100", "Synthetic account", Decimal("50000"))]
        result = _aggregate_bs_rows(rows, _BS_PASSIVA_PCMN, _BS_PASSIVA_SUMS)
        assert result["100"] == Decimal("50000")

    def test_empty_tb_gives_zeros(self):
        result = _aggregate_bs_rows([], _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert result["20/58"] == ZERO

    def test_total_assets_equals_sum(self):
        rows = [
            BalanceSheetRow("200", "Synthetic account", Decimal("1000")),
            BalanceSheetRow("400", "Synthetic account", Decimal("2000")),
            BalanceSheetRow("550", "Synthetic account", Decimal("7000")),
        ]
        result = _aggregate_bs_rows(rows, _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert result["20/58"] == result["20"] + result["21/28"] + result["29/58"]

    def test_asset_vat_account_lands_in_other_receivables(self):
        # A 45x VAT current-account typed as an asset with a debit balance
        # (e.g. a 451900 current account with the VAT administration) is a
        # receivable, so it must aggregate into rubric 41 (Autres créances)
        # instead of vanishing for lack of a matching prefix (which would leave
        # assets understated by its balance).
        rows = [BalanceSheetRow("451900", "Synthetic account", Decimal("1000.00"))]
        result = _aggregate_bs_rows(rows, _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert result["41"] == Decimal("1000.00")
        assert result["40/41"] == Decimal("1000.00")
        assert result["29/58"] == Decimal("1000.00")
        assert result["20/58"] == Decimal("1000.00")


# ---------------------------------------------------------------------------
# P&L computation
# ---------------------------------------------------------------------------


class TestPnl:
    def test_basic_pnl(self):
        rows = [
            _make_tb_row("700", closing_credit="100000"),
            _make_tb_row("6110", closing_debit="20000"),
            _make_tb_row("6200", closing_debit="30000"),
        ]
        result = _compute_pnl_rubrics(rows)
        assert result["70"] == Decimal("100000")
        assert result["62"] == Decimal("30000")
        assert result["9900"] == Decimal("80000")
        assert result["9901"] == Decimal("80000") - Decimal("30000")

    def test_gross_margin(self):
        rows = [
            _make_tb_row("700", closing_credit="50000"),
            _make_tb_row("600", closing_debit="20000"),
            _make_tb_row("610", closing_debit="5000"),
        ]
        result = _compute_pnl_rubrics(rows)
        assert result["9900"] == Decimal("50000") - Decimal("25000")

    def test_zero_pnl(self):
        result = _compute_pnl_rubrics([])
        assert result["9905"] == ZERO

    def test_9900_carries_non_recurring_operating_income(self):
        """76A is a "Dont:" sub-line OF 9900, not a 9901 term.

        The model reads «Marge brute … 9900 / Dont: produits d'exploitation non
        récurrents … 76A», so the 76x accounts belong INSIDE the gross margin.
        They were omitted from 9900 altogether, so an exercise with
        non-recurring operating income understated its margin and its result and
        broke 9904 == 9905 (a gap of exactly the 76A amount, failing the LEGAL
        assertion va_04.00.0_0012).  A write-down reversal on a placement now
        goes to a financial account, but the mapping under test is unchanged:
        a genuine 76x balance belongs in 9900.

        ⛔ Adding it to 9901 instead is wrong and merely swaps one blocking
        assertion for another: the BNB's legal formula va_04.00.0_0004 is
        `9901 = 9900 - 62 - 630 - 631/4 - 635/8 - 640/8 - 649 - 66A`, with no
        76A term, because 9900 already carries it.
        """
        rows = [
            _make_tb_row("700", closing_credit="100000"),
            _make_tb_row("6200", closing_debit="30000"),
            _make_tb_row("760", closing_credit="10000.00"),  # non-recurring income
            _make_tb_row("660", closing_debit="2000.00"),  # non-recurring charge
        ]
        result = _compute_pnl_rubrics(rows)
        assert result["76A"] == Decimal("10000.00")
        assert result["66A"] == Decimal("2000.00")
        # 76A sits inside the margin...
        assert result["9900"] == Decimal("100000") + Decimal("10000.00")
        # ...and 9901 follows the BNB formula, WITHOUT a second 76A term.
        assert result["9901"] == result["9900"] - Decimal("30000") - Decimal("2000.00")

    def test_9904_equals_9905_with_non_recurring_items(self):
        """The standing invariant: 9904 == 9905 when 680/780/689/789 are zero."""
        rows = [
            _make_tb_row("700", closing_credit="100000"),
            _make_tb_row("6200", closing_debit="30000"),
            _make_tb_row("760", closing_credit="10000.00"),
            _make_tb_row("660", closing_debit="2000.00"),
        ]
        result = _compute_pnl_rubrics(rows)
        for neutral in ("680", "780", "689", "789"):
            assert result[neutral] == ZERO, neutral
        assert result["9904"] == result["9905"]


# ---------------------------------------------------------------------------
# compute_annual_accounts (integration)
# ---------------------------------------------------------------------------


class TestComputeAnnualAccounts:
    def test_balanced_bs(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-02-01",
            "OD",
            "Pay supplier",
            [
                JournalEntryLine("440", Decimal("5000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("5000")),
            ],
        )

        result = compute_annual_accounts(bnb_db, 2025)
        assert result["model"] == "MIC-kap"
        assert "3.1" in result["sections"]
        assert "3.2" in result["sections"]

        total_a = Decimal(result["sections"]["3.1"]["20/58"])
        total_p = Decimal(result["sections"]["3.2"]["10/49"])
        assert abs(total_a - total_p) <= Decimal("0.02"), (
            f"Balance sheet unbalanced: assets={total_a} passiva={total_p}"
        )

    def test_has_prior_year(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2024-01-01",
            "OUV",
            "Opening prior",
            [
                JournalEntryLine("550", Decimal("30000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("30000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assert "3.1_prior" in result["sections"]
        prior_assets = Decimal(result["sections"]["3.1_prior"]["20/58"])
        assert prior_assets == Decimal("30000.00")

    def test_result_structure(self, bnb_db):
        result = compute_annual_accounts(bnb_db, 2025)
        assert "entity" in result
        assert "financial_year" in result
        assert "sections" in result
        assert "warnings" in result
        assert result["financial_year"]["from"] == "2025-01-01"
        assert result["financial_year"]["to"] == "2025-12-31"

    def test_fa_note_keeps_register_when_gl_depreciation_not_maintained(self, bnb_db):
        """Fixed-asset note must not flatten depreciation to a stale GL balance.

        When the 2x9
        accumulated-depreciation accounts carry only an opening balance (booked
        via OUV) with no in-year posting — komptine's "depreciation computed on the
        fly" model — the GL closing equals the GL opening.  The movement note
        must keep the register-derived closing depreciation and annual charge;
        otherwise the note drops the year's charge, the closing depreciation
        shows the opening value, and it does not foot against the
        register-derived net book value.
        """
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "2219", "Geboekte afschrijvingen gebouwen", "asset")
        add_account(bnb_db, "6302", "Afschrijvingen gebouwen", "expense")

        add_asset(
            bnb_db,
            label="Gebouw",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("100000"),
            useful_life_years=20,
        )

        # Register (schedule) sees a real in-year charge for 2021.
        reg = _compute_fa_movements(bnb_db, 2021)["mva"]
        assert reg.depr_charged > ZERO
        assert reg.closing_depr > reg.opening_depr

        # The 2x9 GL account holds ONLY the opening accumulated depreciation
        # (OUV) — no in-year depreciation is posted there.
        create_journal_entry(
            bnb_db,
            "2020-01-01",
            "OUV",
            "Opening accumulated depreciation",
            [
                JournalEntryLine("550", reg.opening_depr, Decimal("0")),
                JournalEntryLine("2219", Decimal("0"), reg.opening_depr),
            ],
        )

        s = compute_annual_accounts(bnb_db, 2021)["sections"]
        note, prior = s["6.1.2"], s["6.1.2_prior"]

        # Register values are kept, not overridden by the flat GL balance.
        assert Decimal(note["8279"]) == reg.depr_charged  # annual charge, not 0
        assert Decimal(note["8329"]) == reg.closing_depr  # closing, not opening
        assert Decimal(note["8329"]) != Decimal(prior["8329P"])

        # The note foots both ways.
        assert Decimal(prior["8329P"]) + Decimal(note["8279"]) == Decimal(note["8329"])
        assert Decimal(note["8199"]) - Decimal(note["8329"]) == Decimal(note["(22/27)"])

    def test_fa_note_keeps_register_when_gl_covers_only_some_assets(self, bnb_db):
        """A GL that depreciates a few assets of the category is not authoritative.

        The stale-GL guard above is all-or-nothing ("no 2x9 journal lines at
        all" → keep the register), so it misses the MIXED case: most assets
        depreciated on the fly, one also booked as an OD entry.  The GL then
        explains strictly less than the register, and overriding replaced a
        correct closing balance with a partial one — the note stopped footing
        against the balance sheet and the blocking legal assertion
        va_03.01.0_0040 (22/27 = 8199 + 8259 - 8329) failed.
        """
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "240", "Meubilair en rollend materieel", "asset")
        add_account(bnb_db, "2409", "Geboekte afschrijvingen meubilair", "asset")
        add_account(bnb_db, "6303", "Afschrijvingen meubilair", "expense")

        # Depreciated on the fly only — no GL postings of its own.
        add_asset(
            bnb_db,
            label="Meubilair (register only)",
            asset_account="240",
            depreciation_account="6303",
            accumulated_account="2409",
            acquisition_date="2020-01-01",
            acquisition_cost=Decimal("50000"),
            useful_life_years=10,
        )
        # Also booked in the GL, and acquired in the reported year.
        add_asset(
            bnb_db,
            label="Laptop (ook in het grootboek)",
            asset_account="240",
            depreciation_account="6303",
            accumulated_account="2409",
            acquisition_date="2024-01-01",
            acquisition_cost=Decimal("4000"),
            useful_life_years=4,
        )

        reg = _compute_fa_movements(bnb_db, 2024)["mva"]

        # The OD covers the second asset alone, so the GL closing is a strict
        # subset of the register's accumulated depreciation.
        booked = Decimal("1000")
        assert booked < reg.closing_depr
        create_journal_entry(
            bnb_db,
            "2024-12-31",
            "OD",
            "Afschrijving laptop",
            [
                JournalEntryLine("6303", booked, Decimal("0")),
                JournalEntryLine("2409", Decimal("0"), booked),
            ],
        )

        s = compute_annual_accounts(bnb_db, 2024)["sections"]
        note = s["6.1.2"]

        # The partial GL balance must not replace the register's schedules.
        assert Decimal(note["8329"]) == reg.closing_depr
        assert Decimal(note["8329"]) != booked
        assert Decimal(note["8279"]) == reg.depr_charged

        # va_03.01.0_0040 — the note foots against the balance sheet.
        assert Decimal(note["8199"]) + Decimal(note["8259"]) - Decimal(note["8329"]) == Decimal(
            note["(22/27)"]
        )


# ---------------------------------------------------------------------------
# Compte courant associé reclassification
# ---------------------------------------------------------------------------


class TestCompteCourantReclassification:
    """A net-debit owner current account is a receivable, not a negative debt.

    The family (chart label "Compte courant …") is typed as a liability, so a
    debit balance would otherwise reduce rubric 47/48 in the XBRL.  It must be
    moved to rubric 41 (autres créances), mirroring the netted "Compte courant
    associé" rule in reports.present_balance_sheet.
    """

    def _open(self, conn) -> None:
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )

    def test_net_debit_cc_lands_in_receivables(self, bnb_db):
        add_account(bnb_db, "4890", "Compte courant associé", "liability")
        self._open(bnb_db)
        # Associate draws 10 000 from the company → 4890 carries a debit balance.
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Associate draw",
            [
                JournalEntryLine("4890", Decimal("10000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("10000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        # Reclassified onto the asset side, not left dragging 47/48 negative.
        assert Decimal(assets["41"]) == Decimal("10000.00")
        assert Decimal(passiva["47/48"]) == ZERO
        # Sums cascade on both sides and the sheet still balances.
        assert Decimal(assets["40/41"]) == Decimal("10000.00")
        assert Decimal(assets["20/58"]) == Decimal(passiva["10/49"])

    def test_net_credit_cc_stays_in_debts(self, bnb_db):
        add_account(bnb_db, "4890", "Compte courant associé", "liability")
        self._open(bnb_db)
        # Associate lends 10 000 to the company → 4890 carries a credit balance.
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Associate contribution",
            [
                JournalEntryLine("550", Decimal("10000"), Decimal("0")),
                JournalEntryLine("4890", Decimal("0"), Decimal("10000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        assert Decimal(passiva["47/48"]) == Decimal("10000.00")
        assert Decimal(assets["41"]) == ZERO

    def test_postal_cash_account_is_not_the_associates_account(self, bnb_db):
        """A cash account labelled «Compte courant postal» stays cash on both
        surfaces: the owner family is 47/48 only, in the deposit and the display."""
        from komptine.reports import filed_balance_sheet

        add_account(bnb_db, "4890", "Compte courant associé", "liability")
        add_account(bnb_db, "560", "Compte courant postal", "asset")
        self._open(bnb_db)
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Associate loan paid into the postal account",
            [
                JournalEntryLine("560", Decimal("4000"), Decimal("0")),
                JournalEntryLine("4890", Decimal("0"), Decimal("4000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        assert Decimal(assets["54/58"]) == Decimal("54000.00")
        assert Decimal(passiva["47/48"]) == Decimal("4000.00")

        shown = filed_balance_sheet(bnb_db, "2025-12-31")
        assert shown.total_assets == Decimal(assets["20/58"])
        cash = next(r for r in shown.assets if r.account_code == "560")
        assert cash.balance == Decimal("4000.00")
        associate = next(
            r for r in shown.liabilities_equity if r.account_label == "Compte courant associé"
        )
        assert [s.account_code for s in associate.subrows] == ["4890"]
        assert associate.balance == Decimal("4000.00")

    def test_family_netted_across_sub_accounts(self, bnb_db):
        # 4890 debit 15 000, 4892 credit 5 000 → net debit 10 000 receivable.
        add_account(bnb_db, "4890", "Compte courant associé", "liability")
        add_account(bnb_db, "4892", "Compte courant associé 2", "liability")
        self._open(bnb_db)
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Mixed current accounts",
            [
                JournalEntryLine("4890", Decimal("15000"), Decimal("0")),
                JournalEntryLine("4892", Decimal("0"), Decimal("5000")),
                JournalEntryLine("550", Decimal("0"), Decimal("10000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        assert Decimal(assets["41"]) == Decimal("10000.00")
        assert Decimal(passiva["47/48"]) == ZERO
        assert Decimal(assets["20/58"]) == Decimal(passiva["10/49"])

    def test_intercompany_cc_not_netted_but_wrong_side_still_applies(self, bnb_db):
        # "C/C Alpha NV" is a distinct counterparty, deliberately NOT labelled
        # "Compte courant …", so it is excluded from the rule-1 owner-family
        # NETTING.  But a debit balance is still a receivable: the generic
        # wrong-side rule (present_balance_sheet rule 3, mirrored in the
        # deposit) grosses it up to rubric 41 exactly as the dashboard
        # displays it — it must not stay netted inside 47/48.
        add_account(bnb_db, "4897", "C/C Alpha NV", "liability")
        self._open(bnb_db)
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Intercompany advance",
            [
                JournalEntryLine("4897", Decimal("10000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("10000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        assert Decimal(assets["41"]) == Decimal("10000.00")
        assert Decimal(passiva["47/48"]) == ZERO
        assert Decimal(assets["20/58"]) == Decimal(passiva["10/49"])

    def test_non_cc_48_account_untouched(self, bnb_db):
        # A genuine (non-current-account) 48 payable stays in 47/48; no CC label,
        # no reclassification.
        add_account(bnb_db, "4800", "Autres dettes diverses", "liability")
        self._open(bnb_db)
        create_journal_entry(
            bnb_db,
            "2025-02-01",
            "OD",
            "Book other debt",
            [
                JournalEntryLine("550", Decimal("5000"), Decimal("0")),
                JournalEntryLine("4800", Decimal("0"), Decimal("5000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assets = result["sections"]["3.1"]
        passiva = result["sections"]["3.2"]
        assert Decimal(assets["41"]) == ZERO
        assert Decimal(passiva["47/48"]) == Decimal("5000.00")


# ---------------------------------------------------------------------------
# XBRL output
# ---------------------------------------------------------------------------


class TestWriteXbrl:
    def _minimal_data(self) -> dict:
        return {
            "model": "VKT-kap",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test NV",
                "legal_form": "NV",
            },
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "sections": {
                "3.1": {"20/58": "60000.00", "20": "0.00", "550": "60000.00"},
                "3.1_prior": {"20/58": "50000.00"},
                "3.2": {"10/49": "60000.00", "100": "50000.00", "14": "10000.00"},
                "3.2_prior": {"10/49": "50000.00"},
                "4": {"9905": "10000.00", "70": "30000.00", "62": "20000.00"},
                "4_prior": {},
                "5": {"(9905)": "10000.00", "9906": "10000.00"},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_produces_valid_xml(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        assert "xbrl" in root.tag

    def test_has_schema_ref_abridged(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, schema="abridged", allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"link": "http://www.xbrl.org/2003/linkbase", "xlink": "http://www.w3.org/1999/xlink"}
        refs = root.findall("link:schemaRef", ns)
        assert len(refs) == 1
        href = refs[0].get(f"{{{ns['xlink']}}}href")
        assert "m01-a.xsd" in href

    def test_has_schema_ref_micro(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, schema="micro", allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"link": "http://www.xbrl.org/2003/linkbase", "xlink": "http://www.w3.org/1999/xlink"}
        refs = root.findall("link:schemaRef", ns)
        assert len(refs) == 1
        href = refs[0].get(f"{{{ns['xlink']}}}href")
        assert "m07-a.xsd" in href

    def test_has_contexts(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"xbrli": "http://www.xbrl.org/2003/instance"}
        contexts = root.findall("xbrli:context", ns)
        assert len(contexts) > 0

    def test_has_unit(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"xbrli": "http://www.xbrl.org/2003/instance"}
        units = root.findall("xbrli:unit", ns)
        assert len(units) == 2
        unit_ids = {u.get("id") for u in units}
        assert unit_ids == {"EUR", "PURE"}

    def test_entity_identifier(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(
            self._minimal_data(), out, enterprise_number="0123.456.789", allow_incomplete=True
        )
        content = out.read_text(encoding="utf-8")
        assert "0123456789" in content

    def test_facts_emitted(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "met:" in content
        assert "60000.00" in content

    def test_zero_values_skipped(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["3.1"]["20"] = "0.00"
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        facts = [e for e in root if "am1" in e.tag or "am2" in e.tag]
        texts = [f.text for f in facts]
        assert "0.00" not in texts

    def test_dimensional_contexts(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "xbrldi:explicitMember" in content
        assert "dim:" in content

    def test_xbrli_namespace_declared(self, tmp_path):
        """The xbrli:pure unit measure requires xmlns:xbrli to be declared."""
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "xmlns:xbrli=" in content
        assert "xbrli:pure" in content

    def test_no_duplicate_facts(self, tmp_path):
        """Each (contextRef, metric) pair must appear at most once."""
        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        met_ns = "http://www.nbb.be/be/fr/cbso/dict/met"
        seen = set()
        for el in root:
            if el.tag.startswith(f"{{{met_ns}}}"):
                metric = el.tag.split("}")[-1]
                ctx = el.get("contextRef")
                key = (metric, ctx)
                assert key not in seen, f"Duplicate fact: {metric} in context {ctx}"
                seen.add(key)

    def test_no_unused_namespace_declarations(self, tmp_path):
        """Only namespaces actually used in the body should be declared."""
        import re

        out = tmp_path / "test.xbrl"
        write_xbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        for m in re.finditer(r"xmlns:(\w+)=", content):
            prefix = m.group(1)
            if prefix in ("xlink",):
                continue
            body = content[content.index(">") + 1 :]
            assert f"{prefix}:" in body, f"Unused namespace declaration: xmlns:{prefix}"

    def test_no_duplicate_facts_with_pnl_and_approp(self, tmp_path):
        """9905 (P&L result) and (9905) (appropriation) must not produce duplicate XBRL facts."""
        data = self._minimal_data()
        data["sections"]["4"]["9905"] = "-50000.00"
        data["sections"]["5"]["(9905)"] = "-50000.00"
        data["sections"]["5"]["9906"] = "-50000.00"
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        met_ns = "http://www.nbb.be/be/fr/cbso/dict/met"
        seen = set()
        for el in root:
            if el.tag.startswith(f"{{{met_ns}}}"):
                metric = el.tag.split("}")[-1]
                ctx = el.get("contextRef")
                key = (metric, ctx)
                assert key not in seen, f"Duplicate fact: {metric} in context {ctx}"
                seen.add(key)


# ---------------------------------------------------------------------------
# Filing section status
# ---------------------------------------------------------------------------


class TestFilingSectionStatus:
    def test_auto_sections_computed(self, db_conn):
        sections = filing_section_status(db_conn, 2025)
        auto_sections = [s for s in sections if s.section_type == "auto"]
        assert all(s.status == "computed" for s in auto_sections)

    def test_manual_sections_empty_by_default(self, db_conn):
        sections = filing_section_status(db_conn, 2025)
        manual_sections = [s for s in sections if s.section_type == "manual"]
        assert all(s.status == "empty" for s in manual_sections)

    def test_filled_section(self, db_conn):
        save_filing_data(db_conn, 2025, "identification", {"name": "TestCo"})
        sections = filing_section_status(db_conn, 2025)
        sec1 = next(s for s in sections if s.key == "identification")
        assert sec1.status == "filled"

    def test_sans_objet_section(self, db_conn):
        save_filing_data(db_conn, 2025, "obs", {"sans_objet": True})
        sections = filing_section_status(db_conn, 2025)
        sec65 = next(s for s in sections if s.key == "obs")
        assert sec65.status == "sans_objet"

    def test_all_sections_present_micro(self, db_conn):
        sections = filing_section_status(db_conn, 2025, schema="micro")
        keys = [s.key for s in sections]
        assert "identification" in keys
        assert "3.1" in keys
        assert "capital" in keys
        assert "obs" in keys
        # The micro model keeps the directors' relations, renumbered 6.4 — the
        # rubrics live under the same storage key as the abridged model's 6.6.
        assert "related" in keys
        sec_related = next(s for s in sections if s.key == "related")
        assert sec_related.display_key == "6.4"
        assert "valuation" in keys
        assert "other_info" in keys
        assert "csa" in keys
        assert "social" in keys
        for excluded in ("debts", "results", "admin", "consolidation", "17"):
            assert excluded not in keys
        for annex in ("7.1", "7.2", "csa", "9", "10", "social", "12", "13", "14", "15", "16"):
            assert annex in keys

    def test_all_sections_present_abridged(self, db_conn):
        sections = filing_section_status(db_conn, 2025, schema="abridged")
        keys = [s.key for s in sections]
        assert "capital" in keys
        assert "debts" in keys
        assert "consolidation" in keys
        for annex in ("7.1", "7.2", "csa", "10", "social", "13", "14", "15", "16", "17"):
            assert annex in keys
        assert len(sections) >= 18

    def test_section_63_is_semi(self, db_conn):
        sections = filing_section_status(db_conn, 2025, schema="abridged")
        sec63 = next(s for s in sections if s.key == "debts")
        assert sec63.section_type == "semi"

    def test_section_63_filled_when_data_entered(self, db_conn):
        save_filing_data(db_conn, 2025, "debts", {"8802": "100000"})
        sections = filing_section_status(db_conn, 2025, schema="abridged")
        sec63 = next(s for s in sections if s.key == "debts")
        assert sec63.status == "filled"


class TestDebtsMaturity:
    def test_debts_default_zeros(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["(42)"] == "0.00"
        assert debts["8912"] == "0.00"
        assert debts["8913"] == "0.00"

    def test_debts_from_filing_data(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "debts",
            {"(42)": "50000", "8802": "100000", "8862": "30000"},
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["(42)"] == "50000.00"
        assert debts["8912"] == "130000.00"
        assert debts["8802"] == "100000.00"
        assert debts["8862"] == "30000.00"

    def test_debts_summary_recomputed(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "debts",
            {"8803": "200000", "8863": "50000", "8893": "10000", "8903": "5000"},
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["8913"] == "265000.00"

    def test_debts_included_in_micro(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025, schema="micro")
        assert "debts" in data["sections"]


class TestDebtsGuaranteed:
    def test_guaranteed_default_zeros(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["9061"] == "0.00"
        assert debts["9062"] == "0.00"
        assert debts["8921"] == "0.00"
        assert debts["8922"] == "0.00"

    def test_belgian_guarantee_from_filing_data(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "debts",
            {"891": "50000", "901": "10000", "8991": "5000", "9011": "2000"},
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["891"] == "50000.00"
        assert debts["901"] == "10000.00"
        assert debts["8921"] == "60000.00"
        assert debts["8981"] == "5000.00"
        assert debts["9061"] == "67000.00"

    def test_real_securities_from_filing_data(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "debts",
            {"892": "80000", "902": "20000", "9032": "3000", "9042": "7000", "9052": "1000"},
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["8922"] == "100000.00"
        assert debts["9022"] == "10000.00"
        assert debts["9062"] == "111000.00"

    def test_maturity_and_guaranteed_coexist(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "debts",
            {"8802": "100000", "891": "50000"},
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        debts = data["sections"]["debts"]
        assert debts["8912"] == "100000.00"
        assert debts["8921"] == "50000.00"
        assert debts["9061"] == "50000.00"


class TestOffBalanceSheet:
    def test_obs_default_zeros(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025)
        obs = data["sections"]["obs"]
        assert obs["9149"] == "0.00"
        assert obs["91611"] == "0.00"
        assert obs["91612"] == "0.00"
        assert obs["9220"] == "0.00"

    def test_obs_from_filing_data(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "obs",
            {
                "9149": "500000",
                "9150": "100000",
                "91611": "250000",
                "91621": "300000",
                "9220": "75000",
                "pension_text": "Based on IAS 19 actuarial valuation",
                "obs_nature": "Operating leases",
            },
        )
        data = compute_annual_accounts(bnb_db, 2025)
        obs = data["sections"]["obs"]
        assert obs["9149"] == "500000.00"
        assert obs["9150"] == "100000.00"
        assert obs["91611"] == "250000.00"
        assert obs["91621"] == "300000.00"
        assert obs["9220"] == "75000.00"
        texts = data["sections"]["obs_texts"]
        assert texts["pension_text"] == "Based on IAS 19 actuarial valuation"
        assert texts["obs_nature"] == "Operating leases"
        assert texts["obs_rights"] == ""

    def test_obs_xbrl_emission(self, bnb_db, tmp_path):
        save_filing_data(
            bnb_db,
            2025,
            "obs",
            {"9149": "500000", "91611": "250000", "9220": "75000"},
        )
        data = compute_annual_accounts(bnb_db, 2025)
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        facts = root.findall(".//{http://www.nbb.be/be/fr/cbso/dict/met}am1")
        values = [f.text for f in facts]
        assert "500000.00" in values
        assert "250000.00" in values
        assert "75000.00" in values

    def test_obs_xbrl_text_emission(self, bnb_db, tmp_path):
        save_filing_data(
            bnb_db,
            2025,
            "obs",
            {"pension_text": "IAS 19 valuation"},
        )
        data = compute_annual_accounts(bnb_db, 2025)
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "IAS 19 valuation" in content

    def test_obs_ixbrl_rendering(self, bnb_db, tmp_path):
        save_filing_data(
            bnb_db,
            2025,
            "obs",
            {"9149": "500000", "91611": "250000"},
        )
        data = compute_annual_accounts(bnb_db, 2025)
        out = tmp_path / "test.html"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "500,000.00" in content
        assert "250,000.00" in content
        assert "Persoonlijke zekerheden" in content

    def test_obs_section_status(self, db_conn):
        sections = filing_section_status(db_conn, 2025)
        sec65 = next(s for s in sections if s.key == "obs")
        assert sec65.section_type == "semi"
        assert sec65.status == "empty"

    def test_obs_section_filled(self, db_conn):
        save_filing_data(db_conn, 2025, "obs", {"9149": "100000"})
        sections = filing_section_status(db_conn, 2025)
        sec65 = next(s for s in sections if s.key == "obs")
        assert sec65.status == "filled"


# ---------------------------------------------------------------------------
# iXBRL output
# ---------------------------------------------------------------------------


class TestWriteIxbrl:
    def _minimal_data(self) -> dict:
        return {
            "model": "VKT-kap",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test NV",
                "legal_form": "NV",
            },
            "identification": {
                "name": "Test NV",
                "legal_form": "NV",
                "street": "Teststraat",
                "postal_code": "1000",
                "city": "Brussel",
                "country": "BE",
            },
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "sections": {
                "3.1": {"20/58": "60000.00", "20": "0.00", "54/58": "60000.00"},
                "3.1_prior": {"20/58": "50000.00"},
                "3.2": {"10/49": "60000.00", "100": "50000.00", "14": "10000.00"},
                "3.2_prior": {"10/49": "50000.00"},
                "4": {"9905": "10000.00", "70": "30000.00", "62": "20000.00"},
                "4_prior": {},
                "5": {"(9905)": "10000.00", "9906": "10000.00"},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_produces_html(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "<html" in content
        assert "</html>" in content

    def test_has_ix_header(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:header" in content
        assert "ix:references" in content
        assert "ix:resources" in content

    def test_has_schema_ref_abridged(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "m01-a.xsd" in content
        assert "link:schemaRef" in content

    def test_has_schema_ref_micro(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "m07-a.xsd" in content
        assert "link:schemaRef" in content

    def test_valuation_rules_are_emitted_as_str1(self, tmp_path):
        """Art. 3:88 AR 29/04/2019 makes «la description résumée des règles
        d'évaluation» the FIRST item of the micro annex, and the annexe is a
        constituent of the comptes annuels (art. 3:1) — not a "le cas échéant"
        document.  It sat in _SANS_OBJET_DEFAULT and was left out of the annex
        before the fix."""
        data = self._minimal_data()
        text = "I. Règles générales\n\nLes règles d'évaluation sont établies\nconformément à l'AR."
        data["sections"]["valuation"] = {"text": text}
        out = tmp_path / "val.html"
        write_ixbrl(data, out, language="fr", schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        # met:str1 (xbrli:stringItemType) keeps the paragraphs; str2 is a token.
        assert 'name="met:str1"' in content
        assert "bas:m107" in content
        assert "Les règles d&#x27;évaluation sont établies" in content

    def test_valuation_rules_reach_the_xbrl_deposit(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["valuation"] = {"text": "Résumé des règles d'évaluation."}
        out = tmp_path / "val.xbrl"
        write_xbrl(data, out, language="fr", schema="micro", allow_incomplete=True)
        root = ET.parse(out).getroot()
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        assert [f.text for f in root.findall(".//met:str1", ns)] == [
            "Résumé des règles d'évaluation."
        ]

    def test_annex_text_absent_or_sans_objet_emits_nothing(self, tmp_path):
        """No stored text ⇒ no fact (byte-identical for a DB that has none);
        an explicit sans_objet marker is honoured rather than emitted."""
        for section in ({}, {"text": ""}, {"sans_objet": True}):
            data = self._minimal_data()
            data["sections"]["valuation"] = section
            out = tmp_path / "none.html"
            write_ixbrl(data, out, language="fr", schema="micro", allow_incomplete=True)
            assert "bas:m107" not in out.read_text(encoding="utf-8"), section

    def test_other_info_uses_its_own_taxonomy_coordinates(self, tmp_path):
        """6.6 carries typ:m2 and bas:m108 — 6.5 carries neither."""
        data = self._minimal_data()
        data["sections"]["other_info"] = {"text": "Conformément à l'article 7:228 CSA…"}
        out = tmp_path / "oi.html"
        write_ixbrl(data, out, language="fr", schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "bas:m108" in content
        assert "typ:m2" in content
        assert "bas:m107" not in content

    def test_identification_labels_follow_filing_language(self, tmp_path):
        """Every section heads off ``language``, the identification table too: no
        hard-coded Dutch ("Ondernemingsnummer") or slash-pairs ("Naam /
        Dénomination") on a French deposit."""
        import html as _html

        fr = tmp_path / "fr.html"
        write_ixbrl(self._minimal_data(), fr, language="fr", allow_incomplete=True)
        content_fr = _html.unescape(fr.read_text(encoding="utf-8"))
        for label in ("Numéro d'entreprise", "Dénomination", "Rue", "Commune", "Exercice du"):
            assert label in content_fr, label
        for leak in ("Ondernemingsnummer", "Naam /", "Straat", "Gemeente", "Boekjaar"):
            assert leak not in content_fr, leak

        nl = tmp_path / "nl.html"
        write_ixbrl(self._minimal_data(), nl, language="nl", allow_incomplete=True)
        content_nl = _html.unescape(nl.read_text(encoding="utf-8"))
        for label in ("Ondernemingsnummer", "Straat", "Gemeente", "Boekjaar van"):
            assert label in content_nl, label
        for leak in ("Dénomination", "Commune", "Exercice du"):
            assert leak not in content_nl, leak

    def _enum_tagged_data(self) -> dict:
        """A filing carrying every enum-tagged identification field: a legal
        form (lgf) and a director with a non-BE address (atc + cty)."""
        data = self._minimal_data()
        data["identification"]["legal_form"] = "Naamloze vennootschap"
        data["directors"] = [
            {
                "first_name": "Max",
                "last_name": "Mustermann",
                "function": "bestuurder",
                "street": "Musterweg",
                "street_number": "5",
                "postal_code": "99999",
                "city": "Musterstadt",
                "country": "DE",
                "start": "2020-01-01",
                "end": "",
            }
        ]
        return data

    def test_enum_tokens_never_reach_the_rendered_body(self, tmp_path):
        """A taxonomy enum value is a machine token, never something a reader
        sees.  Hiding the fact with a ``display:none`` span left the token in
        the document's text stream glued to the label, so any consumer reading
        the markup rather than a CSS-styled viewport printed ``lgf:m014 NV``,
        ``atc:m001`` and ``cty:mDEDE`` — the ISO code doubled because the token
        ends in it and the label repeats it."""
        data = self._enum_tagged_data()
        out = tmp_path / "ident.html"
        write_ixbrl(data, out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")

        body = content[content.index("</ix:header>") :]
        for token in ("lgf:m", "atc:m", "cty:m", "pcd:m", "jcc:m"):
            assert token not in body, f"{token} leaked into the rendered body"
        assert "DEDE" not in body
        assert "display:none" not in content

        # What the reader sees instead: the label once, the country once.
        assert "<td>Naamloze vennootschap</td>" in content
        director_row = re.search(r"<tr><td>Max Mustermann.*?</tr>", body, re.S).group(0)
        assert director_row.count("DE") == 1

    def test_hidden_enum_facts_survive_in_ix_hidden(self, tmp_path):
        """The facts themselves are unchanged — only where they live moves.
        ix:hidden is the iXBRL 1.1 container for facts that carry no
        rendering, and it comes FIRST in ix:header (hidden, references,
        resources), so the deposit still declares the legal form and the
        director's address type and country."""
        data = self._enum_tagged_data()
        out = tmp_path / "hidden.html"
        write_ixbrl(data, out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")

        assert content.index("<ix:hidden>") < content.index("<ix:references>")
        assert content.index("<ix:references>") < content.index("<ix:resources>")
        hidden = content[content.index("<ix:hidden>") : content.index("</ix:hidden>")]
        assert "lgf:m014" in hidden
        assert "atc:m001" in hidden
        assert "cty:mDE" in hidden

        # Moving the facts must not strip the xmlns declarations their own
        # prefixes need — ET.parse fails outright on an undeclared prefix.
        root = ET.parse(out).getroot()
        ix = "{http://www.xbrl.org/2013/inlineXBRL}nonNumeric"
        contexts = {c.get("id") for c in root.iter() if c.tag.endswith("}context")}
        for fact in root.iter(ix):
            assert fact.get("contextRef") in contexts, fact.get("id")

    def test_no_ix_hidden_when_no_enum_facts(self, tmp_path):
        """ix:hidden must contain at least one fact — a filing with no
        identification enums emits no container at all.  A legal form outside
        the lgf-enum vocabulary is emitted as a plain string, so it makes no
        enum fact and needs no hidden block."""
        data = self._minimal_data()
        data["identification"]["legal_form"] = "Vennootschap onder onbekende vorm"
        out = tmp_path / "plain.html"
        write_ixbrl(data, out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:hidden" not in content
        assert "Vennootschap onder onbekende vorm" in content

    @staticmethod
    def _annex_headings(content: str) -> list[str]:
        import html as _html

        return [
            _html.unescape(re.sub(r"<[^>]+>", "", h))
            for h in re.findall(r"<h2>(.*?)</h2>", content, re.S)
        ]

    def test_micro_annex_omits_abridged_only_sections(self, tmp_path):
        """The micro model has no debt-maturity, no "Résultats" and no
        affiliated-undertakings note.  A missing display key must SKIP the
        section, never fall back to a default number that collides with the
        micro model's own 6.3/6.6 (which is what a ``.get(key, default)``
        silently did — the note then also tagged rubrics, e.g. 66A on part:m6,
        that the deposit XBRL does not carry)."""
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="micro", allow_incomplete=True)
        heads = self._annex_headings(out.read_text(encoding="utf-8"))
        annex = [h for h in heads if h.startswith("6.")]
        for absent in (
            "Staat schulden",
            "Gewaarborgde schulden",
            "Resultaten",
            "Verbonden ondernemingen",
        ):
            assert not any(absent in h for h in annex), f"{absent} is abridged-only"
        assert any(h.startswith("6.4 — Relaties met bestuurders") for h in heads)
        # No two annex sections may share a display number except 6.3, whose
        # off-balance-sheet tables are one section spread over several tables.
        numbers = [h.split(" — ")[0] for h in heads if h[0].isdigit()]
        dupes = {n for n in numbers if numbers.count(n) > 1}
        assert dupes <= {"6.3"}, f"duplicate section numbers: {dupes}"

    def test_abridged_annex_keeps_its_own_sections(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="abridged", allow_incomplete=True)
        heads = self._annex_headings(out.read_text(encoding="utf-8"))
        assert any(h.startswith("6.3 — Staat schulden") for h in heads)
        assert any(h.startswith("6.4 — Resultaten") for h in heads)
        assert any(h.startswith("6.6 — Verbonden ondernemingen") for h in heads)
        assert any(h.startswith("6.5 — ") for h in heads)

    def test_section_62_is_own_shares_not_capital(self, tmp_path):
        """6.2 reports treasury shares — never the company's own capital — and
        the micro model reports only those the company holds itself."""
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "6.2 — Staat van de inbreng" in content
        assert "Staat van het kapitaal" not in content
        assert "Gehouden door de vennootschap zelf" in content
        # 8731/8732 (held by subsidiaries) are abridged-only.
        assert ">8731<" not in content and ">8732<" not in content
        abridged = tmp_path / "abridged.html"
        write_ixbrl(self._minimal_data(), abridged, schema="abridged", allow_incomplete=True)
        assert ">8731<" in abridged.read_text(encoding="utf-8")

    def test_equity_and_debt_rubric_captions_match_the_model(self, tmp_path):
        """Captions were pre-WVV and the 1311-1319 block was shifted by one
        position against the taxonomy dimensions it is tagged with (1311 =
        rsn:m2 'Statutair', 1312 = rsn:m3 'Inkoop eigen aandelen', ...)."""
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="micro", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        for code, caption in (
            ("10/11", "Inbreng"),
            ("11", "Buiten kapitaal"),
            ("1100/10", "Uitgiftepremies"),
            ("1311", "Statutair onbeschikbare reserves"),
            ("1312", "Inkoop eigen aandelen"),
            ("1313", "Financiële steunverlening"),
            ("174/0", "Overige leningen"),
        ):
            row = re.search(rf'<td class="ref">{re.escape(code)}</td>.*?</tr>', content, re.S)
            assert row is not None, f"rubric {code} missing"
            assert caption in row.group(0), f"rubric {code}: expected caption {caption!r}"

    def test_has_contexts_and_unit(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "xbrli:context" in content
        assert "xbrli:unit" in content
        assert "iso4217:EUR" in content

    def test_numeric_facts_tagged(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:nonFraction" in content
        assert "60,000.00" in content

    def test_zero_values_not_tagged(self, tmp_path):
        import re

        out = tmp_path / "test.html"
        data = self._minimal_data()
        data["sections"]["3.1"]["20"] = "0.00"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        tagged_zeros = re.findall(r"ix:nonFraction[^>]*>0\.00<", content)
        assert len(tagged_zeros) == 0

    def test_identification_facts(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:nonNumeric" in content
        assert "0123456789" in content
        assert "Test NV" in content

    def test_entity_identifier_in_context(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(
            self._minimal_data(), out, enterprise_number="0123.456.789", allow_incomplete=True
        )
        content = out.read_text(encoding="utf-8")
        assert "0123456789" in content

    def test_language_nl(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, language="nl", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Jaarrekening" in content
        assert "TOTAAL DER ACTIVA" in content
        assert "Boekjaar" in content

    def test_language_fr(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, language="fr", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Comptes annuels" in content
        assert "Bilan" in content
        assert "Exercice" in content

    def test_dimensional_contexts(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "xbrldi:explicitMember" in content
        assert "dim:" in content

    def test_signed_rubric_uses_am2(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "met:am2" in content

    def test_all_sections_rendered(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._minimal_data(), out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "3.1" in content
        assert "3.2" in content
        assert "Resultatenrekening" in content
        assert "Resultaatverwerking" in content
        assert "6.1.1" in content
        assert "6.1.2" in content
        assert "6.1.3" in content
        assert "6.3" in content
        assert "Identificatiegegevens" in content

    def test_debts_maturity_rendered(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["debts"] = {
            "(42)": "50000.00",
            "8912": "150000.00",
            "8802": "100000.00",
            "8862": "30000.00",
            "8892": "0.00",
            "8902": "20000.00",
            "8913": "0.00",
            "8803": "0.00",
            "8863": "0.00",
            "8893": "0.00",
            "8903": "0.00",
        }
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Staat schulden" in content
        assert "50,000.00" in content
        assert "150,000.00" in content
        assert "ix:nonFraction" in content

    def test_debts_maturity_in_xbrl(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["debts"] = {
            "(42)": "25000.00",
            "8912": "75000.00",
            "8802": "75000.00",
            "8862": "0.00",
            "8892": "0.00",
            "8902": "0.00",
            "8913": "0.00",
            "8803": "0.00",
            "8863": "0.00",
            "8893": "0.00",
            "8903": "0.00",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="abridged", allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        facts = root.findall(".//met:am1", ns)
        values = [f.text for f in facts]
        assert "25000.00" in values
        assert "75000.00" in values

    def test_guaranteed_debts_rendered(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["debts"]["9061"] = "120000.00"
        data["sections"]["debts"]["8921"] = "80000.00"
        data["sections"]["debts"]["891"] = "50000.00"
        data["sections"]["debts"]["901"] = "30000.00"
        data["sections"]["debts"]["9062"] = "0.00"
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Gewaarborgde schulden" in content
        assert "120,000.00" in content
        assert "80,000.00" in content
        assert "ix:nonFraction" in content

    def test_guaranteed_debts_in_xbrl(self, tmp_path):
        data = self._minimal_data()
        data["sections"]["debts"]["9061"] = "50000.00"
        data["sections"]["debts"]["8921"] = "50000.00"
        data["sections"]["debts"]["891"] = "50000.00"
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="abridged", allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        facts = root.findall(".//met:am1", ns)
        values = [f.text for f in facts]
        assert "50000.00" in values


# ---------------------------------------------------------------------------
# Section 2.1 — Directors
# ---------------------------------------------------------------------------


class TestDirectors:
    def test_directors_round_trip(self, db_conn):
        save_filing_data(
            db_conn,
            2025,
            "2.1",
            {
                "directors": [
                    {
                        "name": "Jan Peeters",
                        "function": "bestuurder",
                        "start": "2020-01-01",
                        "end": "2025-12-31",
                    },
                    {
                        "name": "Marie Dupont",
                        "function": "gedelegeerd_bestuurder",
                        "start": "2021-06-15",
                    },
                ]
            },
        )
        data = load_filing_data(db_conn, 2025, "2.1")
        assert len(data["directors"]) == 2
        assert data["directors"][0]["name"] == "Jan Peeters"
        assert data["directors"][1]["function"] == "gedelegeerd_bestuurder"

    def test_directors_in_annual_accounts(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "2.1",
            {
                "directors": [
                    {"name": "Jan Peeters", "function": "bestuurder", "start": "2020-01-01"},
                ]
            },
        )
        result = compute_annual_accounts(bnb_db, 2025)
        assert "directors" in result
        assert len(result["directors"]) == 1
        assert result["directors"][0]["name"] == "Jan Peeters"

    def test_directors_sans_objet(self, bnb_db):
        save_filing_data(bnb_db, 2025, "2.1", {"sans_objet": True})
        result = compute_annual_accounts(bnb_db, 2025)
        assert result["directors"] == []

    def test_directors_empty_by_default(self, bnb_db):
        result = compute_annual_accounts(bnb_db, 2025)
        assert result["directors"] == []


class TestDirectorsXbrl:
    def _data_with_directors(self) -> dict:
        return {
            "model": "VKT-kap",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test NV",
                "legal_form": "NV",
            },
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "directors": [
                {
                    "name": "Jan Peeters",
                    "function": "bestuurder",
                    "start": "2020-01-01",
                    "end": "2025-12-31",
                    "street": "Kerkstraat",
                    "street_number": "10",
                    "postal_code": "1000",
                    "city": "Brussel",
                    "country": "BE",
                },
                {
                    "name": "Marie Dupont",
                    "function": "gedelegeerd_bestuurder",
                    "start": "2021-06-15",
                    "street": "Rue Haute",
                    "street_number": "5",
                    "postal_code": "1000",
                    "city": "Bruxelles",
                    "country": "BE",
                },
            ],
            "sections": {
                "3.1": {},
                "3.1_prior": {},
                "3.2": {},
                "3.2_prior": {},
                "4": {},
                "4_prior": {},
                "5": {},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_xbrl_contains_director_names_as_typed_dims(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Jan" in content
        assert "Peeters" in content
        assert "Marie" in content
        assert "Dupont" in content
        assert "dim:afnp" in content
        assert "dim:annp" in content

    def test_xbrl_contains_director_functions(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        # Dutch is the default filing language; the slug is rendered as prose,
        # never emitted with its underscore.
        assert "bestuurder" in content
        assert "gedelegeerd bestuurder" in content
        assert "gedelegeerd_bestuurder" not in content

    def test_xbrl_directors_use_psn_m12(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "psn:m12" in content
        assert "bas:m28" in content
        assert "dcl:m27" in content

    def test_xbrl_no_directors_when_empty(self, tmp_path):
        data = self._data_with_directors()
        data["directors"] = []
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "psn:m12" not in content

    def test_xbrl_function_facts_use_str2(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._data_with_directors(), out, allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        str_facts = root.findall(".//met:str2", ns)
        texts = [f.text for f in str_facts]
        assert "bestuurder" in texts

    def test_xbrl_director_function_follows_filing_language(self, tmp_path):
        """The stored value is a language-neutral slug — the deposit must carry
        prose in the language it is filed in (a deposit filed in French must
        not carry the Dutch "bestuurder")."""
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}

        def _facts(lang: str) -> list[str]:
            out = tmp_path / f"{lang}.xbrl"
            write_xbrl(self._data_with_directors(), out, language=lang, allow_incomplete=True)
            root = ET.parse(out).getroot()
            return [f.text for f in root.findall(".//met:str2", ns)]

        fr = _facts("fr")
        assert "Administrateur" in fr
        assert "Administrateur délégué" in fr
        assert "bestuurder" not in fr

        nl = _facts("nl")
        assert "bestuurder" in nl
        assert "gedelegeerd bestuurder" in nl
        assert "Administrateur" not in nl

    def test_xbrl_director_function_nl_pins_the_nl_deposit(self, tmp_path):
        """A deposit filed in Dutch (xml:lang="nl") carries the bare slug, which
        reads as the Dutch word.  Regenerating a filed year must still
        reproduce the filed instance byte-for-byte, so the nl spelling stays
        lowercase — capitalising it is cosmetic, breaking that control is not."""
        out = tmp_path / "nl.xbrl"
        write_xbrl(self._data_with_directors(), out, language="nl", allow_incomplete=True)
        assert "Bestuurder" not in out.read_text(encoding="utf-8")

    def test_xbrl_director_function_legacy_free_text_follows_language(self, tmp_path):
        """A legacy deposit can carry the hand-typed French "Administrateur".
        It maps back onto the slug, so it renders per language — and the French
        deposit's own bytes are unchanged."""
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        data = self._data_with_directors()
        data["directors"] = [dict(data["directors"][0], function="Administrateur")]

        out_fr = tmp_path / "legacy_fr.xbrl"
        write_xbrl(data, out_fr, language="fr", allow_incomplete=True)
        assert "Administrateur" in [
            f.text for f in ET.parse(out_fr).getroot().findall(".//met:str2", ns)
        ]

        out_nl = tmp_path / "legacy_nl.xbrl"
        write_xbrl(data, out_nl, language="nl", allow_incomplete=True)
        assert "bestuurder" in [
            f.text for f in ET.parse(out_nl).getroot().findall(".//met:str2", ns)
        ]

    def test_xbrl_director_function_unknown_text_passes_through(self, tmp_path):
        """A function komptine has no slug for is the filer's own words — emitted
        verbatim, never silently substituted."""
        ns = {"met": "http://www.nbb.be/be/fr/cbso/dict/met"}
        typed = "Administrateur délégué à la gestion journalière"
        data = self._data_with_directors()
        data["directors"] = [dict(data["directors"][0], function=typed)]
        out = tmp_path / "verbatim.xbrl"
        write_xbrl(data, out, language="nl", allow_incomplete=True)
        assert typed in [f.text for f in ET.parse(out).getroot().findall(".//met:str2", ns)]

    def test_xbrl_director_address_facts(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "dcl:m7" in content
        assert "ctc:m1" in content
        assert "ctc:m2" in content
        assert "ctc:m6" in content
        assert "Kerkstraat" in content
        assert "atc:m001" in content
        assert "cty:mBE" in content
        assert "pcd:m1000" in content


class TestDirectorsIxbrl:
    def _data_with_directors(self) -> dict:
        return {
            "model": "VKT-kap",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test NV",
                "legal_form": "NV",
            },
            "identification": {
                "name": "Test NV",
                "legal_form": "NV",
            },
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "directors": [
                {
                    "name": "Jan Peeters",
                    "function": "bestuurder",
                    "start": "2020-01-01",
                    "end": "2025-12-31",
                    "street": "Kerkstraat",
                    "street_number": "10",
                    "postal_code": "1000",
                    "city": "Brussel",
                    "country": "BE",
                },
                {
                    "name": "Marie Dupont",
                    "function": "gedelegeerd_bestuurder",
                    "start": "2021-06-15",
                    "street": "Rue Haute",
                    "street_number": "5",
                    "postal_code": "1000",
                    "city": "Bruxelles",
                    "country": "BE",
                },
            ],
            "sections": {
                "3.1": {},
                "3.1_prior": {},
                "3.2": {},
                "3.2_prior": {},
                "4": {},
                "4_prior": {},
                "5": {},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_ixbrl_renders_director_table(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Bestuurders" in content
        assert "Jan Peeters" in content
        assert "Marie Dupont" in content

    def test_ixbrl_director_table_french(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data_with_directors(), out, language="fr", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Administrateurs" in content

    def test_ixbrl_directors_use_psn_m12(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert 'name="met:str2"' in content
        assert "psn:m12" in content
        assert "bas:m28" in content
        assert "dcl:m27" in content
        assert "dim:afnp" in content
        assert "dim:annp" in content

    def test_ixbrl_directors_dates_as_text(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "2020-01-01" in content
        assert "2025-12-31" in content

    def test_ixbrl_director_enum_codes_hidden_without_visible_prefix(self, tmp_path):
        """Enum codes (atc, cty, pcd) are tagged but hidden; no invented visible
        address-type prefix (the old "Woonadres" was Dutch-only and printed in
        French filings too).  Hidden means ix:hidden, not a display:none span —
        the span left the token in the text stream."""
        out = tmp_path / "test.html"
        write_ixbrl(self._data_with_directors(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Woonadres" not in content
        assert "atc:m001" in content[: content.index("</ix:hidden>")]
        assert "atc:m" not in content[content.index("</ix:header>") :]

    def test_ixbrl_director_country_display_label(self, tmp_path):
        data = self._data_with_directors()
        data["directors"] = [
            {
                "name": "Test Person",
                "function": "bestuurder",
                "street": "Teststraat",
                "postal_code": "99998",
                "city": "Musterdorf",
                "country": "DE",
            }
        ]
        out = tmp_path / "test.html"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        # The reader sees the ISO code once; the enum token stays machine-side.
        body = content[content.index("</ix:header>") :]
        assert re.search(r"<tr><td>Test Person.*?</tr>", body, re.S).group(0).count("DE") == 1
        assert "cty:mDE" in content[: content.index("</ix:hidden>")]

    def test_ixbrl_no_directors_section_when_empty(self, tmp_path):
        data = self._data_with_directors()
        data["directors"] = []
        out = tmp_path / "test.html"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "2.1 — " not in content
        assert "psn:m12" not in content


# ---------------------------------------------------------------------------
# Bilan social (section s.11.00.0.ef / s.12.00.0.cd)
# ---------------------------------------------------------------------------

# komptine storage key -> official cell code of the taxonomy template instance.
_BS11_KEY_TO_OFFICIAL: dict[str, str] = {}
for _row in ("100", "101", "102"):
    for _col in ("1", "2", "3"):
        _BS11_KEY_TO_OFFICIAL[f"{_row}{_col}"] = f"{_row}{_col}"
    _BS11_KEY_TO_OFFICIAL[f"{_row}3_prior"] = f"{_row}33"
for _row in (
    "105",
    "110",
    "111",
    "112",
    "113",
    "120",
    "1200",
    "1201",
    "1202",
    "1203",
    "121",
    "1210",
    "1211",
    "1212",
    "1213",
    "130",
    "134",
    "132",
    "133",
    "205",
    "305",
):
    _BS11_KEY_TO_OFFICIAL[f"{_row}_ft"] = f"{_row}1"
    _BS11_KEY_TO_OFFICIAL[f"{_row}_pt"] = f"{_row}2"
    _BS11_KEY_TO_OFFICIAL[f"{_row}_fte"] = f"{_row}3"
for _code in (
    "5801",
    "5802",
    "5803",
    "58031",
    "58032",
    "58033",
    "5811",
    "5812",
    "5813",
    "58131",
    "58132",
    "58133",
    "5821",
    "5822",
    "5823",
    "5831",
    "5832",
    "5833",
    "5841",
    "5842",
    "5843",
    "5851",
    "5852",
    "5853",
):
    _BS11_KEY_TO_OFFICIAL[_code] = _code


class TestBilanSocialCellMap:
    """Pin _BS11_CELLS against the taxonomy's own template instance."""

    def test_every_storage_key_matches_the_taxonomy_example(self):
        from tests.bs11_taxonomy_example import TAXONOMY_EXAMPLE_CELLS

        assert set(_BS11_KEY_TO_OFFICIAL) == set(_BS11_ALL_CODES)
        for key, official in _BS11_KEY_TO_OFFICIAL.items():
            concept, dims = _BS11_CELLS[key]
            exp_concept, exp_dims = TAXONOMY_EXAMPLE_CELLS[official]
            assert concept == exp_concept, f"{key} ({official}): {concept} != {exp_concept}"
            assert dims == exp_dims, f"{key} ({official}): {dims} != {exp_dims}"

    def test_no_extra_cells(self):
        from tests.bs11_taxonomy_example import TAXONOMY_EXAMPLE_CELLS

        officials = {_BS11_KEY_TO_OFFICIAL[k] for k in _BS11_CELLS}
        assert officials == set(TAXONOMY_EXAMPLE_CELLS)


class TestJointCommittees:
    def test_parse_normalises(self):
        assert parse_joint_committees("200") == ["200"]
        assert parse_joint_committees(" 200, 202.01 ;118 200") == ["200", "20201", "118"]
        assert parse_joint_committees("") == []
        assert parse_joint_committees(None) == []

    def test_parse_rejects_junk(self):
        with pytest.raises(ValueError):
            parse_joint_committees("CP 200")


class TestBilanSocial:
    def test_section_social_is_semi(self, db_conn):
        sections = filing_section_status(db_conn, 2025)
        sec = next(s for s in sections if s.key == "social")
        assert sec.section_type == "semi"

    def test_bilan_social_default_zeros(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025)
        s11 = data["sections"]["social"]
        assert s11["1003"] == "0.00"
        assert s11["105_ft"] == "0.00"
        assert s11["5801"] == "0.00"
        assert data["social_joint_committees"] == []

    def test_bilan_social_from_filing_data(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "social",
            {
                "1003": "5.5",
                "1013": "8000",
                "1023": "150000",
                "105_ft": "3",
                "joint_committees": "200",
            },
        )
        data = compute_annual_accounts(bnb_db, 2025)
        s11 = data["sections"]["social"]
        assert s11["1003"] == "5.50"
        assert s11["1013"] == "8000.00"
        assert s11["1023"] == "150000.00"
        assert s11["105_ft"] == "3.00"
        assert data["social_joint_committees"] == ["200"]

    def test_bilan_social_sans_objet(self, bnb_db):
        save_filing_data(bnb_db, 2025, "social", {"sans_objet": True, "1003": "5"})
        data = compute_annual_accounts(bnb_db, 2025)
        assert data["sections"]["social"]["1003"] == "0.00"
        assert data["social_joint_committees"] == []

    def test_bilan_social_prior_year(self, bnb_db):
        save_filing_data(
            bnb_db,
            2025,
            "social",
            {"1003": "5", "1003_prior": "4.5"},
        )
        data = compute_annual_accounts(bnb_db, 2025)
        s11 = data["sections"]["social"]
        assert s11["1003"] == "5.00"
        assert s11["1003_prior"] == "4.50"


class TestBilanSocialXbrl:
    def _data(self, social=None, cp=None) -> dict:
        empty = {
            k: {}
            for k in (
                "3.1",
                "3.1_prior",
                "3.2",
                "3.2_prior",
                "4",
                "4_prior",
                "5",
                "6.1.1",
                "6.1.2",
                "6.1.3",
                "capital",
                "debts",
                "results",
                "results_prior",
                "obs",
                "obs_texts",
                "related",
                "csa",
                "csa_prior",
            )
        }
        empty["social"] = social or {}
        return {
            "model": "MIC-app",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test SRL",
                "legal_form": "SRL",
            },
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "directors": [],
            "sections": empty,
            "social_joint_committees": cp or [],
            "warnings": [],
        }

    _SOCIAL = {
        "1001": "0.5",
        "1003": "0.5",
        "1011": "1840",
        "1012": "60",
        "1013": "1900",
        "1023": "41000.00",
        "105_ft": "1",
        "105_fte": "1",
        "134_ft": "1",
        "134_fte": "1",
        "205_ft": "4",
        "205_pt": "3",
        "205_fte": "5.5",
    }

    def _facts(self, path):
        tree = ET.parse(path)
        root = tree.getroot()
        xn = "{http://www.xbrl.org/2003/instance}"
        dn = "{http://xbrl.org/2006/xbrldi}"
        ctx = {}
        for c in root.findall(f"{xn}context"):
            dims = {}
            for mem in c.iter(f"{dn}explicitMember"):
                dims[mem.get("dimension").split(":")[-1]] = mem.text
            for mem in c.iter(f"{dn}typedMember"):
                for child in mem:
                    dims["typed:" + child.tag.split("}")[-1]] = child.text
            ctx[c.get("id")] = dims
        out = []
        for el in root:
            ref = el.get("contextRef")
            if ref and ctx.get(ref, {}).get("part") == "part:m8":
                out.append(
                    (
                        el.tag.split("}")[-1],
                        el.text,
                        ctx[ref],
                        el.get("unitRef"),
                        el.get("decimals"),
                    )
                )
        return out

    def test_facts_match_taxonomy_coordinates(self, tmp_path):
        from tests.bs11_taxonomy_example import TAXONOMY_EXAMPLE_CELLS

        out = tmp_path / "t.xbrl"
        write_xbrl(self._data(social=dict(self._SOCIAL)), out, allow_incomplete=True)
        facts = {}
        for name, text, dims, unit, decimals in self._facts(out):
            key = (name, tuple(sorted(dims.items())))
            facts[key] = (text, unit, decimals)
        for skey in self._SOCIAL:
            official = _BS11_KEY_TO_OFFICIAL[skey]
            exp_concept, exp_dims = TAXONOMY_EXAMPLE_CELLS[official]
            key = (exp_concept, tuple(sorted(exp_dims.items())))
            assert key in facts, f"{skey} ({official}) not emitted at expected coordinate"
            text, unit, decimals = facts[key]
            if exp_concept in ("am1", "am2"):
                assert unit == "EUR" and decimals == "2"
            else:
                assert unit == "PURE" and decimals == "5"

    def test_dec1_formatting(self, tmp_path):
        out = tmp_path / "t.xbrl"
        write_xbrl(
            self._data(social={"1003": "0.5", "205_fte": "5.5", "105_fte": "1.0"}),
            out,
            allow_incomplete=True,
        )
        texts = [t for _, t, _, _, _ in self._facts(out)]
        assert "0.5" in texts
        assert "5.5" in texts
        assert "1" in texts  # 1.0 normalises, never "1E+0"

    def test_integer_cell_rejects_fraction(self, tmp_path):
        out = tmp_path / "t.xbrl"
        with pytest.raises(ValidationError, match="1013"):
            write_xbrl(self._data(social={"1013": "1899.5"}), out, allow_incomplete=True)

    def test_negative_rejected(self, tmp_path):
        out = tmp_path / "t.xbrl"
        with pytest.raises(ValidationError, match="1023"):
            write_xbrl(self._data(social={"1023": "-1"}), out, allow_incomplete=True)

    def test_prior_period_facts(self, tmp_path):
        out = tmp_path / "t.xbrl"
        write_xbrl(
            self._data(social={"1003": "1", "1003_prior": "0.5"}), out, allow_incomplete=True
        )
        prior = [f for f in self._facts(out) if f[2].get("prd") == "prd:m2"]
        assert len(prior) == 1
        assert prior[0][1] == "0.5"

    def test_zeros_skipped_and_schema_ref_stays_a(self, tmp_path):
        out = tmp_path / "t.xbrl"
        write_xbrl(
            self._data(social={"1003": "0.00", "105_ft": "0.00"}), out, allow_incomplete=True
        )
        content = out.read_text(encoding="utf-8")
        assert "part:m8" not in content
        assert "-a.xsd" in content
        assert "-f.xsd" not in content

    def test_schema_ref_flips_to_f_with_social_data(self, tmp_path):
        out = tmp_path / "t.xbrl"
        write_xbrl(self._data(social={"1003": "1"}), out, allow_incomplete=True)
        assert "-f.xsd" in out.read_text(encoding="utf-8")

    def test_joint_committees_emission(self, tmp_path):
        out = tmp_path / "t.xbrl"
        write_xbrl(self._data(cp=["200", "218"]), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "-f.xsd" in content
        assert "<open:id>1</open:id>" in content
        assert "<open:id>2</open:id>" in content
        assert "jcc:m200" in content
        assert "jcc:m218" not in content  # not an enum member — str2 only
        assert "bas:m110" in content
        assert 'xmlns:jcc="http://www.nbb.be/be/fr/cbso/dict/dom/jcc"' in content


class TestBilanSocialIxbrl:
    def _data(self) -> dict:
        d = TestBilanSocialXbrl()._data(social=dict(TestBilanSocialXbrl._SOCIAL), cp=["200"])
        d["identification"] = {"name": "Test SRL", "legal_form": "SRL"}
        return d

    def test_ixbrl_renders_social_section(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Sociale balans" in content
        assert "1,840" in content

    def test_ixbrl_social_sub_tables(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "I.A" in content
        assert "I.B" in content
        assert "II" in content
        assert "III" in content

    def test_ixbrl_social_french(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data(), out, language="fr", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Bilan social" in content
        assert "Moyennes" in content
        assert "commissions paritaires" in content

    def test_ixbrl_social_not_rendered_when_zeros(self, tmp_path):
        data = self._data()
        data["sections"]["social"] = {"1003": "0.00", "105_ft": "0.00"}
        data["social_joint_committees"] = []
        out = tmp_path / "test.html"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Sociale balans" not in content

    def test_ixbrl_social_has_ix_tags(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(self._data(), out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:nonFraction" in content
        assert "part:m8" in content
        assert "<open:id>1</open:id>" in content


# ---------------------------------------------------------------------------
# Section 6.2 — Capital state
# ---------------------------------------------------------------------------


class TestCapitalState:
    def test_dims_complete(self):
        from komptine.bnb import _CAPITAL_CODES

        for code in _CAPITAL_CODES:
            assert code in _CAPITAL_DIMS

    def test_metric_overrides(self):
        for code in ["8721", "8722", "8731", "8732"]:
            assert code in _METRIC_OVERRIDES
            assert _METRIC_OVERRIDES[code] == "int2"

    def test_filing_data(self, bnb_db):
        save_filing_data(bnb_db, 2025, "capital", {"8721": 1000, "8722": 50})
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        assert data["sections"]["capital"]["8721"] == "1000.00"
        assert data["sections"]["capital"]["8722"] == "50.00"

    def test_xbrl_int2(self, tmp_path):
        data = TestWriteXbrl()._minimal_data()
        data["sections"]["capital"] = {"8721": "1000", "8722": "50"}
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert 'unitRef="PURE"' in content
        assert 'decimals="0"' in content

    def test_ixbrl_int2(self, tmp_path):
        data = TestWriteIxbrl()._minimal_data()
        data["sections"]["capital"] = {"8721": "1000", "8722": "50"}
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "met:int2" in content
        assert 'unitRef="PURE"' in content


# ---------------------------------------------------------------------------
# Section 6.4 — Results detail
# ---------------------------------------------------------------------------


class TestResultsDetail:
    def test_dims_complete(self):
        from komptine.bnb import _RESULTS_CODES

        for code in _RESULTS_CODES:
            assert code in _RESULTS_DIMS

    def test_signed_rubrics(self):
        from komptine.bnb import _SIGNED_RUBRICS

        assert "66" in _SIGNED_RUBRICS
        assert "6502" in _SIGNED_RUBRICS

    def test_9087_metric(self):
        assert _METRIC_OVERRIDES["9087"] == "int3"

    def test_auto_computed(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2025-01-15",
            "OD",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="abridged")
        assert "results" in data["sections"]
        assert "results_prior" in data["sections"]

    def test_xbrl_mixed_metrics(self, tmp_path):
        data = TestWriteXbrl()._minimal_data()
        data["sections"]["results"] = {
            "9087": "5",
            "76": "1000.00",
            "(76A)": "600.00",
            "(76B)": "400.00",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "int3" in content
        assert "am1" in content

    def test_ixbrl(self, tmp_path):
        data = TestWriteIxbrl()._minimal_data()
        data["sections"]["results"] = {"9087": "5", "76": "1000.00"}
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="abridged", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "met:int3" in content


# ---------------------------------------------------------------------------
# Section 9 — CSA info
# ---------------------------------------------------------------------------


class TestCSAInfo:
    def test_dims_complete(self):
        from komptine.bnb import _CSA_CODES

        for code in _CSA_CODES:
            assert code in _CSA_DIMS

    def test_section_is_semi(self):
        from komptine.bnb import _get_sections_for_schema

        secs = _get_sections_for_schema("abridged")
        sec_csa = next(s for s in secs if s[0] == "csa")
        assert sec_csa[4] == "semi"

    def test_filing_data(self, bnb_db):
        save_filing_data(bnb_db, 2025, "csa", {"9072": "50000", "9076": "10000"})
        data = compute_annual_accounts(bnb_db, 2025)
        assert data["sections"]["csa"]["9072"] == "50000.00"
        assert data["sections"]["csa"]["9076"] == "10000.00"

    def test_prior_from_prior_year(self, bnb_db):
        save_filing_data(bnb_db, 2024, "csa", {"9072": "40000"})
        data = compute_annual_accounts(bnb_db, 2025)
        assert data["sections"]["csa_prior"]["9072"] == "40000.00"

    def test_xbrl(self, tmp_path):
        data = TestWriteXbrl()._minimal_data()
        data["sections"]["csa"] = {"9072": "50000.00"}
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "50000.00" in content

    def test_ixbrl(self, tmp_path):
        data = TestWriteIxbrl()._minimal_data()
        data["sections"]["csa"] = {"9072": "50000.00"}
        out = tmp_path / "test.html"
        write_ixbrl(data, out, allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "ix:nonFraction" in content
        assert "50,000.00" in content


# ---------------------------------------------------------------------------
# Legal form (kap vs app) support — MIC-app (m87) for SRL/BV
# ---------------------------------------------------------------------------


class TestLegalFormDataStructures:
    """Verify the app variant data structures are derived correctly from kap."""

    def test_passiva_dims_app_excludes_kap_only(self):
        for rubric in _KAP_ONLY_PASSIVA_RUBRICS:
            assert rubric in _BS_PASSIVA_DIMS, f"{rubric} should be in kap dims"
            assert rubric not in _BS_PASSIVA_DIMS_APP, f"{rubric} should NOT be in app dims"

    def test_passiva_dims_app_keeps_shared_rubrics(self):
        shared = {"10/15", "10/11", "12", "13", "130/1", "14", "15", "10/49"}
        for rubric in shared:
            assert rubric in _BS_PASSIVA_DIMS_APP, f"{rubric} should be in app dims"

    def test_passiva_pcmn_app_no_kap_rubrics(self):
        for rubric in _KAP_ONLY_PASSIVA_RUBRICS:
            assert rubric not in _BS_PASSIVA_PCMN_APP

    def test_passiva_pcmn_app_apport_is_sum(self):
        assert _BS_PASSIVA_PCMN_APP["10/11"] == "sum"

    def test_passiva_pcmn_app_apport_follows_the_pcmn(self):
        # PCMN class 11: 110 Apport disponible (1100, 1109) → rubric 110,
        # 111 Apport indisponible (1110, 1119) → rubric 111, with every other
        # 11x (the header 11, 112–119) so 10/11 keeps it.  A legacy apport on
        # a capital account 10x reads as 110, as every deposit printed it (and
        # gates an unfiled year — tests/test_bnb_apport.py).
        assert _BS_PASSIVA_PCMN_APP["110"] == ["110", "10"]
        assert _BS_PASSIVA_PCMN_APP["111"] == ["11", "!110"]

    def test_passiva_pcmn_kap_share_premium_rubrics_pair_the_pcmn_leaves(self):
        # 1100/10 = primes d'émission 1100 (disponibles) + 1110 (indisponibles),
        # 1109/19 = autres 1109 + 1119 — pairs, not the ranges 1100–1110 /
        # 1109–1119 that counted 1109 and 1110 in both.
        assert _BS_PASSIVA_PCMN["1100/10"] == ["1100", "1110"]
        assert _BS_PASSIVA_PCMN["1109/19"] == ["1109", "1119"]
        assert _BS_PASSIVA_PCMN["11"] == ["11"]

    def test_passiva_sums_app_10_11_from_110_111(self):
        assert _BS_PASSIVA_SUMS_APP["10/11"] == ["110", "111"]

    def test_passiva_sums_app_130_1_excludes_130(self):
        assert "130" not in _BS_PASSIVA_SUMS_APP["130/1"]
        assert _BS_PASSIVA_SUMS_APP["130/1"] == ["1311", "1312", "1313", "1319"]

    def test_passiva_sums_app_keeps_other_sums(self):
        assert "10/15" in _BS_PASSIVA_SUMS_APP
        assert "10/49" in _BS_PASSIVA_SUMS_APP

    def test_display_passiva_app_excludes_kap_only(self):
        app_rubrics = {row[0] for row in _DISPLAY_BS_PASSIVA_APP}
        for rubric in _KAP_ONLY_PASSIVA_RUBRICS:
            assert rubric not in app_rubrics

    def test_display_passiva_app_keeps_shared(self):
        app_rubrics = {row[0] for row in _DISPLAY_BS_PASSIVA_APP}
        assert "10/15" in app_rubrics
        assert "10/11" in app_rubrics
        assert "10/49" in app_rubrics

    def test_display_passiva_app_has_110_111(self):
        app_rubrics = [row[0] for row in _DISPLAY_BS_PASSIVA_APP]
        assert "110" in app_rubrics
        assert "111" in app_rubrics
        idx = app_rubrics.index("10/11")
        assert app_rubrics[idx + 1] == "110"
        assert app_rubrics[idx + 2] == "111"

    def test_passiva_dims_app_has_110_111(self):
        assert "110" in _BS_PASSIVA_DIMS_APP
        assert "111" in _BS_PASSIVA_DIMS_APP
        # sts:m7 Disponible / sts:m5 Indisponible — per the taxonomy template
        # instance; the old sts:m3 "Souscrit" was dimensionally invalid in the
        # app hypercube (Arelle) and broke the blocking assertion
        # va_03.02.0_0003 (10/11 = 110 + 111).
        assert _BS_PASSIVA_DIMS_APP["110"]["sts"] == "sts:m7"
        assert _BS_PASSIVA_DIMS_APP["111"]["sts"] == "sts:m5"

    def test_passiva_dims_app_excludes_130(self):
        assert "130" not in _BS_PASSIVA_DIMS_APP

    def test_schema_refs_all_legal_forms(self):
        assert "m07" in _schema_ref("micro", "kap", "26.0")
        assert "m87" in _schema_ref("micro", "app", "26.0")
        assert "m01" in _schema_ref("abridged", "kap", "26.0")
        assert "m81" in _schema_ref("abridged", "app", "26.0")

    def test_model_names(self):
        assert _MODEL_NAMES[("micro", "kap")] == "MIC-kap"
        assert _MODEL_NAMES[("micro", "app")] == "MIC-app"
        assert _MODEL_NAMES[("abridged", "kap")] == "VKT-kap"
        assert _MODEL_NAMES[("abridged", "app")] == "VKT-app"

    def test_legal_form_labels(self):
        assert _LEGAL_FORM_LABELS["kap"] == "NV"
        assert _LEGAL_FORM_LABELS["app"] == "BV"


class TestComputeAnnualAccountsApp:
    """Test compute_annual_accounts with legal_form='app'."""

    def test_model_name_app(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025, legal_form="app")
        assert data["model"] == "MIC-app"
        assert data["legal_form"] == "app"

    def test_entity_legal_form_bv(self, bnb_db):
        data = compute_annual_accounts(bnb_db, 2025, legal_form="app")
        assert data["entity"]["legal_form"] == "BV"

    def test_kap_only_rubrics_absent_in_passiva(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2025-01-15",
            "OUV",
            "Capital",
            [
                JournalEntryLine(account_code="100", debit=Decimal("50000"), credit=ZERO),
                JournalEntryLine(account_code="550", debit=ZERO, credit=Decimal("50000")),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025, legal_form="app")
        passiva = data["sections"]["3.2"]
        for rubric in _KAP_ONLY_PASSIVA_RUBRICS:
            assert rubric not in passiva

    def test_apport_aggregates_in_app(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2025-01-15",
            "OUV",
            "Capital",
            [
                JournalEntryLine(account_code="100", debit=ZERO, credit=Decimal("50000")),
                JournalEntryLine(account_code="550", debit=Decimal("50000"), credit=ZERO),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025, legal_form="app")
        passiva = data["sections"]["3.2"]
        assert Decimal(passiva["10/11"]) == Decimal("50000.00")

    def test_kap_legal_form(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2025-01-15",
            "OUV",
            "Capital",
            [
                JournalEntryLine(account_code="100", debit=ZERO, credit=Decimal("50000")),
                JournalEntryLine(account_code="550", debit=Decimal("50000"), credit=ZERO),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025, legal_form="kap")
        passiva = data["sections"]["3.2"]
        assert "100" in passiva
        assert Decimal(passiva["100"]) == Decimal("50000.00")
        assert data["model"] == "MIC-kap"
        assert data["entity"]["legal_form"] == "NV"


class TestWriteXbrlApp:
    """Test XBRL output with legal_form='app'."""

    def _minimal_data_app(self) -> dict:
        return {
            "model": "MIC-app",
            "schema": "micro",
            "legal_form": "app",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test BV",
                "legal_form": "BV",
            },
            "identification": {"name": "Test BV", "legal_form": "BV"},
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "sections": {
                "3.1": {"20/58": "60000.00"},
                "3.1_prior": {},
                "3.2": {"10/49": "60000.00", "10/11": "50000.00", "14": "10000.00"},
                "3.2_prior": {},
                "4": {},
                "4_prior": {},
                "5": {},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_schema_ref_micro_app(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(
            self._minimal_data_app(), out, schema="micro", legal_form="app", allow_incomplete=True
        )
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"link": "http://www.xbrl.org/2003/linkbase", "xlink": "http://www.w3.org/1999/xlink"}
        refs = root.findall("link:schemaRef", ns)
        href = refs[0].get(f"{{{ns['xlink']}}}href")
        assert "m87-a.xsd" in href

    def test_schema_ref_abridged_app(self, tmp_path):
        data = self._minimal_data_app()
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="abridged", legal_form="app", allow_incomplete=True)
        tree = ET.parse(out)
        root = tree.getroot()
        ns = {"link": "http://www.xbrl.org/2003/linkbase", "xlink": "http://www.w3.org/1999/xlink"}
        refs = root.findall("link:schemaRef", ns)
        href = refs[0].get(f"{{{ns['xlink']}}}href")
        assert "m81-a.xsd" in href

    def test_kap_only_dims_absent(self, tmp_path):
        data = self._minimal_data_app()
        data["sections"]["3.2"]["100"] = "50000.00"
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="app", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "bas:m39" not in content
        assert "bas:m40" not in content
        assert "bas:m41" not in content

    def test_shared_dims_present(self, tmp_path):
        out = tmp_path / "test.xbrl"
        write_xbrl(
            self._minimal_data_app(), out, schema="micro", legal_form="app", allow_incomplete=True
        )
        content = out.read_text(encoding="utf-8")
        assert "bas:m38" in content

    def test_kap_legal_form_xbrl(self, tmp_path):
        data = TestWriteXbrl()._minimal_data()
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "m07-a.xsd" in content
        assert "bas:m39" in content


class TestWriteIxbrlApp:
    """Test iXBRL output with legal_form='app'."""

    def _minimal_data_app(self) -> dict:
        return TestWriteXbrlApp()._minimal_data_app()

    def test_schema_ref_micro_app(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(
            self._minimal_data_app(), out, schema="micro", legal_form="app", allow_incomplete=True
        )
        content = out.read_text(encoding="utf-8")
        assert "m87-a.xsd" in content

    def test_subtitle_nl_app(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(
            self._minimal_data_app(),
            out,
            language="nl",
            schema="micro",
            legal_form="app",
            allow_incomplete=True,
        )
        content = out.read_text(encoding="utf-8")
        assert "BV/SRL zonder kapitaal" in content

    def test_subtitle_fr_app(self, tmp_path):
        out = tmp_path / "test.html"
        write_ixbrl(
            self._minimal_data_app(),
            out,
            language="fr",
            schema="micro",
            legal_form="app",
            allow_incomplete=True,
        )
        content = out.read_text(encoding="utf-8")
        assert "SRL/BV sans capital" in content

    def test_kap_only_rubrics_not_in_table(self, tmp_path):
        data = self._minimal_data_app()
        data["sections"]["3.2"]["100"] = "50000.00"
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="micro", legal_form="app", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "bas:m39" not in content

    def test_kap_legal_form_ixbrl(self, tmp_path):
        data = TestWriteIxbrl()._minimal_data()
        out = tmp_path / "test.html"
        write_ixbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "m07-a.xsd" in content
        assert "NV/SA met kapitaal" in content


class TestAppropriationSubAccounts:
    """Appropriation must sum sub-accounts (140/141), not look for exact '14'."""

    def test_closing_14_from_sub_account_141(self, bnb_db):
        """When retained earnings live in 141 (not 14), (14) must still be correct."""
        add_account(bnb_db, "141", "Perte reportée", "equity")
        create_journal_entry(
            bnb_db,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("100000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
                JournalEntryLine("141", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-06-01",
            "OD",
            "Expense",
            [
                JournalEntryLine("6110", Decimal("10000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("10000")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        approp = result["sections"]["5"]
        # (14) = 9906 + 791/2 - 691/2 + 794 - 694/7
        # 14P should pick up the 141 opening balance
        assert Decimal(approp["14P"]) == Decimal("50000.00")
        assert Decimal(approp["(14)"]) == Decimal(approp["9906"])

    def test_14p_sums_140_and_141(self, bnb_db):
        """14P must sum both 140 and 141 sub-accounts."""
        add_account(bnb_db, "140", "Bénéfice reporté", "equity")
        add_account(bnb_db, "141", "Perte reportée", "equity")
        create_journal_entry(
            bnb_db,
            "2024-01-01",
            "OUV",
            "Prior opening",
            [
                JournalEntryLine("550", Decimal("100000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
                JournalEntryLine("140", Decimal("0"), Decimal("60000")),
                JournalEntryLine("141", Decimal("10000"), Decimal("0")),
            ],
        )
        result = compute_annual_accounts(bnb_db, 2025)
        approp = result["sections"]["5"]
        # 14P = 140 credit (60000) - 141 debit (10000) = 50000
        assert Decimal(approp["14P"]) == Decimal("50000.00")


class TestFAReconciliation:
    """FA movement table cost must reconcile with BS after VAT expansion."""

    def test_fa_nbv_matches_bs(self, bnb_db):
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "411", "TVA à récupérer", "asset")
        add_account(bnb_db, "2219", "Amort. constructions", "asset")
        create_journal_entry(
            bnb_db,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("100000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("100000")),
            ],
        )
        # Asset acquisition (gross entry: cost includes VAT)
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "ACH",
            "Building work",
            [
                JournalEntryLine("221", Decimal("12100"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("12100")),
            ],
        )
        add_asset(
            bnb_db,
            label="Building work",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("12100"),
            useful_life_years=20,
        )
        result = compute_annual_accounts(bnb_db, 2025)
        bs_22_27 = Decimal(result["sections"]["3.1"]["22/27"])
        fa_8199 = Decimal(result["sections"]["6.1.2"]["8199"])
        fa_8329 = Decimal(result["sections"]["6.1.2"]["8329"])
        fa_nbv = Decimal(result["sections"]["6.1.2"]["(22/27)"])
        assert fa_8199 - fa_8329 == bs_22_27
        assert fa_nbv == bs_22_27

    def test_fa_mva_plus_values_block_present(self, bnb_db):
        """MVA section 6.1.2 includes zero-value plus-values codes for XBRL conformance."""
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "2219", "Amort. machines", "asset")
        create_journal_entry(
            bnb_db,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("10000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("10000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "ACH",
            "Machine",
            [
                JournalEntryLine("221", Decimal("5000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("5000")),
            ],
        )
        add_asset(
            bnb_db,
            label="Machine",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("5000"),
            useful_life_years=5,
        )
        result = compute_annual_accounts(bnb_db, 2025)
        s612 = result["sections"]["6.1.2"]
        s612p = result["sections"]["6.1.2_prior"]
        for code in ("8219", "8229", "8239", "8249", "8259"):
            assert code in s612, f"MVA plus-values code {code} missing from section 6.1.2"
            assert Decimal(s612[code]) == Decimal("0")
        assert "8259P" in s612p, "MVA plus-values code 8259P missing from section 6.1.2_prior"
        assert Decimal(s612p["8259P"]) == Decimal("0")

    def test_fa_fva_plus_values_and_uncalled_blocks_present(self, bnb_db):
        """FVA section 6.1.3 includes zero-value plus-values and uncalled amounts codes."""
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "280", "Participations", "asset")
        add_account(bnb_db, "2809", "Amort. immob. financières", "asset")
        create_journal_entry(
            bnb_db,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("20000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("20000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-06-01",
            "ACH",
            "Participation",
            [
                JournalEntryLine("280", Decimal("10000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("10000")),
            ],
        )
        add_asset(
            bnb_db,
            label="Participation",
            asset_account="280",
            depreciation_account="6310",
            accumulated_account="2809",
            acquisition_date="2025-06-01",
            acquisition_cost=Decimal("10000"),
            useful_life_years=99,
            is_depreciable=False,
        )
        result = compute_annual_accounts(bnb_db, 2025)
        s613 = result["sections"]["6.1.3"]
        s613p = result["sections"]["6.1.3_prior"]
        for code in ("8415", "8425", "8435", "8445", "8455"):
            assert code in s613, f"FVA plus-values code {code} missing from section 6.1.3"
            assert Decimal(s613[code]) == Decimal("0")
        assert "8455P" in s613p, "FVA plus-values code 8455P missing from section 6.1.3_prior"
        assert Decimal(s613p["8455P"]) == Decimal("0")
        for code in ("8545", "8555"):
            assert code in s613, f"FVA uncalled code {code} missing from section 6.1.3"
            assert Decimal(s613[code]) == Decimal("0")
        assert "8555P" in s613p, "FVA uncalled code 8555P missing from section 6.1.3_prior"
        assert Decimal(s613p["8555P"]) == Decimal("0")


# ---------------------------------------------------------------------------
# Filed XBRL parser
# ---------------------------------------------------------------------------


class TestParseFiledXbrl:
    def _write_minimal_xbrl(self, tmp_path):
        """Write a minimal old-format pfs: XBRL for testing."""
        xbrl = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
            'xmlns:pfs="http://www.nbb.be/be/fr/pfs/ci/2021-01-01">'
            '<xbrli:context id="I0">'
            "<xbrli:entity>"
            '<xbrli:identifier scheme="http://www.fgov.be">BE0123456789</xbrli:identifier>'
            "</xbrli:entity>"
            "<xbrli:period><xbrli:instant>2020-12-31</xbrli:instant></xbrli:period>"
            "</xbrli:context>"
            '<xbrli:context id="I1">'
            "<xbrli:entity>"
            '<xbrli:identifier scheme="http://www.fgov.be">BE0123456789</xbrli:identifier>'
            "</xbrli:entity>"
            "<xbrli:period><xbrli:instant>2019-12-31</xbrli:instant></xbrli:period>"
            "</xbrli:context>"
            '<xbrli:context id="D0">'
            "<xbrli:entity>"
            '<xbrli:identifier scheme="http://www.fgov.be">BE0123456789</xbrli:identifier>'
            "</xbrli:entity>"
            "<xbrli:period>"
            "<xbrli:startDate>2020-01-01</xbrli:startDate>"
            "<xbrli:endDate>2020-12-31</xbrli:endDate>"
            "</xbrli:period>"
            "</xbrli:context>"
            '<xbrli:unit id="U-EUR"><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit>'
            '<pfs:Assets contextRef="I0" decimals="INF" unitRef="U-EUR">1000.50</pfs:Assets>'
            '<pfs:Assets contextRef="I1" decimals="INF" unitRef="U-EUR">900.00</pfs:Assets>'
            '<pfs:CashBankHand contextRef="I0" decimals="INF"'
            ' unitRef="U-EUR">500.25</pfs:CashBankHand>'
            '<pfs:Equity contextRef="I0" decimals="INF"'
            ' unitRef="U-EUR">800.00</pfs:Equity>'
            '<pfs:AccumulatedProfitsLosses contextRef="I0"'
            ' decimals="INF" unitRef="U-EUR">'
            "-200.00</pfs:AccumulatedProfitsLosses>"
            '<pfs:GrossOperatingMargin contextRef="D0"'
            ' decimals="INF" unitRef="U-EUR">'
            "100.50</pfs:GrossOperatingMargin>"
            '<pfs:OperatingProfitLoss contextRef="D0"'
            ' decimals="INF" unitRef="U-EUR">'
            "80.25</pfs:OperatingProfitLoss>"
            '<pfs:GainLossPeriod contextRef="D0"'
            ' decimals="INF" unitRef="U-EUR">'
            "50.30</pfs:GainLossPeriod>"
            "</xbrli:xbrl>"
        )
        path = tmp_path / "test-filing.xbrl"
        path.write_text(xbrl, encoding="utf-8")
        return path

    def test_extracts_current_year(self, tmp_path):
        path = self._write_minimal_xbrl(tmp_path)
        result = parse_filed_xbrl(path)
        assert result["source_year"] == 2020

    def test_extracts_assets(self, tmp_path):
        path = self._write_minimal_xbrl(tmp_path)
        result = parse_filed_xbrl(path)
        assert result["assets"]["20/58"] == "1000.50"
        assert result["assets"]["54/58"] == "500.25"

    def test_extracts_passiva(self, tmp_path):
        path = self._write_minimal_xbrl(tmp_path)
        result = parse_filed_xbrl(path)
        assert result["passiva"]["10/15"] == "800.00"
        assert result["passiva"]["14"] == "-200.00"

    def test_extracts_pnl(self, tmp_path):
        path = self._write_minimal_xbrl(tmp_path)
        result = parse_filed_xbrl(path)
        assert result["pnl"]["9900"] == "100.50"
        assert result["pnl"]["9901"] == "80.25"
        assert result["pnl"]["9904"] == "50.30"

    def test_ignores_prior_year_context(self, tmp_path):
        """Only I0 (current year) values should be extracted, not I1 (prior)."""
        path = self._write_minimal_xbrl(tmp_path)
        result = parse_filed_xbrl(path)
        assert result["assets"]["20/58"] == "1000.50"


class TestPriorOverride:
    def test_prior_override_replaces_db_values(self, bnb_db):
        """When prior_override filing data exists, prior sections use it."""
        override = {
            "source_year": 2024,
            "assets": {"20/58": "999.99", "54/58": "500.00"},
            "passiva": {"10/49": "999.99", "14": "-100.00"},
            "pnl": {"9901": "50.00", "9904": "30.00"},
        }
        save_filing_data(bnb_db, 2025, "prior_override", override)
        result = compute_annual_accounts(bnb_db, 2025)
        assert result["sections"]["3.1_prior"]["20/58"] == "999.99"
        assert result["sections"]["3.2_prior"]["14"] == "-100.00"
        assert result["sections"]["4_prior"]["9901"] == "50.00"

    def test_prior_override_affects_14p(self, bnb_db):
        """14P in appropriation should use the overridden prior account 14."""
        override = {
            "source_year": 2024,
            "assets": {},
            "passiva": {"14": "-777.77"},
            "pnl": {},
        }
        save_filing_data(bnb_db, 2025, "prior_override", override)
        result = compute_annual_accounts(bnb_db, 2025)
        assert result["sections"]["5"]["14P"] == "-777.77"

    def test_no_override_uses_db(self, bnb_db):
        """Without prior_override, prior sections come from the DB as usual."""
        result = compute_annual_accounts(bnb_db, 2025)
        assert result["sections"]["3.1_prior"] is not None


class TestTaxonomyVersion:
    """Tests for taxonomy version selection and XBRL output versioning."""

    def test_version_for_year_pre_2024(self):
        from komptine.bnb import _taxonomy_version_for_year

        assert _taxonomy_version_for_year(2021) == "23.0"
        assert _taxonomy_version_for_year(2023) == "23.0"

    def test_version_for_year_post_2024(self):
        from komptine.bnb import _taxonomy_version_for_year

        # FY2024 must use 25.0.x; FY2025 and later use 26.0
        assert _taxonomy_version_for_year(2024) == "25.0"
        assert _taxonomy_version_for_year(2025) == "26.0"
        assert _taxonomy_version_for_year(2026) == "26.0"

    def test_schema_ref_v23(self):
        from komptine.bnb import _schema_ref

        ref = _schema_ref("micro", "kap", "23.0")
        assert ref == "http://www.nbb.be/be/fr/cbso/fws/23.0/mod/m07/m07-a.xsd"

    def test_schema_ref_v26(self):
        from komptine.bnb import _schema_ref

        ref = _schema_ref("micro", "kap", "26.0")
        assert ref == "http://www.nbb.be/be/fr/cbso/fws/26.0/mod/m07/m07-a.xsd"

    def test_enum_namespaces_versioned(self):
        from komptine.bnb import _enum_namespaces

        ns23 = _enum_namespaces("23.0")
        assert ns23["atc-enum"] == "http://www.nbb.be/be/fr/cbso/23.0/enum/atc-enum"
        assert ns23["lgf-enum"] == "http://www.nbb.be/be/fr/cbso/23.0/enum/lgf-enum"
        assert ns23["atc"] == "http://www.nbb.be/be/fr/cbso/dict/dom/atc"

    def test_xbrl_uses_v23_for_fy2021(self, tmp_path):
        from collections import defaultdict

        from komptine.bnb import write_xbrl

        data = {
            "entity": {"enterprise_number": ENTERPRISE_NUMBER, "name": "Test"},
            "financial_year": {"from": "2021-01-01", "to": "2021-12-31"},
            "sections": defaultdict(dict),
            "identification": {"legal_form": "NV"},
            "model": "MIC-kap",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "fws/23.0/mod/m07/m07-a.xsd" in content
        assert "26.0" not in content

    def test_xbrl_uses_v25_for_fy2024(self, tmp_path):
        from collections import defaultdict

        from komptine.bnb import write_xbrl

        data = {
            "entity": {"enterprise_number": ENTERPRISE_NUMBER, "name": "Test"},
            "financial_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "sections": defaultdict(dict),
            "identification": {"legal_form": "NV"},
            "model": "MIC-kap",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "fws/25.0/mod/m07/m07-a.xsd" in content
        assert "fws/26.0" not in content
        assert "fws/23.0" not in content

    def test_explicit_version_override(self, tmp_path):
        from collections import defaultdict

        from komptine.bnb import write_xbrl

        data = {
            "entity": {"enterprise_number": ENTERPRISE_NUMBER, "name": "Test"},
            "financial_year": {"from": "2021-01-01", "to": "2021-12-31"},
            "sections": defaultdict(dict),
            "identification": {},
            "model": "MIC-kap",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(
            data,
            out,
            schema="micro",
            legal_form="kap",
            taxonomy_version="26.0",
            allow_incomplete=True,
        )
        content = out.read_text(encoding="utf-8")
        assert "fws/26.0/mod/m07/m07-a.xsd" in content

    def test_legal_form_emitted_as_lgf_enum(self, tmp_path):
        from collections import defaultdict

        from komptine.bnb import write_xbrl

        data = {
            "entity": {"enterprise_number": ENTERPRISE_NUMBER, "name": "Test"},
            "financial_year": {"from": "2021-01-01", "to": "2021-12-31"},
            "sections": defaultdict(dict),
            "identification": {"legal_form": "NV"},
            "model": "MIC-kap",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "lgf:m014" in content
        assert "lgf-enum" in content

    @pytest.mark.parametrize(
        "label,expected_code",
        [
            ("Naamloze vennootschap", "lgf:m014"),
            ("Besloten vennootschap", "lgf:m610"),
            ("Société anonyme", "lgf:m014"),
            ("nv", "lgf:m014"),
            ("BVBA", "lgf:m610"),
        ],
    )
    def test_legal_form_full_name_resolves_to_enum(self, tmp_path, label, expected_code):
        """Full Dutch/French legal form names must resolve to lgf-enum codes."""
        from collections import defaultdict

        from komptine.bnb import write_xbrl

        data = {
            "entity": {"enterprise_number": ENTERPRISE_NUMBER, "name": "Test"},
            "financial_year": {"from": "2021-01-01", "to": "2021-12-31"},
            "sections": defaultdict(dict),
            "identification": {"legal_form": label},
            "model": "MIC-kap",
        }
        out = tmp_path / "test.xbrl"
        write_xbrl(data, out, schema="micro", legal_form="kap", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert expected_code in content
        assert "lgf-enum" in content


class TestFAMovementsPostOuvYear:
    """FA movement schedule must stay assertion-consistent AFTER the OUV year.

    The depreciation override anchors openings on the cumulative trial balance,
    not a year-scoped one (OUV only): the year after the OUV year a prior-year
    dotation OD stays in both the opening and the closing accumulated, and
    assets disposed in a prior year stay out of the opening acquisition value.
    """

    @pytest.fixture
    def fa_db(self, bnb_db):
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "241", "Kantoormaterieel", "asset")
        add_account(bnb_db, "2419", "Amort. kantoormaterieel", "asset")
        add_account(bnb_db, "2119", "Amort. software", "asset")
        add_account(bnb_db, "6302", "Afschrijvingen MVA", "expense")
        # OUV (2024 = first komptine year): carry-over laptop pool at cost 1000
        # with 400 accumulated from the prior system.
        create_journal_entry(
            bnb_db,
            "2024-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("241", Decimal("1000"), Decimal("0")),
                JournalEntryLine("2419", Decimal("0"), Decimal("400")),
                JournalEntryLine("550", Decimal("400"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("1000")),
            ],
        )
        # The 2024 dotation OD and the 2025 one.
        create_journal_entry(
            bnb_db,
            "2024-12-31",
            "OD",
            "Dotation 2024",
            [
                JournalEntryLine("6302", Decimal("300"), Decimal("0")),
                JournalEntryLine("2419", Decimal("0"), Decimal("300")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-12-31",
            "OD",
            "Dotation 2025",
            [
                JournalEntryLine("6302", Decimal("150"), Decimal("0")),
                JournalEntryLine("2419", Decimal("0"), Decimal("150")),
            ],
        )
        # Carry-over pool: prior covers through 2024 (OUV 400 + 2024 OD 300).
        add_asset(
            bnb_db,
            label="Laptop pool",
            asset_account="241",
            depreciation_account="6302",
            accumulated_account="2419",
            acquisition_date="2022-06-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=6,
            depreciation_rate=Decimal("15"),
            prior_accumulated_depreciation=Decimal("700"),
            prior_accumulated_through_year=2024,
        )
        # Radié software: non-depreciable, disposed during the OUV year.
        # No GL lines on 211/2119 (register-only group).
        add_asset(
            bnb_db,
            label="Radied ERP",
            asset_account="211",
            depreciation_account="6300",
            accumulated_account="2119",
            acquisition_date="2023-01-01",
            acquisition_cost=Decimal("500"),
            useful_life_years=5,
            is_depreciable=False,
        )
        from komptine.fixed_assets import update_asset

        update_asset(bnb_db, 2, disposal_date="2024-06-30")
        return bnb_db

    def test_ouv_year_unchanged(self, fa_db):
        """The OUV year itself keeps its filed-style figures."""
        result = compute_annual_accounts(fa_db, 2024)
        s612 = result["sections"]["6.1.2"]
        s612p = result["sections"]["6.1.2_prior"]
        assert Decimal(s612p["8199P"]) == Decimal("1000.00")
        assert Decimal(s612p["8329P"]) == Decimal("400.00")
        assert Decimal(s612["8279"]) == Decimal("300.00")
        assert Decimal(s612["8329"]) == Decimal("700.00")
        s611 = result["sections"]["6.1.1"]
        s611p = result["sections"]["6.1.1_prior"]
        # Disposed-in-year asset flows through the schedule that year.
        assert Decimal(s611p["8059P"]) == Decimal("500.00")
        assert Decimal(s611["8039"]) == Decimal("500.00")
        assert Decimal(s611["8059"]) == Decimal("0.00")

    def test_post_ouv_year_openings_carry_booked_ods(self, fa_db):
        """Year after OUV: opening = OUV + prior-year OD; closing cumulative."""
        result = compute_annual_accounts(fa_db, 2025)
        s612 = result["sections"]["6.1.2"]
        s612p = result["sections"]["6.1.2_prior"]
        assert Decimal(s612p["8329P"]) == Decimal("700.00"), "opening must include the 2024 OD"
        assert Decimal(s612["8279"]) == Decimal("150.00")
        assert Decimal(s612["8329"]) == Decimal("850.00"), "closing must be cumulative GL"
        # Legal assertion 22/27 = 8199 + 8259 - 8329 must hold against the BS.
        bs_22_27 = Decimal(result["sections"]["3.1"]["22/27"])
        assert Decimal(s612["8199"]) + Decimal(s612["8259"]) - Decimal(s612["8329"]) == bs_22_27

    def test_prior_disposed_asset_stays_out(self, fa_db):
        """An asset disposed in a prior year never re-enters the schedule."""
        result = compute_annual_accounts(fa_db, 2025)
        s611 = result["sections"]["6.1.1"]
        s611p = result["sections"]["6.1.1_prior"]
        assert Decimal(s611p.get("8059P", "0")) == Decimal("0.00")
        assert Decimal(s611["8039"]) == Decimal("0.00")
        assert Decimal(s611["8059"]) == Decimal("0.00")


# ---------------------------------------------------------------------------
# Identification completeness guard + carry-forward auto-fill
# ---------------------------------------------------------------------------


def _complete_identification() -> dict:
    return {
        "name": "Test NV",
        "legal_form": "NV",
        "street": "Rue de la Loi",
        "street_number": "16",
        "postal_code": "1000",
        "city": "Bruxelles",
        "country": "BE",
        "court": "Tribunal de l'entreprise de Bruxelles",
        "deposit_date": "2024-06-30",
        "approval_date": "2025-06-30",
    }


def _complete_director() -> dict:
    return {
        "first_name": "Jan",
        "last_name": "Peeters",
        "street": "Kerkstraat",
        "street_number": "5",
        "postal_code": "1000",
        "city": "Brussel",
        "country": "BE",
    }


def _seed_company_info(conn) -> None:
    conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Test NV')")
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', 'BE0123456789')"
    )


class TestBnbIdentificationStatus:
    def test_complete(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        save_filing_data(db_conn, 2025, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
        status = bnb_identification_status(db_conn, 2025)
        assert isinstance(status, IdentificationStatus)
        assert status.is_complete is True
        assert status.missing == []
        assert status.company_info_ok is True

    def test_first_fiscal_year_needs_no_prior(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        status = bnb_identification_status(db_conn, 2025, fy_start="2024-09-01")
        assert status.is_complete is True

    def test_missing_court_surfaces(self, db_conn):
        _seed_company_info(db_conn)
        ident = _complete_identification()
        ident["court"] = ""
        save_filing_data(db_conn, 2025, "identification", ident)
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        status = bnb_identification_status(db_conn, 2025)
        assert status.is_complete is False
        assert "identification.court" in status.missing

    def test_each_missing_ident_field_surfaces(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        for field in (
            "street",
            "street_number",
            "postal_code",
            "city",
            "country",
            "court",
            "deposit_date",
            "approval_date",
        ):
            ident = _complete_identification()
            ident[field] = ""
            save_filing_data(db_conn, 2025, "identification", ident)
            status = bnb_identification_status(db_conn, 2025)
            assert f"identification.{field}" in status.missing

    def test_missing_director_address_surfaces(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        director = _complete_director()
        director["street"] = ""
        save_filing_data(db_conn, 2025, "2.1", {"directors": [director]})
        status = bnb_identification_status(db_conn, 2025)
        assert "director #1: street" in status.missing

    def test_no_director_surfaces(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        save_filing_data(db_conn, 2025, "2.1", {"directors": []})
        status = bnb_identification_status(db_conn, 2025)
        assert any("administrateur" in m for m in status.missing)

    def test_missing_prior_override_surfaces(self, db_conn):
        _seed_company_info(db_conn)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        status = bnb_identification_status(db_conn, 2025)
        assert "prior_override (année N-1)" in status.missing

    def test_missing_company_info(self, db_conn):
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        status = bnb_identification_status(db_conn, 2025)
        assert status.company_info_ok is False
        assert "company_info.name" in status.missing

    def test_enterprise_number_from_vat(self, db_conn):
        db_conn.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', 'Test NV')"
        )
        db_conn.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', 'BE0123456789')"
        )
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        save_filing_data(db_conn, 2025, "prior_override", {"a": 1})
        status = bnb_identification_status(db_conn, 2025)
        assert status.company_info_ok is True


class TestWriteXbrlGuard:
    def _complete_data(self) -> dict:
        return {
            "model": "VKT-kap",
            "entity": {
                "enterprise_number": "0123456789",
                "name": "Test NV",
                "legal_form": "NV",
            },
            "identification": _complete_identification(),
            "directors": [_complete_director()],
            "first_fiscal_year": False,
            "prior_year_identical": True,
            "financial_year": {"from": "2025-01-01", "to": "2025-12-31"},
            "prior_year": {"from": "2024-01-01", "to": "2024-12-31"},
            "sections": {
                "3.1": {"20/58": "60000.00"},
                "3.1_prior": {"20/58": "50000.00"},
                "3.2": {"10/49": "60000.00", "100": "50000.00", "14": "10000.00"},
                "3.2_prior": {"10/49": "50000.00"},
                "4": {"9905": "10000.00", "70": "30000.00", "62": "20000.00"},
                "4_prior": {},
                "5": {"(9905)": "10000.00", "9906": "10000.00"},
                "6.1.1": {},
                "6.1.2": {},
                "6.1.3": {},
                "capital": {},
                "debts": {},
                "results": {},
                "results_prior": {},
                "obs": {},
                "obs_texts": {},
                "related": {},
                "csa": {},
                "csa_prior": {},
            },
            "warnings": [],
        }

    def test_complete_data_emits(self, tmp_path):
        out = tmp_path / "ok.xbrl"
        write_xbrl(self._complete_data(), out)
        assert out.exists()
        content = out.read_text(encoding="utf-8")
        assert "Rue de la Loi" in content
        assert "Peeters" in content

    def test_incomplete_raises(self, tmp_path):
        data = self._complete_data()
        data["identification"]["court"] = ""
        out = tmp_path / "bad.xbrl"
        with pytest.raises(ValidationError) as exc:
            write_xbrl(data, out)
        assert "identification.court" in str(exc.value)

    def test_the_readable_version_meets_the_same_check(self, tmp_path):
        """The iXBRL holds the same accounts: it is refused where the XBRL is."""
        out = tmp_path / "accounts.html"
        write_ixbrl(self._complete_data(), out)
        assert "Peeters" in out.read_text(encoding="utf-8")

        data = self._complete_data()
        data["identification"]["court"] = ""
        bad = tmp_path / "bad.html"
        with pytest.raises(ValidationError) as exc:
            write_ixbrl(data, bad)
        assert "identification.court" in str(exc.value)
        assert not bad.exists()

    def test_missing_directors_raises(self, tmp_path):
        data = self._complete_data()
        data["directors"] = []
        out = tmp_path / "bad.xbrl"
        with pytest.raises(ValidationError):
            write_xbrl(data, out)

    def test_missing_prior_raises(self, tmp_path):
        data = self._complete_data()
        data["prior_year_identical"] = False
        out = tmp_path / "bad.xbrl"
        with pytest.raises(ValidationError) as exc:
            write_xbrl(data, out)
        assert "prior_override" in str(exc.value)

    def test_first_fiscal_year_no_prior_ok(self, tmp_path):
        data = self._complete_data()
        data["first_fiscal_year"] = True
        data["prior_year_identical"] = None
        out = tmp_path / "ok.xbrl"
        write_xbrl(data, out)
        assert out.exists()

    def test_allow_incomplete_bypasses(self, tmp_path):
        data = self._complete_data()
        data["identification"]["court"] = ""
        data["directors"] = []
        out = tmp_path / "bypass.xbrl"
        write_xbrl(data, out, allow_incomplete=True)
        assert out.exists()


class TestCarryForward:
    def test_load_identification_own_year(self, db_conn):
        own = _complete_identification()
        save_filing_data(db_conn, 2025, "identification", own)
        assert load_identification(db_conn, 2025) == own

    def test_load_identification_inherits_prior(self, db_conn):
        prior = _complete_identification()
        save_filing_data(db_conn, 2024, "identification", prior)
        # Carried forward MINUS the annual approval_date (stripped on fallback).
        assert load_identification(db_conn, 2025) == {
            k: v for k, v in prior.items() if k != "approval_date"
        }

    def test_carried_identity_flags_annual_approval_date(self, bnb_db):
        # A fresh year inheriting a prior identity must still be flagged
        # incomplete for the AG approval date (the one genuinely-annual field),
        # so the guard never treats a carried identity as ready to file.
        save_filing_data(bnb_db, 2024, "identification", _complete_identification())
        save_filing_data(bnb_db, 2024, "2.1", {"directors": [_complete_director()]})
        save_filing_data(bnb_db, 2024, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
        save_filing_data(bnb_db, 2025, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
        assert load_identification(bnb_db, 2025).get("approval_date") in (None, "")
        status = bnb_identification_status(bnb_db, 2025)
        assert "identification.approval_date" in status.missing
        assert not status.is_complete

    def test_load_identification_own_wins_over_prior(self, db_conn):
        save_filing_data(db_conn, 2024, "identification", {"street": "Old"})
        own = _complete_identification()
        save_filing_data(db_conn, 2025, "identification", own)
        assert load_identification(db_conn, 2025) == own

    def test_load_directors_inherits_prior(self, db_conn):
        d = {"directors": [_complete_director()]}
        save_filing_data(db_conn, 2024, "2.1", d)
        assert load_directors(db_conn, 2025) == d

    def test_load_identification_none(self, db_conn):
        assert load_identification(db_conn, 2025) is None

    def test_compute_inherits_identity(self, bnb_db):
        save_filing_data(bnb_db, 2024, "identification", _complete_identification())
        save_filing_data(bnb_db, 2024, "2.1", {"directors": [_complete_director()]})
        data = compute_annual_accounts(bnb_db, 2025)
        assert data["identification"]["street"] == "Rue de la Loi"
        assert data["identification"]["court"].startswith("Tribunal")
        assert data["directors"][0]["last_name"] == "Peeters"

    def test_compute_own_year_unchanged(self, bnb_db):
        save_filing_data(bnb_db, 2025, "identification", _complete_identification())
        data = compute_annual_accounts(bnb_db, 2025)
        assert data["identification"]["city"] == "Bruxelles"


class TestSeedIdentificationFromPrior:
    def test_copies_prior(self, db_conn):
        save_filing_data(db_conn, 2024, "identification", _complete_identification())
        save_filing_data(db_conn, 2024, "2.1", {"directors": [_complete_director()]})
        result = seed_identification_from_prior(db_conn, 2025, username="tester")
        assert result["identification"] == "copied"
        assert result["directors"] == "copied"
        assert load_filing_data(db_conn, 2025, "identification")["street"] == "Rue de la Loi"
        assert load_filing_data(db_conn, 2025, "2.1")["directors"][0]["last_name"] == "Peeters"

    def test_noop_when_present(self, db_conn):
        own = _complete_identification()
        save_filing_data(db_conn, 2025, "identification", own)
        result = seed_identification_from_prior(db_conn, 2025, username="tester")
        assert result["identification"] == "already_present"
        assert load_filing_data(db_conn, 2025, "identification") == own

    def test_reports_none_when_no_prior(self, db_conn):
        result = seed_identification_from_prior(db_conn, 2025, username="tester")
        assert result["identification"] == "none"
        assert result["directors"] == "none"


class TestEnsurePriorOverride:
    def test_first_fiscal_year_noop(self, bnb_db):
        result = ensure_prior_override(bnb_db, 2025, fy_start="2024-09-01")
        assert result["action"] == "first_fiscal_year"
        assert load_filing_data(bnb_db, 2025, "prior_override") is None

    def test_already_present_noop(self, bnb_db):
        save_filing_data(bnb_db, 2025, "prior_override", {"assets": {}, "passiva": {}, "pnl": {}})
        result = ensure_prior_override(bnb_db, 2025)
        assert result["action"] == "already_present"

    def test_derives_from_prior(self, bnb_db):
        create_journal_entry(
            bnb_db,
            "2024-01-01",
            "OUV",
            "Opening prior",
            [
                JournalEntryLine("550", Decimal("30000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("30000")),
            ],
        )
        result = ensure_prior_override(bnb_db, 2025)
        assert result["action"] == "derived"
        assert any("provisional" in w for w in result["warnings"])
        override = load_filing_data(bnb_db, 2025, "prior_override")
        assert override is not None
        assert Decimal(override["assets"]["20/58"]) == Decimal("30000.00")


# ---------------------------------------------------------------------------
# Derived filing window (default_fy_start) — long first exercise
# ---------------------------------------------------------------------------


class TestWrongSideReclass:
    """Mirror of present_balance_sheet rule 3: wrong-side rows gross up both
    sides of the deposit instead of netting inside an unrelated rubric."""

    def _book(self, conn, date, code_debit, code_credit, amount):
        create_journal_entry(
            conn,
            date,
            "OD",
            f"{code_debit}/{code_credit}",
            [
                JournalEntryLine(code_debit, Decimal(amount), Decimal("0")),
                JournalEntryLine(code_credit, Decimal("0"), Decimal(amount)),
            ],
        )

    def test_credit_balance_asset_moves_to_47_48(self, bnb_db):
        add_account(bnb_db, "510", "Placement de trésorerie", "asset")
        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        # spend below zero on the placement: 510 ends at a 500 CREDIT
        self._book(bnb_db, "2025-06-01", "6110", "510", "500")
        data = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = data["sections"]["3.1"], data["sections"]["3.2"]
        assert Decimal(s31["50/53"]) == Decimal("0.00")  # not netted at -500
        assert Decimal(s32["47/48"]) == Decimal("500.00")  # grossed up as a debt
        assert Decimal(s31["20/58"]) == Decimal(s32["10/49"])

    def test_debit_balance_liability_moves_to_41(self, bnb_db):
        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        # overpay a supplier: 440 ends at a 300 DEBIT (a receivable)
        self._book(bnb_db, "2025-06-01", "440", "550", "300")
        data = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = data["sections"]["3.1"], data["sections"]["3.2"]
        assert Decimal(s32["440/4"]) == Decimal("0.00")
        assert Decimal(s31["41"]) == Decimal("300.00")
        assert Decimal(s31["20/58"]) == Decimal(s32["10/49"])

    def test_family_member_short_compensates_when_net_positive(self, bnb_db):
        # 51001 (USD leg) short, 51002 (GBP leg) long, family nets positive:
        # ONE account split by currency — the short compensates inside rubric
        # 50/53 and nothing moves to the passiva.
        add_account(bnb_db, "51001", "USD placement", "asset")
        add_account(bnb_db, "51002", "GBP placement", "asset")
        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        self._book(bnb_db, "2025-02-01", "51002", "550", "1000")
        self._book(bnb_db, "2025-06-01", "6110", "51001", "300")
        data = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = data["sections"]["3.1"], data["sections"]["3.2"]
        assert Decimal(s31["50/53"]) == Decimal("700.00")  # netted family
        assert Decimal(s32["47/48"]) == Decimal("0.00")
        assert Decimal(s31["20/58"]) == Decimal(s32["10/49"])

    def test_family_net_negative_moves_as_one_debt(self, bnb_db):
        add_account(bnb_db, "51001", "USD placement", "asset")
        add_account(bnb_db, "51002", "GBP placement", "asset")
        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        self._book(bnb_db, "2025-02-01", "51002", "550", "100")
        self._book(bnb_db, "2025-06-01", "6110", "51001", "900")
        data = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = data["sections"]["3.1"], data["sections"]["3.2"]
        assert Decimal(s31["50/53"]) == Decimal("0.00")  # whole family out
        assert Decimal(s32["47/48"]) == Decimal("800.00")  # the NET, once
        assert Decimal(s31["20/58"]) == Decimal(s32["10/49"])

    def test_natural_side_rows_are_untouched(self, bnb_db):
        add_account(bnb_db, "510", "Placement de trésorerie", "asset")
        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        self._book(bnb_db, "2025-03-01", "510", "550", "700")
        before = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = before["sections"]["3.1"], before["sections"]["3.2"]
        assert Decimal(s31["50/53"]) == Decimal("700.00")
        assert Decimal(s32["47/48"]) == Decimal("0.00")

    @pytest.mark.parametrize(
        "scenario",
        ["asset_in_credit", "liability_in_debit", "intercompany_cc_in_credit", "family_net_short"],
    )
    def test_the_balance_sheet_komptine_shows_is_the_one_it_files(self, bnb_db, scenario):
        """reports.filed_balance_sheet — what every surface shows — must total
        exactly what the deposit totals. Two implementations of the same
        non-compensation moves (row level for display, rubric level for the
        XBRL): this pins them together, an intercompany current account in
        credit included."""
        from komptine.reports import balance_sheet, filed_balance_sheet

        self._book(bnb_db, "2025-01-01", "550", "100", "10000")
        if scenario == "asset_in_credit":
            add_account(bnb_db, "510", "Placement de trésorerie", "asset")
            self._book(bnb_db, "2025-06-01", "6110", "510", "500")
        elif scenario == "liability_in_debit":
            self._book(bnb_db, "2025-06-01", "440", "550", "300")
        elif scenario == "intercompany_cc_in_credit":
            add_account(bnb_db, "4165", "C/C Beta SRL", "asset")
            self._book(bnb_db, "2025-06-01", "550", "4165", "2500.00")
        else:
            add_account(bnb_db, "51001", "USD placement", "asset")
            add_account(bnb_db, "51002", "GBP placement", "asset")
            self._book(bnb_db, "2025-02-01", "51002", "550", "100")
            self._book(bnb_db, "2025-06-01", "6110", "51001", "900")

        filed = compute_annual_accounts(bnb_db, 2025)["sections"]["3.1"]["20/58"]
        shown = filed_balance_sheet(bnb_db, "2025-12-31")
        assert shown.total_assets == Decimal(filed)
        assert shown.total_liabilities_equity == Decimal(filed)
        if scenario != "family_net_short":  # a compensating family nets in both
            assert balance_sheet(bnb_db, "2025-12-31").total_assets != Decimal(filed)


class TestContraAccountsStayPut:
    """One contra predicate (accounts.is_contra_account) drives both wrong-side
    rules: a write-down or depreciation contra keeps its natural credit under
    its asset, while every other wrong-signed row — class 2 included — is
    reclassified by sign."""

    def _book(self, conn, date, code_debit, code_credit, amount):
        create_journal_entry(
            conn,
            date,
            "OD",
            f"{code_debit}/{code_credit}",
            [
                JournalEntryLine(code_debit, Decimal(amount), Decimal("0")),
                JournalEntryLine(code_credit, Decimal("0"), Decimal(amount)),
            ],
        )

    def _scenario(self, conn, scenario: str) -> None:
        self._book(conn, "2025-01-01", "550", "100", "10000")
        if scenario == "349":
            add_account(conn, "340", "Marchandises - valeur d'acquisition", "asset")
            add_account(conn, "349", "Marchandises - réductions de valeur actées (-)", "asset")
            add_account(conn, "6310", "Dotation réductions de valeur stocks", "expense")
            self._book(conn, "2025-02-01", "340", "550", "2000")
            self._book(conn, "2025-12-31", "6310", "349", "500")
        elif scenario == "409":
            add_account(conn, "409", "Réductions de valeur créances commerciales (-)", "asset")
            add_account(conn, "6340", "Dotation réductions de valeur créances", "expense")
            self._book(conn, "2025-03-01", "400", "700", "1000")
            self._book(conn, "2025-12-31", "6340", "409", "400")
        elif scenario == "2409":
            add_account(conn, "2400", "Mobilier de bureau", "asset")
            add_account(conn, "2409", "Amortissements actés sur mobilier (-)", "asset")
            add_account(conn, "6302", "Dotation amort. immobilisations corporelles", "expense")
            self._book(conn, "2025-02-01", "2400", "550", "1000")
            self._book(conn, "2025-12-31", "6302", "2409", "300")
        else:  # a receivable on an affiliated company that turned into a debt
            add_account(conn, "2810", "Créances sur des entreprises liées", "asset")
            self._book(conn, "2025-02-01", "2810", "550", "1000")
            self._book(conn, "2025-06-01", "550", "2810", "1500")

    @pytest.mark.parametrize(
        "scenario,rubric,stays,moved",
        [
            ("349", "30/36", "1500.00", "0.00"),
            ("409", "40", "600.00", "0.00"),
            ("2409", "24", "700.00", "0.00"),
            ("2810", "28", "0.00", "500.00"),
        ],
    )
    def test_contra_kept_other_class_2_reclassified(self, bnb_db, scenario, rubric, stays, moved):
        from komptine.reports import filed_balance_sheet

        self._scenario(bnb_db, scenario)
        data = compute_annual_accounts(bnb_db, 2025)
        s31, s32 = data["sections"]["3.1"], data["sections"]["3.2"]
        assert Decimal(s31[rubric]) == Decimal(stays)
        assert Decimal(s32["47/48"]) == Decimal(moved)
        assert Decimal(s31["20/58"]) == Decimal(s32["10/49"])
        # The balance sheet komptine shows is the one it files.
        shown = filed_balance_sheet(bnb_db, "2025-12-31")
        assert shown.total_assets == Decimal(s31["20/58"])
        liab_codes = {r.account_code for r in shown.liabilities_equity}
        assert (scenario in liab_codes) == (scenario == "2810")

    def test_a_bnb_filed_year_keeps_the_rule_it_was_deposited_under(self, bnb_db):
        """Filed 2025 presented 409 as a debt and netted 2810 in rubric 28: it stays so."""
        from komptine.reports import filed_balance_sheet

        self._scenario(bnb_db, "409")
        add_account(bnb_db, "2810", "Créances sur des entreprises liées", "asset")
        self._book(bnb_db, "2025-02-01", "2810", "550", "1000")
        self._book(bnb_db, "2025-06-01", "550", "2810", "1500")
        bnb_db.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (2025, '2026-06-30', 'Jean Exemple')"
        )
        bnb_db.commit()
        s31 = compute_annual_accounts(bnb_db, 2025)["sections"]["3.1"]
        s32 = compute_annual_accounts(bnb_db, 2025)["sections"]["3.2"]
        assert Decimal(s31["40"]) == Decimal("1000.00")
        assert Decimal(s31["28"]) == Decimal("-500.00")
        assert Decimal(s32["47/48"]) == Decimal("400.00")
        shown = filed_balance_sheet(bnb_db, "2025-12-31")
        assert shown.total_assets == Decimal(s31["20/58"])


class TestAppropriationReadsWhole692:
    def test_a_posting_on_692_goes_with_the_other_reserves(self, bnb_db):
        add_account(bnb_db, "133", "Réserves disponibles", "equity")
        add_account(bnb_db, "692", "Dotation aux réserves", "expense")
        add_account(bnb_db, "6920", "Dotation à la réserve légale", "expense")
        for code, credit, amount in (("692", "133", "700"), ("6920", "130", "300")):
            create_journal_entry(
                bnb_db,
                "2025-12-31",
                "OD",
                "Dotation",
                [
                    JournalEntryLine(code, Decimal(amount), Decimal("0")),
                    JournalEntryLine(credit, Decimal("0"), Decimal(amount)),
                ],
            )
        s5 = compute_annual_accounts(bnb_db, 2025)["sections"]["5"]
        assert Decimal(s5["6920"]) == Decimal("300.00")
        assert Decimal(s5["6921"]) == Decimal("700.00")
        assert Decimal(s5["691/2"]) == Decimal("1000.00")


class TestFinancialFixedAssetWriteDowns:
    """Note 6.1.3 reads the 28x9 contras as write-downs, never as disposals."""

    def _book(self, conn, date, lines):
        create_journal_entry(
            conn,
            date,
            "OD",
            "6.1.3",
            [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines],
        )

    def test_write_down_on_participations(self, bnb_db):
        add_account(bnb_db, "2800", "Participations - valeur d'acquisition", "asset")
        add_account(bnb_db, "2809", "Participations - réductions de valeur actées (-)", "asset")
        add_account(bnb_db, "660", "Amortissements et réductions de valeur", "expense")
        self._book(bnb_db, "2024-01-01", [("550", "20000", "0"), ("100", "0", "20000")])
        self._book(bnb_db, "2024-05-01", [("2800", "10000", "0"), ("550", "0", "10000")])
        self._book(bnb_db, "2025-12-31", [("660", "3000", "0"), ("2809", "0", "3000")])

        data = compute_annual_accounts(bnb_db, 2025)
        n = data["sections"]["6.1.3"]
        p = data["sections"]["6.1.3_prior"]
        assert Decimal(p["8395P"]) == Decimal("10000.00")
        assert Decimal(n["8365"]) == Decimal("0.00")
        assert Decimal(n["8375"]) == Decimal("0.00")
        assert Decimal(n["8395"]) == Decimal("10000.00")
        assert Decimal(p["8525P"]) == Decimal("0.00")
        assert Decimal(n["8475"]) == Decimal("3000.00")
        assert Decimal(n["8525"]) == Decimal("3000.00")
        assert Decimal(n["(28)"]) == Decimal("7000.00")
        assert Decimal(data["sections"]["3.1"]["28"]) == Decimal("7000.00")

    def test_the_write_downs_reach_the_xbrl(self, bnb_db, tmp_path):
        add_account(bnb_db, "2800", "Participations - valeur d'acquisition", "asset")
        add_account(bnb_db, "2809", "Participations - réductions de valeur actées (-)", "asset")
        add_account(bnb_db, "660", "Amortissements et réductions de valeur", "expense")
        self._book(bnb_db, "2025-01-01", [("550", "20000", "0"), ("100", "0", "20000")])
        self._book(bnb_db, "2025-05-01", [("2800", "10000", "0"), ("550", "0", "10000")])
        self._book(bnb_db, "2025-12-31", [("660", "3000", "0"), ("2809", "0", "3000")])
        out = tmp_path / "fva.xbrl"
        write_xbrl(compute_annual_accounts(bnb_db, 2025), out, allow_incomplete=True)
        root = ET.parse(out).getroot()
        contexts = {c.get("id"): c for c in root.iter("{http://www.xbrl.org/2003/instance}context")}

        def _members(fact) -> set[str]:
            ctx = contexts[fact.get("contextRef")]
            return {m.text for m in ctx.iter("{http://xbrl.org/2006/xbrldi}explicitMember")}

        facts = [(f.text, _members(f)) for f in root if f.tag.endswith("}am1")]
        charged = [v for v, m in facts if {"bkd:m2", "mdp:m6", "psn:m1"} <= m]
        closing = [
            v
            for v, m in facts
            if {"bkd:m2", "psn:m1"} <= m and not any(x.startswith("mdp:") for x in m)
        ]
        assert charged == ["3000.00"]
        assert closing == ["3000.00"]

    def test_a_filed_year_keeps_its_note(self, bnb_db):
        add_account(bnb_db, "2800", "Participations - valeur d'acquisition", "asset")
        add_account(bnb_db, "2809", "Participations - réductions de valeur actées (-)", "asset")
        add_account(bnb_db, "660", "Amortissements et réductions de valeur", "expense")
        self._book(bnb_db, "2024-01-01", [("550", "20000", "0"), ("100", "0", "20000")])
        self._book(bnb_db, "2024-05-01", [("2800", "10000", "0"), ("550", "0", "10000")])
        self._book(bnb_db, "2025-12-31", [("660", "3000", "0"), ("2809", "0", "3000")])
        bnb_db.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (2025, '2026-06-30', 'Jean Exemple')"
        )
        bnb_db.commit()
        n = compute_annual_accounts(bnb_db, 2025)["sections"]["6.1.3"]
        assert Decimal(n["8375"]) == Decimal("3000.00")
        assert Decimal(n["8525"]) == Decimal("0.00")


class TestSignedRubric631To4:
    """631/4 «dotations (reprises)» is met:am2: a reversal year is emitted negative."""

    def test_a_reversal_year_is_emitted_and_counted(self, bnb_db, tmp_path):
        add_account(bnb_db, "409", "Réductions de valeur créances commerciales (-)", "asset")
        add_account(bnb_db, "6340", "Dotation réductions de valeur créances", "expense")
        add_account(bnb_db, "6341", "Reprise réductions de valeur créances (-)", "expense")
        for date, lines in (
            ("2024-01-01", [("550", "10000", "0"), ("100", "0", "10000")]),
            ("2024-02-01", [("400", "2000", "0"), ("700", "0", "2000")]),
            ("2024-12-31", [("6340", "800", "0"), ("409", "0", "800")]),
            ("2025-11-30", [("409", "300", "0"), ("6341", "0", "300")]),
        ):
            create_journal_entry(
                bnb_db,
                date,
                "OD",
                "631/4",
                [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines],
            )
        p4 = compute_annual_accounts(bnb_db, 2025)["sections"]["4"]
        assert Decimal(p4["631/4"]) == Decimal("-300.00")
        assert Decimal(p4["9901"]) == Decimal("300.00")
        out = tmp_path / "reversal.xbrl"
        write_xbrl(compute_annual_accounts(bnb_db, 2025), out, allow_incomplete=True)
        text = out.read_text(encoding="utf-8")
        assert re.search(r"<met:am2[^>]*>-300\.00</met:am2>", text)


class TestFirstExerciseOfOneYear:
    """A company constituted during the calendar year: its first exercise has no N-1.

    A company constituted in January has a first exercise with no comparatives to ask
    for: doctor does not hold step 07 open and the deposit's XBRL is not refused.
    """

    def _constituted(self, conn, day: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES ('constitution_date', ?)",
            (day,),
        )

    def test_the_status_asks_no_comparatives(self, db_conn):
        _seed_company_info(db_conn)
        self._constituted(db_conn, "2025-01-06")
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        status = bnb_identification_status(db_conn, 2025)
        assert "prior_override (année N-1)" not in status.missing
        assert status.is_complete is True

    @pytest.mark.parametrize("day", ["2024-12-31", "2019-05-02"])
    def test_a_company_constituted_before_the_year_still_needs_them(self, db_conn, day):
        _seed_company_info(db_conn)
        self._constituted(db_conn, day)
        save_filing_data(db_conn, 2025, "identification", _complete_identification())
        save_filing_data(db_conn, 2025, "2.1", {"directors": [_complete_director()]})
        status = bnb_identification_status(db_conn, 2025)
        assert "prior_override (année N-1)" in status.missing

    def test_no_comparatives_are_derived(self, db_conn):
        self._constituted(db_conn, "2025-03-15")
        assert ensure_prior_override(db_conn, 2025)["action"] == "first_fiscal_year"
        assert load_filing_data(db_conn, 2025, "prior_override") is None

    def test_the_accounts_declare_the_exercise_from_the_constitution(self, bnb_db):
        self._constituted(bnb_db, "2025-01-06")
        create_journal_entry(
            bnb_db,
            "2025-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("1000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("1000")),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025, schema="micro", legal_form="app")
        assert data["first_fiscal_year"] is True
        assert data["financial_year"] == {"from": "2025-01-06", "to": "2025-12-31"}
        assert Decimal(data["sections"]["4"]["9900"]) == Decimal("1000.00")


class TestDefaultFyStart:
    def _set_groups(self, conn, constitution: str | None = None) -> None:
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2018, 2019]]')"
        )
        if constitution:
            conn.execute(
                "INSERT INTO company_info (key, value) VALUES ('constitution_date', ?)",
                (constitution,),
            )

    def test_plain_year_is_none(self, db_conn):
        assert default_fy_start(db_conn, 2023) is None

    def test_merged_exercise_opens_on_first_january(self, db_conn):
        # Never the constitution date: the read-time layers (positions,
        # accrual VAT) are year-granular, so a mid-year window start drops
        # part of the first year's derived P&L.
        self._set_groups(db_conn, "2018-10-01")
        assert default_fy_start(db_conn, 2019) == "2018-01-01"

    def test_merged_exercise_without_constitution_opens_on_january(self, db_conn):
        self._set_groups(db_conn)
        assert default_fy_start(db_conn, 2019) == "2018-01-01"

    def test_stub_year_raises(self, db_conn):
        self._set_groups(db_conn, "2018-10-01")
        with pytest.raises(ValueError, match="2019"):
            default_fy_start(db_conn, 2018)

    def test_compute_annual_accounts_derives_exercise_window(self, bnb_db):
        self._set_groups(bnb_db, "2018-10-01")
        create_journal_entry(
            bnb_db,
            "2018-11-01",
            "VEN",
            "Stub-year sale",
            [
                JournalEntryLine("550", Decimal("1000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("1000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2019-06-01",
            "VEN",
            "End-year sale",
            [
                JournalEntryLine("550", Decimal("2000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("2000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2018-02-01",
            "VEN",
            "Pre-constitution-dated stray (still computed — Jan-1 window)",
            [
                JournalEntryLine("550", Decimal("500"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("500")),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2019, schema="micro", legal_form="app")
        # DECLARED period = the legal exercise (constitution → year end); the
        # COMPUTATION window still opens on Jan 1 (year-granular layers), so
        # every entry of the calendar span is counted.
        assert data["financial_year"] == {"from": "2018-10-01", "to": "2019-12-31"}
        assert data["first_fiscal_year"] is True
        assert Decimal(data["sections"]["4"]["9900"]) == Decimal("3500.00")

    def test_compute_annual_accounts_stub_year_raises(self, bnb_db):
        self._set_groups(bnb_db, "2018-10-01")
        with pytest.raises(ValueError, match="2019"):
            compute_annual_accounts(bnb_db, 2018, schema="micro", legal_form="app")

    def test_write_xbrl_merged_exercise_declares_constitution_start(self, bnb_db, tmp_path):
        # The emitted XBRL must declare the LEGAL exercise start (met:dte1
        # under mmt:m1/prd:m1 = the constitution date), never the Jan-1
        # computation window — an exercise cannot begin before the
        # constitutive act.
        self._set_groups(bnb_db, "2018-10-01")
        data = compute_annual_accounts(bnb_db, 2019, schema="micro", legal_form="app")
        out = tmp_path / "merged.xbrl"
        write_xbrl(data, out, schema="micro", allow_incomplete=True)

        ns = {"xbrldi": "http://xbrl.org/2006/xbrldi"}
        root = ET.parse(out).getroot()
        members_by_ctx: dict[str, set[str]] = {}
        for ctx in root.findall("{http://www.xbrl.org/2003/instance}context"):
            scen = ctx.find("{http://www.xbrl.org/2003/instance}scenario")
            members = set()
            if scen is not None:
                for m in scen.findall("xbrldi:explicitMember", ns):
                    members.add((m.text or "").strip())
            members_by_ctx[ctx.get("id")] = members
        met_ns = "{http://www.nbb.be/be/fr/cbso/dict/met}"
        starts = [
            el.text
            for el in root.iter(f"{met_ns}dte1")
            if {"bas:m27", "mmt:m1", "prd:m1"} <= members_by_ctx.get(el.get("contextRef"), set())
        ]
        assert starts == ["2018-10-01"]
        assert "2018-01-01" not in out.read_text(encoding="utf-8")

    def test_explicit_fy_start_still_wins(self, bnb_db):
        self._set_groups(bnb_db, "2018-10-01")
        data = compute_annual_accounts(
            bnb_db, 2019, schema="micro", legal_form="app", fy_start="2019-01-01"
        )
        assert data["financial_year"] == {"from": "2019-01-01", "to": "2019-12-31"}

    def test_identification_status_derives_first_exercise(self, db_conn):
        # merged first exercise ⇒ no prior_override required, without passing fy_start
        self._set_groups(db_conn, "2018-10-01")
        status = bnb_identification_status(db_conn, 2019)
        assert "prior_override (année N-1)" not in status.missing

    def test_ensure_prior_override_first_exercise_noop(self, db_conn):
        self._set_groups(db_conn, "2018-10-01")
        result = ensure_prior_override(db_conn, 2019)
        assert result["action"] == "first_fiscal_year"

    def test_comparative_column_declares_the_previous_exercise(self, bnb_db):
        # The prior column of the year FOLLOWING a merged long first exercise
        # carries that whole 15-month exercise (the prior_override is derived
        # from it), so its declared period must be the exercise's — not the
        # N-1 calendar year, which is neither what the figures cover nor what
        # the prior deposit itself declared.
        self._set_groups(bnb_db, "2018-10-01")
        data = compute_annual_accounts(bnb_db, 2020, schema="micro", legal_form="app")
        assert data["financial_year"] == {"from": "2020-01-01", "to": "2020-12-31"}
        assert data["prior_year"] == {"from": "2018-10-01", "to": "2019-12-31"}

    def test_comparative_column_of_a_plain_year_is_the_calendar_year(self, bnb_db):
        self._set_groups(bnb_db, "2018-10-01")
        data = compute_annual_accounts(bnb_db, 2021, schema="micro", legal_form="app")
        assert data["prior_year"] == {"from": "2020-01-01", "to": "2020-12-31"}

    def test_no_year_groups_comparative_is_untouched(self, bnb_db):
        # The branch every company without pnl_year_groups takes.
        data = compute_annual_accounts(bnb_db, 2023, schema="micro", legal_form="app")
        assert data["prior_year"] == {"from": "2022-01-01", "to": "2022-12-31"}

    def test_write_xbrl_declares_the_merged_prior_exercise_start(self, bnb_db, tmp_path):
        self._set_groups(bnb_db, "2018-10-01")
        data = compute_annual_accounts(bnb_db, 2020, schema="micro", legal_form="app")
        out = tmp_path / "y2.xbrl"
        write_xbrl(data, out, schema="micro", allow_incomplete=True)

        ns = {"xbrldi": "http://xbrl.org/2006/xbrldi"}
        root = ET.parse(out).getroot()
        members_by_ctx: dict[str, set[str]] = {}
        for ctx in root.findall("{http://www.xbrl.org/2003/instance}context"):
            scen = ctx.find("{http://www.xbrl.org/2003/instance}scenario")
            members = set()
            if scen is not None:
                for m in scen.findall("xbrldi:explicitMember", ns):
                    members.add((m.text or "").strip())
            members_by_ctx[ctx.get("id")] = members
        met_ns = "{http://www.nbb.be/be/fr/cbso/dict/met}"

        def dates(*required: str) -> list[str]:
            return [
                el.text
                for el in root.iter(f"{met_ns}dte1")
                if set(required) <= members_by_ctx.get(el.get("contextRef"), set())
            ]

        assert dates("bas:m27", "mmt:m1", "prd:m2") == ["2018-10-01"]
        assert dates("bas:m27", "mmt:m2", "prd:m2") == ["2019-12-31"]
        assert dates("bas:m27", "mmt:m1", "prd:m1") == ["2020-01-01"]


class TestIxbrlHideZerosToggle:
    def test_toggle_and_zero_row_classes(self, tmp_path):
        data = TestBilanSocialXbrl()._data(social=dict(TestBilanSocialXbrl._SOCIAL))
        data["identification"] = {"name": "Test SRL", "legal_form": "SRL"}
        out = tmp_path / "t.html"
        write_ixbrl(data, out, language="fr", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        assert "Masquer les lignes à zéro" in content
        assert 'class="zero-row"' in content
        assert "hide-zeros" in content  # the CSS hook the checkbox toggles
        # totals never get the zero-row class
        assert 'class="total zero-row"' not in content and 'class="zero-row total"' not in content

    def test_toggle_is_display_only(self, tmp_path):
        # The same facts are tagged whether or not rows are hidden — the class
        # is pure CSS; nothing is removed from the inline-XBRL document.
        data = TestBilanSocialXbrl()._data(social=dict(TestBilanSocialXbrl._SOCIAL))
        data["identification"] = {"name": "Test SRL", "legal_form": "SRL"}
        out = tmp_path / "t.html"
        write_ixbrl(data, out, language="fr", allow_incomplete=True)
        content = out.read_text(encoding="utf-8")
        n_facts = content.count("<ix:nonFraction")
        assert n_facts > 0
        # strip the zero-row class attribute: fact count must be identical
        assert content.replace(' class="zero-row"', "").count("<ix:nonFraction") == n_facts


class TestRubric649Mapping:
    def test_sundry_649x_charges_land_in_640_8_and_subtract(self, bnb_db):
        # 6490 Libéralités is an ordinary expense — it must reduce 9901/9903/
        # 9904 via 640/8, never be added back as the rubric-649 restructuring
        # contra (mapped by prefix, donations were doubled INTO the result and
        # 9904 ended above 9905).
        add_account(bnb_db, "6490", "Libéralités", "expense")
        create_journal_entry(
            bnb_db,
            "2025-02-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("10000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("10000")),
            ],
        )
        create_journal_entry(
            bnb_db,
            "2025-03-01",
            "OD",
            "Don",
            [
                JournalEntryLine("6490", Decimal("3000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("3000")),
            ],
        )
        data = compute_annual_accounts(bnb_db, 2025)
        s4 = data["sections"]["4"]
        assert Decimal(s4["640/8"]) == Decimal("3000.00")
        assert Decimal(s4["649"]) == Decimal("0.00")
        # the chain and the authoritative net result agree (the fiscal engine
        # injects the derived tax: base 10,000 — the donation is DNA — at 25%)
        assert Decimal(s4["9904"]) == Decimal(s4["9905"]) == Decimal("4500.00")
        assert Decimal(s4["67/77"]) == Decimal("2500.00")


# ---------------------------------------------------------------------------
# Fixed-asset note — atom-based VAT netting (blocking assertion va_03.01.0_0040)
# ---------------------------------------------------------------------------


def _book_capitalised_purchase(
    conn,
    doc_id,
    doc_date,
    base,
    vat,
    *,
    pay_date=None,
    target="221",
):
    """Bank tx + 2-line gross entry on ``target`` + allocated VAT document."""
    total = base + vat
    if pay_date is None:
        pay_date = doc_date
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file) "
        "VALUES (?, ?, 'purchase_invoice', 'Contractor', 'INV-1', ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"ch_{doc_id}", doc_date, str(base), str(vat), str(total)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES (?, '0.21', ?, ?, '83')",
        (doc_id, str(base), str(vat)),
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, tx_date, booking_date, amount, counterparty_name, "
        "bank_ref, import_batch, account_code) "
        "VALUES ('BE', ?, ?, ?, 'Contractor', ?, 'b', '550')",
        (pay_date, pay_date, str(-total), f"ref_{doc_id}"),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    entry_id = create_journal_entry(
        conn,
        date=pay_date,
        journal_code="FIN",
        description="Bank: Contractor",
        lines=[
            JournalEntryLine(target, total, Decimal("0"), "Contractor"),
            JournalEntryLine("550", Decimal("0"), total, "Contractor"),
        ],
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, "
        "allocated_amount, journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(total), entry_id),
    )
    conn.commit()
    return tx_id, entry_id


class TestFaNoteAtomNetting:
    """The note's cost columns net the SAME VAT atoms as the balance sheet.

    The register's own netting may deliberately differ
    (``recoverable_vat_override`` records a depreciable-base decision; a
    transaction-less row stores its cost VAT-exclusive) — the note must tie to
    the balance sheet regardless (blocking assertion va_03.01.0_0040).
    """

    def test_register_override_keeps_note_and_balance_sheet_gross(self, bnb_db):
        """Override=0 governs the whole chain: base, balance sheet AND note.

        A works invoice whose VAT was never deducted (``deducted_vat = 0``):
        the VAT belongs in the acquisition value (art. 3:13 KB WVV).  The register
        records that as ``recoverable_vat_override = 0`` — and the expansion
        honours it (``_register_override_lines``), so the balance sheet
        carries 221 gross, no phantom 411 appears, and the note (which streams
        the same atoms) shows the same gross cost.  B/S == register ==
        depreciable base == note.
        """
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import add_asset, get_asset, update_asset
        from komptine.journal import vat_expansion_atoms
        from komptine.reports import trial_balance

        tx_id, _ = _book_capitalised_purchase(
            bnb_db, "d1", "2025-03-01", Decimal("10000.00"), Decimal("2100.00")
        )
        asset_id = add_asset(
            bnb_db,
            label="Works",
            asset_account="221",
            depreciation_account="6300",
            accumulated_account="2219",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("12100.00"),
            useful_life_years=33,
            bank_transaction_id=tx_id,
        )
        update_asset(bnb_db, asset_id, recoverable_vat_override=Decimal("0"))
        bnb_db.commit()

        # The expansion honours the override: no atom, no phantom 411.
        assert vat_expansion_atoms(bnb_db) == []
        tb = {r.account_code: r for r in trial_balance(bnb_db, "2025-01-01", "2025-12-31")}
        assert tb["221"].closing_debit - tb["221"].closing_credit == Decimal("12100.00")
        assert "411" not in tb

        # Note == balance sheet == register depreciable base, all gross.
        m = _compute_fa_movements(bnb_db, 2025)["mva"]
        assert m.acquisitions == Decimal("12100.00")
        assert m.closing_cost == Decimal("12100.00")
        assert get_asset(bnb_db, asset_id).net_acquisition_cost == Decimal("12100.00")

    def test_register_override_scales_a_partial_figure(self, bnb_db):
        """A positive override caps the line's netting at the stated figure."""
        from komptine.fixed_assets import add_asset, update_asset
        from komptine.journal import vat_expansion_atoms

        tx_id, _ = _book_capitalised_purchase(
            bnb_db, "d1b", "2025-03-01", Decimal("10000.00"), Decimal("2100.00")
        )
        asset_id = add_asset(
            bnb_db,
            label="Works (partial deduction)",
            asset_account="221",
            depreciation_account="6300",
            accumulated_account="2219",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("12100.00"),
            useful_life_years=33,
            bank_transaction_id=tx_id,
        )
        update_asset(bnb_db, asset_id, recoverable_vat_override=Decimal("735.00"))
        bnb_db.commit()

        atoms = [a for a in vat_expansion_atoms(bnb_db) if a.account_code == "221"]
        assert sum(a.deductible_vat for a in atoms) == Decimal("735.00")

    def test_txless_net_stored_row_is_not_double_netted(self, bnb_db):
        """A tx-less row stores the VAT-exclusive cost; its atoms add back.

        The stream nets the entry's atom once; without the add-back the note
        would net the same VAT twice (once in the stored cost, once in the
        stream).
        """
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import add_asset

        _book_capitalised_purchase(
            bnb_db, "d2", "2025-03-01", Decimal("10000.00"), Decimal("2100.00")
        )
        add_asset(
            bnb_db,
            label="Works (net-stored)",
            asset_account="221",
            depreciation_account="6300",
            accumulated_account="2219",
            acquisition_date="2025-03-01",
            acquisition_cost=Decimal("10000.00"),
            useful_life_years=33,
            document_id="d2",
        )
        bnb_db.commit()

        m = _compute_fa_movements(bnb_db, 2025)["mva"]
        assert m.acquisitions == Decimal("10000.00")
        assert m.closing_cost == Decimal("10000.00")

    def test_derived_only_flip_is_mirrored_and_arrives_next_year(self, bnb_db):
        """An atom the balance sheet flips out of class 2 skips the note.

        A 2025-dated invoice paid in 2026 books 270 only in 2026: at
        2025-12-31 the account is derived-only and negative, so the balance
        sheet flips it to 47/48 — the 2025 note must not net it either.  In
        2026 the account has its real posting, and the atom arrives through
        the period column so the 2026 opening still equals the filed 2025
        closing.
        """
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import add_asset

        add_account(bnb_db, "270", "Immobilisations en cours", "asset")
        tx_id, _ = _book_capitalised_purchase(
            bnb_db,
            "d3",
            "2025-12-15",
            Decimal("10000.00"),
            Decimal("2100.00"),
            pay_date="2026-01-20",
            target="270",
        )

        m25 = _compute_fa_movements(bnb_db, 2025)["mva"]
        assert m25.acquisitions == ZERO  # not -2100.00: the flip is mirrored
        assert m25.closing_cost == ZERO

        add_asset(
            bnb_db,
            label="Works in progress",
            asset_account="270",
            depreciation_account="6300",
            accumulated_account="2219",
            acquisition_date="2026-01-20",
            acquisition_cost=Decimal("12100.00"),
            useful_life_years=33,
            bank_transaction_id=tx_id,
        )
        bnb_db.commit()

        m26 = _compute_fa_movements(bnb_db, 2026)["mva"]
        assert m26.opening_cost == ZERO  # equals the filed 2025 closing
        assert m26.acquisitions == Decimal("10000.00")
        assert m26.closing_cost == Decimal("10000.00")


class TestFaNoteDisposalYear:
    """A disposed asset leaves the note's closing accumulated depreciation.

    ``accumulated_depreciation`` is FROZEN (not zeroed) at the disposal year,
    so summing it into ``closing_depr`` unconditionally kept the disposed
    asset's accumulated in the closing column — the note's NBV then
    understated the balance sheet by exactly the disposal reprise.
    The reprise column must carry the AT-DISPOSAL accumulated (opening plus
    the disposal-year pro-rata charge), so the per-asset identity
    closing = opening + charged − disposed foots to zero.
    """

    def test_disposed_asset_leaves_closing_depr(self, bnb_db):
        from komptine.bnb import _compute_fa_movements
        from komptine.fixed_assets import (
            accumulated_depreciation,
            add_asset,
            get_asset,
            update_asset,
        )

        asset_id = add_asset(
            bnb_db,
            label="Machine sold mid-2026",
            asset_account="221",
            depreciation_account="6300",
            accumulated_account="2219",
            acquisition_date="2024-01-01",
            acquisition_cost=Decimal("1000.00"),
            useful_life_years=5,
        )
        update_asset(bnb_db, asset_id, disposal_date="2026-07-01")
        bnb_db.commit()

        asset = get_asset(bnb_db, asset_id)
        opening = accumulated_depreciation(asset, 2025)
        at_disposal = accumulated_depreciation(asset, 2026)
        assert opening > ZERO
        assert at_disposal > opening  # mid-year disposal carries a pro-rata charge

        m = _compute_fa_movements(bnb_db, 2026)["mva"]
        assert m.closing_depr == ZERO  # the frozen accumulated must not linger
        assert m.opening_depr == opening
        assert m.depr_charged == at_disposal - opening
        assert m.depr_disposed == at_disposal
        # CBSO identity: 8329 closing = opening + charged − disposed.
        assert m.opening_depr + m.depr_charged - m.depr_disposed == m.closing_depr
        assert m.closing_cost == ZERO
        assert m.nbv == m.closing_cost - m.closing_depr


def test_identification_form_renders_every_required_field():
    """The export page's identification form must offer an input for every field
    the completeness guard requires.

    ``POST /dashboard/export/filing/identification`` REPLACES the stored section
    with exactly the posted fields, so a required field the form never renders is
    silently erased on every save: a filing would lose its ``country`` while
    the readiness badge kept demanding it.
    """
    from pathlib import Path

    from komptine.bnb import REQUIRED_IDENTIFICATION_FIELDS

    template = (
        Path(__file__).resolve().parents[1] / "src" / "komptine" / "templates" / "export.html"
    ).read_text(encoding="utf-8")
    start = template.index('action="/dashboard/export/filing/identification"')
    form = template[start : template.index("</form>", start)]

    missing = [f for f in REQUIRED_IDENTIFICATION_FIELDS if f'name="{f}"' not in form]
    assert not missing, f"identification form has no input for: {missing}"
