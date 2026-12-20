"""A year deposited before the VAT line rules keeps the rules it was deposited with.

Three rules of the payment-linked engine apply to later deposits only: two identical VAT
lines of one document count twice, a sale line on a non-VAT grid stays out of the return, and once a
payroll entity is set the VAT of a payment with no entity is kept in the trial balance.
komptine recomputes every year on every read, so these rules would move the figures of an
exercise already deposited at the BNB, and its year-close snapshot would no longer match
(``design/core-principles.md``, « A rule changed after a deposit keeps its old form »).
An exercise deposited before ``vat.VAT_LINE_RULES_SINCE`` keeps the old rules; one
deposited on or after it was deposited with the new ones and keeps those.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import vat_expansion_adjustments
from komptine.vat import (
    VAT_LINE_RULES_SINCE,
    compute_vat_accrual_comparison,
    compute_vat_return,
    vat_grid_detail,
    vat_line_rules_legacy_years,
)
from komptine.year_close import close_year, integrity_check
from tests.test_vat_return_defects import _paid_document

BEFORE = "2026-06-30"  # deposited before the rules: the old ones stay
AFTER = "2026-11-20"  # deposited with the rules: the new ones stay
LINE = ("0.21", "100.00", "21.00", "82")


@pytest.fixture
def books(db_conn):
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    db_conn.commit()
    return db_conn


def _file(conn, year: int, filed_at: str) -> None:
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) VALUES (?, ?, 'tester')",
        (year, filed_at),
    )
    conn.commit()


def _payroll_with_a_paid_purchase_without_entity(conn) -> None:
    conn.execute("INSERT INTO entities (id, name, entity_type) VALUES (9, 'Paie', 'supplier')")
    conn.execute("INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '9')")
    _paid_document(conn, 3, "purchase_invoice", [LINE])  # paid by a payment with no entity


def _vat_on_411(conn) -> Decimal:
    _adj, d411, _c411, *_ = vat_expansion_adjustments(
        conn, from_date="2025-01-01", to_date="2025-12-31", exclude_ouv=True
    )
    return d411


def test_the_rules_date_and_who_keeps_the_old_ones(books):
    assert VAT_LINE_RULES_SINCE == "2026-11-17"
    assert vat_line_rules_legacy_years(books) == frozenset()
    _file(books, 2024, AFTER)
    _file(books, 2025, BEFORE)
    assert vat_line_rules_legacy_years(books) == {2025}


@pytest.mark.parametrize(("filed_at", "counted"), [(None, 2), (AFTER, 2), (BEFORE, 1)])
def test_identical_lines(books, filed_at, counted):
    _paid_document(books, 1, "purchase_invoice", [LINE, LINE])
    if filed_at:
        _file(books, 2025, filed_at)
    grids = compute_vat_return(books, 2025, 1).grids
    assert (grids["82"], grids["59"]) == (Decimal("100.00") * counted, Decimal("21.00") * counted)
    detail = vat_grid_detail(books, 2025, 1, "59")
    assert sum((i.grid_contribution for i in detail), Decimal(0)) == grids["59"]
    (quarter,) = compute_vat_accrual_comparison(books).quarters
    assert quarter.accrual_71 == -grids["59"]


@pytest.mark.parametrize(("filed_at", "grid_46"), [(None, "0"), (AFTER, "0"), (BEFORE, "49.98")])
def test_non_vat_sale_lines(books, filed_at, grid_46):
    _paid_document(
        books,
        2,
        "sale_invoice",
        [
            ("0.21", "100.00", "21.00", "03"),
            ("0", "50.00", "0", "OTHER"),
            ("0", "-0.02", "0", "WRITEOFF"),
        ],
    )
    if filed_at:
        _file(books, 2025, filed_at)
    assert compute_vat_return(books, 2025, 1).grids["46"] == Decimal(grid_46)
    detail = vat_grid_detail(books, 2025, 1, "46")
    assert sum((i.grid_contribution for i in detail), Decimal(0)) == Decimal(grid_46)


@pytest.mark.parametrize(("filed_at", "on_411"), [(None, "21.00"), (AFTER, "21.00"), (BEFORE, "0")])
def test_a_payment_without_entity_once_a_payroll_entity_is_set(books, filed_at, on_411):
    _payroll_with_a_paid_purchase_without_entity(books)
    if filed_at:
        _file(books, 2025, filed_at)
    assert _vat_on_411(books) == Decimal(on_411)
    assert compute_vat_return(books, 2025, 1).grids["59"] == Decimal("21.00")  # always kept


def _close_with_the_old_rules(conn, monkeypatch) -> None:
    """Close 2025 as komptine closed it before the rules: its snapshot holds the old figures."""
    with monkeypatch.context() as m:
        m.setattr("komptine.vat.vat_line_rules_legacy_years", lambda *_a, **_k: frozenset({2025}))
        close_year(conn, 2025, closed_by="tester", force_warnings=True)


def test_a_year_deposited_before_the_rules_stays_clean(books, monkeypatch):
    """Frozen with the old rules, deposited, then read by the new code."""
    _payroll_with_a_paid_purchase_without_entity(books)
    _close_with_the_old_rules(books, monkeypatch)
    _file(books, 2025, BEFORE)
    assert integrity_check(books, 2025)["is_clean"] is True


def test_without_its_deposit_date_the_same_year_would_drift(books, monkeypatch):
    """What the guard prevents: the same snapshot, read with the new rules, shows a drift."""
    _payroll_with_a_paid_purchase_without_entity(books)
    _close_with_the_old_rules(books, monkeypatch)
    _file(books, 2025, AFTER)
    assert integrity_check(books, 2025)["is_clean"] is False
