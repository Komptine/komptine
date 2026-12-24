"""Rubrics 66A / 66B / 76A / 76B follow the legal chart of accounts.

Annex 1 of the royal decree of 21 October 2018 splits the non-recurring charges and income
between operating (66A, 76A) and financial (66B, 76B), some of them on the fourth digit:

* 66B: 661 write-downs on financial fixed assets, 6621 provisions for financial risks, 6631
  losses on disposal of financial fixed assets, 668 other financial charges, 6691;
* 76B: 761, 7621, 7631, 769;
* everything else under 66 and 76 is operating.
"""

from __future__ import annotations

from decimal import Decimal

from komptine.bnb import _aggregate_pnl_rows, _compute_pnl_rubrics
from komptine.reports import PnlRow, TrialBalanceRow

_CHARGES = {
    "660": "100",  # non-recurring depreciation: operating
    "661": "200",  # write-downs on financial fixed assets: financial
    "6620": "10",
    "6621": "20",
    "6630": "1",
    "6631": "2",
    "664": "5",
    "667": "6",
    "668": "7",
    "6690": "3",
    "6691": "4",
}
_INCOME = {
    "760": "1000",
    "761": "2000",
    "7620": "30",
    "7621": "40",
    "7630": "50",
    "7631": "60",
    "764": "70",
    "768": "80",
    "769": "90",
}
_OPERATING_CHARGES = Decimal("125")  # 100 + 10 + 1 + 5 + 6 + 3
_FINANCIAL_CHARGES = Decimal("233")  # 200 + 20 + 2 + 7 + 4
_OPERATING_INCOME = Decimal("1230")  # 1000 + 30 + 50 + 70 + 80
_FINANCIAL_INCOME = Decimal("2190")  # 2000 + 40 + 60 + 90


def _rows() -> list[PnlRow]:
    return [PnlRow(code, code, Decimal(amount)) for code, amount in {**_CHARGES, **_INCOME}.items()]


def test_the_deposit_splits_operating_and_financial_by_the_legal_chart():
    net = _OPERATING_INCOME + _FINANCIAL_INCOME - _OPERATING_CHARGES - _FINANCIAL_CHARGES
    r = _aggregate_pnl_rows(_rows(), net)
    assert r["66A"] == _OPERATING_CHARGES
    assert r["66B"] == _FINANCIAL_CHARGES
    assert r["76A"] == _OPERATING_INCOME
    assert r["76B"] == _FINANCIAL_INCOME
    # Every account of 66 and 76 is in one rubric: the result of the rubrics is the result.
    assert r["9904"] == r["9905"] == net


def test_an_exercise_already_deposited_keeps_the_split_it_was_deposited_with():
    """660-664 operating, 665 financial, the rest in neither: the form of a filed year."""
    r = _aggregate_pnl_rows(_rows(), Decimal("0"), legal_chart=False)
    assert r["66A"] == Decimal("338")  # every 660-664: 100 + 200 + 10 + 20 + 1 + 2 + 5
    assert r["66B"] == Decimal("0")
    assert r["76A"] == Decimal("3250")
    assert r["76B"] == Decimal("0")


def test_the_trial_balance_view_splits_the_same_way():
    zero = Decimal(0)
    rows = [
        TrialBalanceRow(code, code, zero, zero, Decimal(amount), zero, Decimal(amount), zero)
        for code, amount in _CHARGES.items()
    ] + [
        TrialBalanceRow(code, code, zero, zero, zero, Decimal(amount), zero, Decimal(amount))
        for code, amount in _INCOME.items()
    ]
    r = _compute_pnl_rubrics(rows)
    assert (r["66A"], r["66B"]) == (_OPERATING_CHARGES, _FINANCIAL_CHARGES)
    assert (r["76A"], r["76B"]) == (_OPERATING_INCOME, _FINANCIAL_INCOME)
