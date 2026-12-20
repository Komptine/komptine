"""Classes 69/79 appropriate the result; they are not part of it.

A dotation to the reserves (D 6920 / C 130), a dividend (D 694 / C 471) or a
booked carried-forward balance moves the year's result into the equity or a
debt. Summed into the result, it would cut the pre-tax result, the ISoc base and
9905, and section 5 would then subtract it a second time: 9904 ≠ 9905 (CBSO
va_04.00.0_0012) and a phantom 450/3 would balance the deposit.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import komptine.accounts as accounts_module
from komptine.accounts import add_account
from komptine.biztax import compute_cadre_i, compute_fiscal_tax, compute_tax_return
from komptine.bnb import compute_annual_accounts
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import (
    balance_sheet,
    filed_balance_sheet,
    pnl_by_entity,
    profit_and_loss,
    trial_balance,
)

ZERO = Decimal("0")


def _je(conn, date, code, desc, *lines):
    create_journal_entry(
        conn,
        date,
        code,
        desc,
        [JournalEntryLine(acct, Decimal(d), Decimal(c)) for acct, d, c in lines],
    )


@pytest.fixture
def books(db_conn):
    """A year with a 60,000 pre-tax profit, and no appropriation booked yet."""
    for code, label, kind in (
        ("100", "Capital souscrit", "equity"),
        ("130", "Réserve légale", "equity"),
        ("133", "Réserves disponibles", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("141", "Perte reportée (-)", "equity"),
        ("400", "Clients", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("450", "Dettes fiscales estimées", "liability"),
        ("471", "Dividendes de l'exercice", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien et réparations", "expense"),
        ("700", "Ventes", "income"),
        ("6920", "Dotation à la réserve légale", "expense"),
        ("6921", "Dotation aux autres réserves", "expense"),
        ("693", "Bénéfice à reporter", "expense"),
        ("694", "Rémunération de l'apport", "expense"),
        ("790", "Bénéfice reporté de l'exercice précédent", "income"),
    ):
        add_account(db_conn, code, label, kind)
    _je(db_conn, "2025-01-01", "OUV", "Opening", ("550", "20000", "0"), ("100", "0", "20000"))
    _je(db_conn, "2025-03-15", "VEN", "Sales", ("400", "100000", "0"), ("700", "0", "100000"))
    _je(db_conn, "2025-04-01", "ACH", "Repairs", ("6110", "40000", "0"), ("440", "0", "40000"))
    db_conn.commit()
    return db_conn


def _appropriate(conn, date="2025-12-31"):
    """The general meeting's appropriation: 2,000 legal reserve, 10,000 dividend."""
    _je(conn, date, "OD", "Dotation réserve légale", ("6920", "2000", "0"), ("130", "0", "2000"))
    _je(conn, date, "OD", "Dividende", ("694", "10000", "0"), ("471", "0", "10000"))
    conn.commit()


def _file_bnb(conn, year):
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (?, '2026-07-01', 'Jean Exemple')",
        (year,),
    )
    conn.commit()


def test_appropriation_is_not_a_charge_of_the_year(books):
    without = profit_and_loss(books, "2025-01-01", "2025-12-31")
    _appropriate(books)
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")

    assert pnl.result_before_tax == Decimal("60000")
    assert pnl.net_result == without.net_result
    assert pnl.tax_provision == without.tax_provision
    assert {r.account_code for r in pnl.rows}.isdisjoint({"6920", "694"})
    assert {r.account_code: r.amount for r in pnl.appropriation_rows} == {
        "6920": Decimal("2000"),
        "694": Decimal("10000"),
    }
    assert pnl.appropriation_net == Decimal("-12000")


def test_the_isoc_base_ignores_the_appropriation(books):
    """A dividend or a dotation to the reserves is taxed, never deducted."""
    base_before = compute_fiscal_tax(books, 2025).taxable_base
    _appropriate(books)
    fiscal = compute_fiscal_tax(books, 2025)
    assert fiscal.pretax_result == Decimal("60000.00")
    assert fiscal.taxable_base == base_before


def test_9904_equals_9905_and_no_phantom_tax_debt(books):
    _appropriate(books)
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")
    aa = compute_annual_accounts(books, 2025)
    p4, s5, s32 = aa["sections"]["4"], aa["sections"]["5"], aa["sections"]["3.2"]

    assert Decimal(p4["9904"]) == Decimal(p4["9905"]) == pnl.net_result.quantize(Decimal("0.01"))
    assert Decimal(s5["(9905)"]) == Decimal(p4["9905"])
    assert Decimal(s5["6920"]) == Decimal("2000.00")
    assert Decimal(s5["694"]) == Decimal("10000.00")
    assert Decimal(s5["(14)"]) == Decimal(s5["9906"]) - Decimal("12000.00")
    # The year's tax provision alone — section 5 does not double-count the
    # appropriation into a balancing 450/3.
    assert Decimal(s32["450/3"]) == pnl.tax_provision.quantize(Decimal("0.01"))
    assert Decimal(s32["14"]) == Decimal(s5["(14)"])
    assert Decimal(s32["130"]) == Decimal("2000.00")
    assert Decimal(s32["47/48"]) == Decimal("10000.00")
    assert Decimal(aa["sections"]["3.1"]["20/58"]) == Decimal(s32["10/49"])


def test_the_balance_sheet_carries_the_appropriation_into_14(books):
    _appropriate(books)
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")
    bs = balance_sheet(books, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    row_141 = next(r for r in bs.liabilities_equity if r.account_code == "141")
    assert row_141.balance == (pnl.net_result - Decimal("12000")).quantize(Decimal("0.01"))
    shown = filed_balance_sheet(books, "2025-12-31")
    assert shown.total_assets == shown.total_liabilities_equity


def test_cadre_i_moves_only_what_leaves_13_and_14(books):
    """The dotation reaches 130 through its booked counterpart; the dividend
    leaves the results equity for 471."""
    _appropriate(books)
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")
    cadre = compute_cadre_i(books, 2025)
    assert cadre.result_of_period == pnl.net_result.quantize(Decimal("0.01"))
    assert cadre.reserves_end == Decimal("2000.00")
    assert cadre.carried_forward_end == (pnl.net_result - Decimal("12000")).quantize(
        Decimal("0.01")
    )
    assert compute_tax_return(books, 2025).cross_check_ok


def test_section_5_reads_the_trial_balance_postings(books):
    """The trial balance keeps the 69/79 lines as booked: section 5 reads them."""
    _appropriate(books)
    tb = {r.account_code: r for r in trial_balance(books, "2025-01-01", "2025-12-31")}
    assert tb["6920"].closing_debit == Decimal("2000")
    assert tb["694"].closing_debit == Decimal("10000")


def test_entity_breakdown_leaves_the_appropriation_out(books):
    _appropriate(books)
    report = pnl_by_entity(books, "2025-01-01", "2025-12-31")
    assert report.entity_net == Decimal("60000")
    assert report.entity_net + report.derived_adjustment == report.net_result


def test_a_carried_forward_appropriation_balances(books):
    """693 / 790 book the carried-forward result itself: still outside the result."""
    _je(
        books, "2025-12-31", "OD", "Bénéfice à reporter", ("693", "5000", "0"), ("140", "0", "5000")
    )
    books.commit()
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("60000")
    bs = balance_sheet(books, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    cadre = compute_cadre_i(books, 2025)
    # 693 moves nothing out of 13/14: the carried-forward result is the result.
    assert cadre.carried_forward_end == pnl.net_result.quantize(Decimal("0.01"))


def test_a_bnb_filed_year_keeps_the_result_it_was_deposited_with(books):
    """The guard: a filed exercise's 69/79 postings stay in its result."""
    _appropriate(books)
    _file_bnb(books, 2025)
    pnl = profit_and_loss(books, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("48000")
    assert pnl.appropriation_rows == ()
    assert {"6920", "694"} <= {r.account_code for r in pnl.rows}
    assert compute_fiscal_tax(books, 2025).pretax_result == Decimal("48000.00")
    bs = balance_sheet(books, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


def test_an_open_year_after_a_filed_one(books):
    """The 2026 appropriation leaves 2026's result; filed 2025 is untouched."""
    _appropriate(books)
    _file_bnb(books, 2025)
    filed_2025 = profit_and_loss(books, "2025-01-01", "2025-12-31").result_before_tax
    _je(books, "2026-03-01", "VEN", "Sales", ("400", "30000", "0"), ("700", "0", "30000"))
    _je(books, "2026-12-31", "OD", "Dotation", ("6921", "1000", "0"), ("133", "0", "1000"))
    books.commit()
    assert profit_and_loss(books, "2025-01-01", "2025-12-31").result_before_tax == filed_2025
    pnl_2026 = profit_and_loss(books, "2026-01-01", "2026-12-31")
    assert pnl_2026.result_before_tax == Decimal("30000")
    assert [r.account_code for r in pnl_2026.appropriation_rows] == ["6921"]
    # A window across both keeps the filed year's lines in the result.
    both = profit_and_loss(books, "2025-01-01", "2026-12-31")
    assert both.result_before_tax == Decimal("78000")
    assert [r.account_code for r in both.appropriation_rows] == ["6921"]
    bs = balance_sheet(books, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


def _figures(conn) -> dict:
    """Every figure the change could move, in a comparable form."""
    out: dict = {}
    for y in (2025, 2026):
        pnl = profit_and_loss(conn, f"{y}-01-01", f"{y}-12-31")
        out[("pnl", y)] = (
            [(r.account_code, r.amount) for r in pnl.rows],
            pnl.total_income,
            pnl.total_expenses,
            pnl.result_before_tax,
            pnl.tax_provision,
            pnl.net_result,
        )
        bs = filed_balance_sheet(conn, f"{y}-12-31")
        out[("bs", y)] = (
            [(r.account_code, r.balance) for r in bs.assets],
            [(r.account_code, r.balance) for r in bs.liabilities_equity],
            bs.total_assets,
        )
        fiscal = compute_fiscal_tax(conn, y)
        out[("fiscal", y)] = (fiscal.pretax_result, fiscal.taxable_base, fiscal.computed_total)
        cadre = compute_cadre_i(conn, y)
        out[("cadre_i", y)] = (cadre.carried_forward_end, cadre.reserves_end)
        entity = pnl_by_entity(conn, f"{y}-01-01", f"{y}-12-31")
        out[("entity", y)] = (entity.entity_net, entity.derived_adjustment)
    out["bnb"] = compute_annual_accounts(conn, 2026)["sections"]
    return out


@pytest.mark.parametrize("with_filed_appropriation", [False, True])
def test_figures_are_byte_identical_without_an_open_year_appropriation(
    books, monkeypatch, with_filed_appropriation
):
    """No 69/79 posting outside a BNB-filed exercise ⇒ every figure as before.

    "Before" is the same code with no account treated as appropriation, which
    is exactly the pre-change computation (the split is then never reached).
    """
    _je(books, "2026-03-01", "VEN", "Sales", ("400", "30000", "0"), ("700", "0", "30000"))
    _je(books, "2026-05-01", "ACH", "Repairs", ("6110", "4000", "0"), ("440", "0", "4000"))
    if with_filed_appropriation:
        _appropriate(books)
        _file_bnb(books, 2025)
    books.commit()
    new = _figures(books)
    monkeypatch.setattr(accounts_module, "is_appropriation_account", lambda code: False)
    old = _figures(books)
    assert new == old
