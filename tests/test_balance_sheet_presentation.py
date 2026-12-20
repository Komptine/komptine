"""Tests for display-time balance-sheet sign normalisation (present_balance_sheet).

The function reclassifies wrong-side balances, nets the owner current account
into one rubric and labels the result carried forward by its sign — all as a
*display* transform that must preserve the balance equation exactly.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.reports import BalanceSheet, BalanceSheetRow, present_balance_sheet


def _row(code: str, label: str, balance: str, subrows=None) -> BalanceSheetRow:
    return BalanceSheetRow(code, label, Decimal(balance), subrows)


def _bs(assets, liab) -> BalanceSheet:
    return BalanceSheet(
        assets=list(assets),
        total_assets=sum((r.balance for r in assets), Decimal("0")),
        liabilities_equity=list(liab),
        total_liabilities_equity=sum((r.balance for r in liab), Decimal("0")),
    )


def _find(rows, code=None, label=None):
    for r in rows:
        if (code is None or r.account_code == code) and (label is None or r.account_label == label):
            return r
    return None


@pytest.fixture
def chart(db_conn):
    """A small chart covering every classification branch under test."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "140", "Bénéfice reporté", "equity")
    add_account(db_conn, "141", "Perte reportée (-)", "equity")
    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2219", "Amortissements", "asset")
    add_account(db_conn, "411", "TVA à récupérer", "asset")
    add_account(db_conn, "453", "Précomptes retenus", "liability")
    add_account(db_conn, "5104", "Placement à terme", "asset")
    add_account(db_conn, "5505", "Carte de crédit", "asset")
    add_account(db_conn, "4890", "Compte courant associé", "liability")
    add_account(db_conn, "4892", "Compte courant associé 2", "liability")
    add_account(db_conn, "4894", "Compte courant associé 3", "liability")
    add_account(db_conn, "4897", "C/C Alpha NV", "liability")
    return db_conn


def test_combined_normalisation_preserves_balance(chart):
    """A sheet mixing all three rules normalises and stays balanced."""
    raw = _bs(
        assets=[
            _row("240", "Mobilier", "2000"),
            _row("411", "TVA à récupérer", "200"),
            _row("2219", "Amortissements", "-100"),  # class 2 contra → stays
            _row("5505", "Carte de crédit", "-300"),  # credit-card owed → liability
        ],
        liab=[
            _row("100", "Capital", "1000"),
            _row("141", "Perte reportée (-)", "600"),  # actually a profit
            _row("453", "Précomptes retenus", "-50"),  # over-withheld → asset
            _row("4890", "Compte courant associé", "400"),
            _row("4892", "Compte courant associé 2", "-120"),
            _row("4894", "Compte courant associé 3", "-30"),
        ],
    )
    assert raw.total_assets == raw.total_liabilities_equity == Decimal("1800")

    norm = present_balance_sheet(chart, raw)

    # Balance preserved, both sides grossed up by the two reclassifications.
    assert norm.total_assets == norm.total_liabilities_equity == Decimal("2150")

    # Rule 2: positive result-carried relabelled, value/sign unchanged, on equity.
    rc = _find(norm.liabilities_equity, code="140")
    assert rc is not None
    assert rc.account_label == "Bénéfice reporté"
    assert rc.balance == Decimal("600")
    assert _find(norm.assets, code="140") is None  # never moved to assets

    # Rule 3: wrong-side balances reclassified at absolute value.
    assert _find(norm.assets, code="453").balance == Decimal("50")
    assert _find(norm.liabilities_equity, code="453") is None
    assert _find(norm.liabilities_equity, code="5505").balance == Decimal("300")
    assert _find(norm.assets, code="5505") is None

    # Class-2 contra stays a negative asset (never flipped).
    assert _find(norm.assets, code="2219").balance == Decimal("-100")
    assert _find(norm.liabilities_equity, code="2219") is None

    # Rule 1: owner current account netted into one rubric on the liability side.
    cc = _find(norm.liabilities_equity, label="Compte courant associé")
    assert cc is not None and cc.account_code == "" and cc.balance == Decimal("250")
    assert {s.account_code for s in cc.subrows} == {"4890", "4892", "4894"}
    assert {s.account_code: s.balance for s in cc.subrows} == {
        "4890": Decimal("400"),
        "4892": Decimal("-120"),
        "4894": Decimal("-30"),
    }
    for code in ("4890", "4892", "4894"):
        assert _find(norm.liabilities_equity, code=code) is None  # folded into rubric

    # No remaining negative on its natural side except equity / class-2 contra.
    leftovers = [
        r.account_code
        for r in norm.assets + norm.liabilities_equity
        if r.balance < 0
        and r.account_code not in ("141", "140")
        and not r.account_code.startswith("2")
    ]
    assert leftovers == []


def test_negative_result_carried_kept_as_loss(chart):
    """A debit result-carried keeps 'Perte reportée' on equity (not flipped)."""
    raw = _bs(
        assets=[_row("240", "Mobilier", "500")],
        liab=[
            _row("100", "Capital", "1000"),
            _row("141", "Perte reportée (-)", "-500"),
        ],
    )
    norm = present_balance_sheet(chart, raw)
    rc = _find(norm.liabilities_equity, code="141")
    assert rc is not None and rc.account_label == "Perte reportée" and rc.balance == Decimal("-500")
    assert _find(norm.assets, code="141") is None
    assert norm.total_assets == norm.total_liabilities_equity == Decimal("500")


def test_compte_courant_net_receivable_moves_to_assets(chart):
    """When the owner owes the company net, the rubric lands on the asset side."""
    raw = _bs(
        assets=[_row("240", "Mobilier", "1000")],
        liab=[
            _row("100", "Capital", "1040"),
            _row("4890", "Compte courant associé", "10"),
            _row("4894", "Compte courant associé 3", "-50"),
        ],
    )
    norm = present_balance_sheet(chart, raw)
    cc = _find(norm.assets, label="Compte courant associé")
    assert cc is not None and cc.balance == Decimal("40")  # net receivable, positive on assets
    assert _find(norm.liabilities_equity, label="Compte courant associé") is None
    # Subrows flipped to debit-positive and still summing to the rubric.
    assert {s.account_code: s.balance for s in cc.subrows} == {
        "4890": Decimal("-10"),
        "4894": Decimal("50"),
    }
    assert sum(s.balance for s in cc.subrows) == cc.balance
    assert norm.total_assets == norm.total_liabilities_equity == Decimal("1040")


def test_intercompany_current_account_not_grouped(chart):
    """'C/C Alpha NV' (not 'Compte courant …') is left as its own line."""
    raw = _bs(
        assets=[_row("240", "Mobilier", "5750")],
        liab=[_row("100", "Capital", "1000"), _row("4897", "C/C Alpha NV", "4750")],
    )
    norm = present_balance_sheet(chart, raw)
    assert _find(norm.liabilities_equity, code="4897").balance == Decimal("4750")
    assert _find(norm.liabilities_equity, label="Compte courant associé") is None


def test_flipped_subrows_are_negated(chart):
    """Reclassifying a row with a breakdown negates its subrows to the new side."""
    raw = _bs(
        assets=[
            _row("240", "Mobilier", "700"),
            _row(
                "5104",
                "Placement à terme",
                "-200",
                subrows=(_row("", "lot frozen", "-200"),),
            ),
        ],
        liab=[_row("100", "Capital", "500")],
    )
    norm = present_balance_sheet(chart, raw)
    moved = _find(norm.liabilities_equity, code="5104")
    assert moved is not None and moved.balance == Decimal("200")
    assert moved.subrows[0].balance == Decimal("200")
    assert norm.total_assets == norm.total_liabilities_equity == Decimal("700")


def test_preexisting_rounding_gap_is_preserved(chart):
    """A balance-preserving transform must not change an existing diff."""
    raw = _bs(
        assets=[_row("240", "Mobilier", "100.00")],
        liab=[
            _row("100", "Capital", "150.01"),
            _row("453", "Précomptes retenus", "-50.00"),  # flips to assets
        ],
    )
    raw_diff = raw.total_assets - raw.total_liabilities_equity
    norm = present_balance_sheet(chart, raw)
    norm_diff = norm.total_assets - norm.total_liabilities_equity
    assert norm_diff == raw_diff == Decimal("-0.01")


class TestCurrencyFamilyNetting:
    """Rule 1b: class-5 currency families net into one line (one account,
    several currencies — e.g. 5100x placements in two currencies)."""

    def test_mixed_sign_family_nets_on_asset_side(self, chart):
        add_account(chart, "51001", "USD placement", "asset")
        add_account(chart, "51002", "GBP placement", "asset")
        raw = _bs(
            assets=[
                _row("51001", "USD placement", "-300"),
                _row("51002", "GBP placement", "1000"),
            ],
            liab=[_row("100", "Capital", "700")],
        )
        norm = present_balance_sheet(chart, raw)
        fam = _find(norm.assets, code="510")
        assert fam is not None
        assert fam.balance == Decimal("700")
        assert fam.account_label == "Placement"
        assert {s.account_code for s in fam.subrows} == {"51001", "51002"}
        assert _find(norm.assets, code="51001") is None
        assert norm.total_assets == norm.total_liabilities_equity == Decimal("700")

    def test_net_negative_family_moves_to_liabilities(self, chart):
        add_account(chart, "51001", "USD placement", "asset")
        add_account(chart, "51002", "GBP placement", "asset")
        raw = _bs(
            assets=[
                _row("51001", "USD placement", "-900"),
                _row("51002", "GBP placement", "100"),
                _row("240", "Mobilier", "1500"),
            ],
            liab=[_row("100", "Capital", "700")],
        )
        norm = present_balance_sheet(chart, raw)
        assert _find(norm.assets, code="510") is None
        fam = _find(norm.liabilities_equity, code="510")
        assert fam is not None and fam.balance == Decimal("800")
        assert norm.total_assets == norm.total_liabilities_equity == Decimal("1500")

    def test_parent_chart_label_wins(self, chart):
        add_account(chart, "510", "Placements Kappa", "asset")
        add_account(chart, "51001", "USD placement", "asset")
        add_account(chart, "51002", "GBP placement", "asset")
        raw = _bs(
            assets=[
                _row("51001", "USD placement", "-10"),
                _row("51002", "GBP placement", "60"),
            ],
            liab=[_row("100", "Capital", "50")],
        )
        norm = present_balance_sheet(chart, raw)
        fam = _find(norm.assets, code="510")
        assert fam.account_label == "Placements Kappa"

    def test_four_char_accounts_never_grouped(self, chart):
        raw = _bs(
            assets=[
                _row("5104", "Placement à terme", "500"),
                _row("5505", "Carte de crédit", "200"),
            ],
            liab=[_row("100", "Capital", "700")],
        )
        norm = present_balance_sheet(chart, raw)
        assert _find(norm.assets, code="5104") is not None
        assert _find(norm.assets, code="5505") is not None

    def test_single_member_family_untouched(self, chart):
        add_account(chart, "51001", "USD placement", "asset")
        raw = _bs(
            assets=[_row("51001", "USD placement", "300")],
            liab=[_row("100", "Capital", "300")],
        )
        norm = present_balance_sheet(chart, raw)
        assert _find(norm.assets, code="51001") is not None
        assert _find(norm.assets, code="5100") is None


class TestPlacementFamily:
    def test_four_char_510x_joins_the_510_family(self, chart):
        # "The 510 level": a 4-character 510x account (5104) nets with the
        # 5100x currency placements — one placements family.
        add_account(chart, "51", "Placements", "asset")
        add_account(chart, "51001", "USD placement", "asset")
        add_account(chart, "51002", "GBP placement", "asset")
        raw = _bs(
            assets=[
                _row("51001", "USD placement", "-300"),
                _row("51002", "GBP placement", "500"),
                _row("5104", "Placement à terme", "800"),
            ],
            liab=[_row("100", "Capital", "1000")],
        )
        norm = present_balance_sheet(chart, raw)
        # no chart account "510" — the nearest ancestor "51 Placements" names
        # the line, code included (51 when 510 does not exist)
        fam = _find(norm.assets, code="51")
        assert fam is not None
        assert fam.balance == Decimal("1000")
        assert {s.account_code for s in fam.subrows} == {"51001", "51002", "5104"}
        assert fam.account_label == "Placements"
        assert norm.total_assets == norm.total_liabilities_equity == Decimal("1000")
