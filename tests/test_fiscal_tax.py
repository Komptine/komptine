"""Tests for the fiscal tax-provision engine.

The synthetic 670 P&L charge / derived 450 liability are computed from the
BizTax fiscal computation (pre-tax result + non-tax DNA − investment
deduction − fiscal loss carryforward, SME rates). These tests cover the engine itself, its
injection into the P&L/balance sheet, and the invariants the issue demands.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import (
    FILED_PROVISION_SECTION,
    LOSS_DEDUCTION_SECTION,
    CarryforwardStock,
    StockLot,
    _assert_stock_conserved,
    _consume_lots,
    clear_enrolled_tax,
    clear_loss_deduction_block,
    compute_cadre_vi,
    compute_fiscal_tax,
    compute_tax_return,
    fiscal_details_for_range,
    load_enrolled_tax,
    load_filed_provision,
    load_loss_deduction_block,
    lot_expiry,
    lot_regime,
    save_biztax_filing_data,
    save_enrolled_tax,
    save_filed_provision,
    save_liberalites,
    save_loss_deduction_block,
)
from komptine.exceptions import KomptineError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import balance_sheet, compute_tax_provision, dna_report, profit_and_loss
from komptine.year_close import close_year, mark_bnb_filed

ZERO = Decimal("0")


def _base_accounts(conn):
    add_account(conn, "100", "Capital", "equity")
    add_account(conn, "141", "Résultat reporté", "equity")
    add_account(conn, "550", "Banque", "asset")
    add_account(conn, "6110", "Entretien", "expense")
    add_account(conn, "6130", "Frais de restaurant", "expense")
    add_account(conn, "700", "Ventes", "income")


def _opening(conn, date, cash="100000", capital=None, loss_141=None):
    lines = [JournalEntryLine("550", Decimal(cash), ZERO)]
    if loss_141:
        lines.append(JournalEntryLine("141", Decimal(loss_141), ZERO))
    cap = capital if capital is not None else str(Decimal(cash) + Decimal(loss_141 or "0"))
    lines.append(JournalEntryLine("100", ZERO, Decimal(cap)))
    create_journal_entry(conn, date, "OUV", "Opening", lines)


def _sale(conn, date, amount):
    create_journal_entry(
        conn,
        date,
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal(amount), ZERO),
            JournalEntryLine("700", ZERO, Decimal(amount)),
        ],
    )


def _expense(conn, date, amount, account="6110"):
    create_journal_entry(
        conn,
        date,
        "ACH",
        "Expense",
        [
            JournalEntryLine(account, Decimal(amount), ZERO),
            JournalEntryLine("550", ZERO, Decimal(amount)),
        ],
    )


# ---------------------------------------------------------------------------
# Zero-DNA equivalence: with no DNA, no deductions and accounting == fiscal
# losses, the new provision equals the old accounting-based one to the cent.
# ---------------------------------------------------------------------------


def test_zero_dna_equivalence_single_year(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "80000")
    _expense(db_conn, "2025-04-01", "30000")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("50000")
    # Old engine: compute_tax_provision(pretax, sme=False, carried=0).
    assert pnl.tax_provision == compute_tax_provision(Decimal("50000"))
    assert pnl.tax_provision == Decimal("12500")
    detail = pnl.tax_details[-1]
    assert detail.non_tax_dna == ZERO
    assert detail.taxable_base == Decimal("50000")


def test_zero_dna_equivalence_loss_chain(db_conn):
    """Accounting == fiscal loss carryforward when no DNA exists."""
    _base_accounts(db_conn)
    _opening(db_conn, "2023-01-01", loss_141="20000")
    _expense(db_conn, "2023-06-01", "10000")  # 2023 loss
    _sale(db_conn, "2024-06-01", "40000")  # 2024 profit 40000
    db_conn.commit()

    # Losses entering 2024 = 20000 (OUV) + 10000 (2023) = 30000.
    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    detail = pnl.tax_details[-1]
    assert detail.opening_fiscal_losses == Decimal("30000")
    assert detail.losses_consumed == Decimal("30000")
    assert detail.taxable_base == Decimal("10000")
    assert pnl.tax_provision == Decimal("2500")
    # Same figure the old accounting replay would have produced.
    assert pnl.tax_provision == compute_tax_provision(
        Decimal("40000"), carried_losses=Decimal("30000")
    )


# ---------------------------------------------------------------------------
# DNA-driven divergence: provision == fiscal total, not accounting × rate.
# ---------------------------------------------------------------------------


def test_dna_raises_provision_above_accounting_rate(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "50000")
    _expense(db_conn, "2025-05-01", "10000", account="6130")  # restaurant, 69% deductible
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("40000")
    detail = pnl.tax_details[-1]
    # 31% of the 10k restaurant spend is DNA.
    assert detail.non_tax_dna == Decimal("3100.00")
    assert detail.taxable_base == Decimal("43100.00")
    assert pnl.tax_provision == Decimal("10775.00")  # 25% of 43,100 — not 10,000
    assert pnl.tax_provision != compute_tax_provision(pnl.result_before_tax)

    # The DNA report's 670 row carries the fiscal provision; Cadre III adds it
    # back so the BizTax base is invariant to the provision size.
    tax_return = compute_tax_return(db_conn, 2025)
    assert tax_return.cadre_iii.tax_provision_dna == Decimal("10775.00")
    assert tax_return.cadre_viii.taxable_base == Decimal("43100.00")
    assert tax_return.fiscal_tax.computed_total == Decimal("10775.00")
    assert tax_return.cross_check_ok


def test_dna_report_provision_free_variant_has_no_670(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "50000")
    _expense(db_conn, "2025-05-01", "10000", account="6130")
    db_conn.commit()

    with_tax = dna_report(db_conn, 2025)
    without_tax = dna_report(db_conn, 2025, include_tax_provision=False)
    assert any(r.account_code == "670" for r in with_tax.rows)
    assert not any(r.account_code == "670" for r in without_tax.rows)
    assert (
        with_tax.total_non_deductible - without_tax.total_non_deductible
        == profit_and_loss(db_conn, "2025-01-01", "2025-12-31").tax_provision
    )


# ---------------------------------------------------------------------------
# Art. 206 basketing at the €1M threshold.
# ---------------------------------------------------------------------------


def test_fiscal_loss_basketing_above_threshold(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", cash="100000", loss_141="2000000")
    _sale(db_conn, "2025-02-01", "1500000")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2025)
    # Offsettable: 1M + 70% of the 500k above = 1.35M.
    assert fiscal.opening_fiscal_losses == Decimal("2000000")
    assert fiscal.losses_consumed == Decimal("1350000.00")
    assert fiscal.taxable_base == Decimal("150000.00")
    assert fiscal.remaining_fiscal_losses == Decimal("650000.00")


def test_the_loss_limit_is_40_per_cent_for_an_exercise_started_in_2023(db_conn):
    """Programme law of 26 December 2022: 40 % for a period starting from 1 January 2023,
    70 % again for one starting from 1 January 2024."""
    _base_accounts(db_conn)
    _opening(db_conn, "2022-01-01", cash="100000", loss_141="2000000")
    _sale(db_conn, "2023-02-01", "1500000")
    _sale(db_conn, "2024-02-01", "1500000")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2023)
    # Offsettable: 1M + 40 % of the 500k above = 1.2M.
    assert fiscal.losses_consumed == Decimal("1200000.00")
    assert fiscal.taxable_base == Decimal("300000.00")
    assert fiscal.remaining_fiscal_losses == Decimal("800000.00")
    assert fiscal.loss_limit_rate == Decimal("0.40")
    assert fiscal.losses_held_back == Decimal("300000.00")

    later = compute_fiscal_tax(db_conn, 2024)
    # 800k left: under the limit of 1M + 70 % of 500k, so all of it is used.
    assert later.losses_consumed == Decimal("800000.00")
    assert later.loss_limit_rate == Decimal("0.70")
    assert later.losses_held_back == Decimal("0.00")


def test_a_small_company_in_its_first_four_periods_has_no_loss_limit(db_conn):
    """Art. 207 al. 6 CIR92: the limit does not reach the art. 206 losses of a small company
    in its first four taxable periods. Both facts are recorded, never guessed."""
    from komptine.biztax import save_constitution_date, save_small_company

    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", cash="100000", loss_141="2000000")
    _sale(db_conn, "2025-02-01", "1500000")
    db_conn.commit()

    limited = compute_fiscal_tax(db_conn, 2025)
    assert limited.losses_consumed == Decimal("1350000.00")  # nothing recorded: the limit
    assert limited.loss_limit_lifted is False
    assert limited.losses_held_back == Decimal("150000.00")
    said = [str(w) for w in compute_tax_return(db_conn, 2025).warnings]
    assert any("art. 207 al. 5" in w and "150000.00" in w and "70 %" in w for w in said)

    save_constitution_date(db_conn, "2024-03-01", basis="acte constitutif", username="tester")
    save_small_company(db_conn, 2025, applies=True, basis="1 ETP, CA 1,5 M, bilan 0,2 M")
    db_conn.commit()

    lifted = compute_fiscal_tax(db_conn, 2025)
    assert lifted.loss_limit_lifted is True
    assert lifted.losses_consumed == Decimal("1500000.00")
    assert lifted.taxable_base == Decimal("0.00")
    assert lifted.remaining_fiscal_losses == Decimal("500000.00")
    assert lifted.losses_held_back == Decimal("0.00")
    said = [str(w) for w in compute_tax_return(db_conn, 2025).warnings]
    assert not any("art. 207 al. 5" in w for w in said)


def test_a_return_filed_before_these_rules_keeps_the_limit_it_was_filed_with(db_conn):
    """An exercise started in 2023 whose return was filed with 70 % stays at 70 %."""
    from komptine.biztax import FISCAL_RULES_SINCE

    _base_accounts(db_conn)
    _opening(db_conn, "2022-01-01", cash="100000", loss_141="2000000")
    _sale(db_conn, "2023-02-01", "1500000")
    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, biztax_filed_at) VALUES (?, ?, ?)",
        (2023, "2024-06-30", "2024-09-30 10:00:00"),
    )
    db_conn.commit()
    assert FISCAL_RULES_SINCE > "2024-09-30"

    fiscal = compute_fiscal_tax(db_conn, 2023)
    assert fiscal.loss_limit_rate == Decimal("0.70")
    assert fiscal.losses_consumed == Decimal("1350000.00")


# ---------------------------------------------------------------------------
# The injected provision is the tax alone — no sanction is modelled.
# ---------------------------------------------------------------------------


def test_provision_carries_the_tax_and_no_accroissement(db_conn):
    """art. 444 is the administration's sanction on enrolment, not a computed figure."""
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "40000")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    detail = pnl.tax_details[-1]
    assert detail.computed_total == Decimal("10000.00")
    assert pnl.tax_provision == Decimal("10000.00")

    # The balance sheet's derived 450 carries the same amount, tagged per year.
    bs = balance_sheet(db_conn, "2025-12-31")
    row_450 = next(r for r in bs.liabilities_equity if r.account_code == "450")
    assert row_450.balance == Decimal("10000.00")
    assert any("Impôt estimé 2025" in s.account_label for s in row_450.subrows)


# ---------------------------------------------------------------------------
# Enrolled-assessment override.
# ---------------------------------------------------------------------------


def test_enrolled_assessment_does_not_touch_the_accounts(db_conn):
    """An AER feeds nothing — not the declaration, not the accounts.

    The provision is computed from the books for every exercise.  Where a
    réclamation window has lapsed the excess is recognised as a separate
    booked write-off, never by rewriting this figure.
    """
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "40000")
    save_enrolled_tax(db_conn, 2025, amount="1500.00", reference="AER test", note="assessment")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    detail = pnl.tax_details[-1]
    assert detail.computed_total == Decimal("10000.00")
    # The provision is the computed one — the enrolled 1,500.00 is nowhere in the P&L.
    assert pnl.tax_provision == Decimal("10000.00")
    assert pnl.net_result == Decimal("40000") - Decimal("10000.00")

    # The declaration is unaffected too.
    tax_return = compute_tax_return(db_conn, 2025)
    assert tax_return.fiscal_tax.computed_total == Decimal("10000.00")
    assert tax_return.cross_check_ok

    # Balance sheet 450 carries the computed estimate, labelled as such — the
    # AER reference never leaks into the accounts.
    bs = balance_sheet(db_conn, "2025-12-31")
    row_450 = next(r for r in bs.liabilities_equity if r.account_code == "450")
    assert row_450.balance == Decimal("10000.00")
    assert all("enrôlé" not in s.account_label for s in row_450.subrows)

    # The register itself still holds the AER, untouched — it is data about
    # the administration's claim, consumed by no report.
    assert load_enrolled_tax(db_conn, 2025).amount == Decimal("1500.00")

    # Clearing it changes nothing in the accounts.
    clear_enrolled_tax(db_conn, 2025, username="tester", reason="test correction")
    db_conn.commit()
    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.tax_provision == Decimal("10000.00")


def test_fiscal_tax_never_reads_the_enrolled_register(db_conn, monkeypatch):
    """Structural guard: the engine must not even look at the register."""
    import komptine.biztax as biztax_mod

    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "40000")
    save_enrolled_tax(db_conn, 2025, amount="99999.99", reference="AER AJ2026/X")
    db_conn.commit()

    def _boom(*_a, **_k):  # pragma: no cover - must never run
        raise AssertionError("compute_fiscal_tax must not read the AER register")

    monkeypatch.setattr(biztax_mod, "load_enrolled_tax", _boom)
    assert compute_fiscal_tax(db_conn, 2025).computed_total == Decimal("10000.00")
    assert profit_and_loss(db_conn, "2025-01-01", "2025-12-31").tax_provision == Decimal("10000.00")


def test_enrolled_on_zero_base_leaves_the_loss_year_alone(db_conn):
    """An assessment on a zero computed base.

    The published loss year stays a loss year — the enrolled 1,000.00 is a
    claim, not a charge on that exercise's result.
    """
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _expense(db_conn, "2025-06-01", "5000")  # loss year, computed tax 0
    save_enrolled_tax(db_conn, 2025, amount="1000.00", reference="AER test")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("-5000")
    assert pnl.tax_details[-1].computed_total == ZERO
    assert pnl.tax_provision == ZERO
    assert pnl.net_result == Decimal("-5000")
    assert pnl.tax_details[-1].remaining_fiscal_losses == Decimal("5000.00")


def test_enrolled_tax_exempt_from_filed_lock(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "40000")
    # Mark the year BizTax-filed directly (unit-test shortcut).
    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by, "
        "biztax_filed_at, biztax_filed_by) "
        "VALUES (2025, datetime('now'), 'test', datetime('now'), 'test')"
    )
    db_conn.commit()

    # Ordinary sections are locked...
    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2025, "IX", {"amount": "1"})
    # ...the enrolled_tax section is refused by the generic writer...
    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2025, "enrolled_tax", {"amount": "1"})
    # ...but the dedicated writer works despite the filing.
    save_enrolled_tax(db_conn, 2025, amount="9999.99", reference="AER AJ2026/9")
    db_conn.commit()
    assert load_enrolled_tax(db_conn, 2025).amount == Decimal("9999.99")


def test_enrolled_register_moves_nothing_at_all(db_conn):
    """Setting/clearing an AER leaves every computed figure byte-identical."""
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "40000")
    _expense(db_conn, "2025-04-01", "5000", account="6130")
    db_conn.commit()

    def _snapshot() -> tuple:
        tr = compute_tax_return(db_conn, 2025)
        pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
        bs = balance_sheet(db_conn, "2025-12-31")
        return (repr(tr), repr(pnl), repr(bs))

    before = _snapshot()

    save_enrolled_tax(db_conn, 2025, amount="31337.00", reference="AER AJ2026/7")
    db_conn.commit()
    assert _snapshot() == before

    clear_enrolled_tax(db_conn, 2025, username="tester", reason="test correction")
    db_conn.commit()
    assert _snapshot() == before


def test_enrolled_tax_validation(db_conn):
    with pytest.raises(ValueError):
        save_enrolled_tax(db_conn, 2025, amount="not-a-number", reference="AER")
    with pytest.raises(ValueError):
        save_enrolled_tax(db_conn, 2025, amount="-1", reference="AER")
    with pytest.raises(ValueError):
        save_enrolled_tax(db_conn, 2025, amount="100", reference="   ")
    assert load_enrolled_tax(db_conn, 2025) is None


# ---------------------------------------------------------------------------
# Long first exercise (pnl_year_groups): tax lands on the exercise END year.
# ---------------------------------------------------------------------------


def _merged_exercise_db(conn):
    _base_accounts(conn)
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2021, 2022]]')"
    )
    _opening(conn, "2021-11-01")
    _sale(conn, "2021-12-01", "10000")
    _sale(conn, "2022-06-01", "30000")
    conn.commit()


def test_merged_exercise_tax_on_end_year_only(db_conn):
    _merged_exercise_db(db_conn)

    pnl_2021 = profit_and_loss(db_conn, "2021-01-01", "2021-12-31")
    assert pnl_2021.tax_provision == ZERO
    assert pnl_2021.tax_details == ()

    # The 2022 P&L carries the tax of the WHOLE 2021–2022 exercise.
    pnl_2022 = profit_and_loss(db_conn, "2022-01-01", "2022-12-31")
    detail = pnl_2022.tax_details[-1]
    assert detail.exercise_years == (2021, 2022)
    assert detail.pretax_result == Decimal("40000")
    assert pnl_2022.tax_provision == Decimal("10000.00")

    # A range covering the whole exercise shows the same tax exactly once.
    pnl_group = profit_and_loss(db_conn, "2021-01-01", "2022-12-31")
    assert pnl_group.tax_provision == Decimal("10000.00")

    # And the balance sheet attributes it to 2022.
    bs = balance_sheet(db_conn, "2022-12-31")
    row_450 = next(r for r in bs.liabilities_equity if r.account_code == "450")
    assert row_450.balance == Decimal("10000.00")
    assert any("2022" in s.account_label for s in row_450.subrows)
    assert bs.total_assets == bs.total_liabilities_equity


def test_merged_exercise_fiscal_range_details(db_conn):
    _merged_exercise_db(db_conn)
    # No exercise ends in 2021.
    assert fiscal_details_for_range(db_conn, "2021-01-01", "2021-12-31") == ()
    details = fiscal_details_for_range(db_conn, "2021-01-01", "2022-12-31")
    assert [d.year for d in details] == [2022]


# ---------------------------------------------------------------------------
# Range semantics: a mid-year slice carries no annual tax.
# ---------------------------------------------------------------------------


def test_partial_year_slice_carries_no_tax(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-09-15", "40000")
    db_conn.commit()

    h2 = profit_and_loss(db_conn, "2025-07-01", "2025-12-31")
    assert h2.result_before_tax == Decimal("40000")
    assert h2.tax_provision == ZERO
    assert h2.tax_details == ()

    # A from-January range truncated mid-year keeps the running estimate
    # (the open-year balance-sheet view).
    ytd = profit_and_loss(db_conn, "2025-01-01", "2025-10-01")
    assert ytd.tax_provision == Decimal("10000.00")


# ---------------------------------------------------------------------------
# Booked 670 + synthetic provision must be ADDITIVE in the DNA report — the
# injection never clobbers a genuinely booked 670 balance.
# ---------------------------------------------------------------------------


def _booked_670(conn, date, amount):
    """Book a 670 tax charge on the ledger, as books kept before komptine may carry one."""
    amt = Decimal(amount)
    if amt >= ZERO:
        lines = [
            JournalEntryLine("670", amt, ZERO),
            JournalEntryLine("550", ZERO, amt),
        ]
    else:
        lines = [
            JournalEntryLine("550", -amt, ZERO),
            JournalEntryLine("670", ZERO, -amt),
        ]
    create_journal_entry(conn, date, "OD", "Booked tax charge", lines)


def test_booked_670_added_to_synthetic_provision(db_conn):
    _base_accounts(db_conn)
    add_account(db_conn, "670", "Impôts belges sur le résultat", "expense")
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "50000")
    _booked_670(db_conn, "2025-06-01", "700")
    db_conn.commit()

    # Booked 670 is DNA at 0%, so it cancels out of the fiscal base:
    # pretax 49,300 + non-tax DNA 700 = base 50,000 → provision 12,500.
    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("49300")
    assert pnl.tax_provision == Decimal("12500")
    assert pnl.net_result == Decimal("36800")

    # The DNA 670 row = booked + synthetic, not just the synthetic part.
    dna = dna_report(db_conn, 2025)
    row_670 = next(r for r in dna.rows if r.account_code == "670")
    assert row_670.expense_amount == Decimal("13200")
    assert row_670.non_deductible_amount == Decimal("13200")

    # Cadre III (→ XBRL fact 1302) carries the full amount and the
    # cadre-derived base ties with the fiscal engine — no warning.
    tax_return = compute_tax_return(db_conn, 2025)
    assert tax_return.cadre_iii.tax_provision_dna == Decimal("13200")
    assert tax_return.cadre_viii.taxable_base == Decimal("50000")
    assert tax_return.cross_check_ok
    assert not any("Taxable base from cadres" in w for w in tax_return.warnings)


def test_negative_booked_670_added_not_clobbered(db_conn):
    """A 670 credit clearing an opening 450."""
    _base_accounts(db_conn)
    add_account(db_conn, "670", "Impôts belges sur le résultat", "expense")
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "50000")
    _booked_670(db_conn, "2025-06-01", "-200")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.result_before_tax == Decimal("50200")
    assert pnl.tax_provision == Decimal("12500")

    dna = dna_report(db_conn, 2025)
    row_670 = next(r for r in dna.rows if r.account_code == "670")
    assert row_670.expense_amount == Decimal("12300")

    tax_return = compute_tax_return(db_conn, 2025)
    assert tax_return.cadre_viii.taxable_base == Decimal("50000")
    assert tax_return.cross_check_ok


def test_booked_670_zero_provision_unchanged(db_conn):
    """Loss year with a booked 670: no injection,
    the booked balance alone is reported."""
    _base_accounts(db_conn)
    add_account(db_conn, "670", "Impôts belges sur le résultat", "expense")
    _opening(db_conn, "2025-01-01")
    _expense(db_conn, "2025-04-01", "10000")
    _booked_670(db_conn, "2025-06-01", "700")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.tax_provision == ZERO

    dna = dna_report(db_conn, 2025)
    row_670 = next(r for r in dna.rows if r.account_code == "670")
    assert row_670.expense_amount == Decimal("700")
    assert row_670.non_deductible_amount == Decimal("700")


def test_booked_670_stays_in_provision_free_variant(db_conn):
    """The fiscal engine's non-tax DNA pass keeps the booked 670 (it is
    genuine DNA) while never injecting the synthetic provision."""
    _base_accounts(db_conn)
    add_account(db_conn, "670", "Impôts belges sur le résultat", "expense")
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "50000")
    _booked_670(db_conn, "2025-06-01", "700")
    db_conn.commit()

    without_tax = dna_report(db_conn, 2025, include_tax_provision=False)
    row_670 = next(r for r in without_tax.rows if r.account_code == "670")
    assert row_670.expense_amount == Decimal("700")

    with_tax = dna_report(db_conn, 2025)
    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert with_tax.total_non_deductible - without_tax.total_non_deductible == pnl.tax_provision


# ---------------------------------------------------------------------------
# Forclusion + the write-off overlay.
# ---------------------------------------------------------------------------


def test_reclamation_deadline_counts_three_working_days_then_a_year():
    """Art. 371 CIR92: three working days from dispatch, then a year."""
    import datetime

    from komptine.biztax import reclamation_deadline

    # Dispatched Fri 03.03.1995 → Mon/Tue/Wed → 08.03.1996.
    assert reclamation_deadline("1995-03-03") == datetime.date(1996, 3, 8)
    # Dispatched Fri 17.10.1997 → 22.10.1998.
    assert reclamation_deadline("1997-10-17") == datetime.date(1998, 10, 22)
    # Dispatched Mon 02.06.1997 → Tue/Wed/Thu → 05.06.1998.
    assert reclamation_deadline("1997-06-02") == datetime.date(1998, 6, 5)
    # Dispatched Fri 10.05.1996 → 15.05.1997.
    assert reclamation_deadline("1996-05-10") == datetime.date(1997, 5, 15)
    # The delay runs from DISPATCH, never from the date d'exécutoire: a rôle
    # exécutoire on Fri 30.05.1997, three days before that Monday's dispatch.
    assert reclamation_deadline("1997-05-30") != reclamation_deadline("1997-06-02")


def test_aer_status_and_write_off_overlay():
    import datetime

    from komptine.biztax import EnrolledTax, aer_status, write_off_due

    computed = Decimal("1234.56")
    aer = EnrolledTax(
        amount=Decimal("12345.67"), reference="AER AJ2024", dispatch_date="1997-06-02"
    )

    # While the delay runs: open, nothing to book.
    day_before = datetime.date(1998, 6, 4)
    assert aer_status(aer, today=day_before) == "open"
    assert write_off_due(computed, aer, today=day_before) is None
    # The deadline day itself is still open.
    assert aer_status(aer, today=datetime.date(1998, 6, 5)) == "open"

    # Once forclos: the excess is definitively borne.
    after = datetime.date(1998, 6, 6)
    assert aer_status(aer, today=after) == "lapsed"
    assert write_off_due(computed, aer, today=after) == Decimal("11111.11")

    # A pending réclamation suspends forclusion — no overlay, ever, until
    # the decision.
    contested = EnrolledTax(
        amount=aer.amount, reference=aer.reference, dispatch_date=aer.dispatch_date, contested=True
    )
    assert aer_status(contested, today=after) == "contested"
    assert write_off_due(computed, contested, today=after) is None

    # No dispatch date → unknown, never silently treated as lapsed.
    undated = EnrolledTax(amount=aer.amount, reference=aer.reference)
    assert aer_status(undated, today=after) == "unknown"
    assert write_off_due(computed, undated, today=after) is None
    assert aer_status(None, today=after) == "none"


def test_write_off_sized_on_the_amount_actually_borne():
    """Enrolled 23,456.78, of which 18,000.00 restituted: 5,456.78 borne."""
    import datetime

    from komptine.biztax import EnrolledTax, write_off_due

    after = datetime.date(1998, 7, 26)
    aer = EnrolledTax(
        amount=Decimal("23456.78"),
        reference="AER AJ2023 art. 000.000.001",
        dispatch_date="1996-05-10",
        borne_amount=Decimal("5456.78"),
    )
    # Sized on what was borne, not on the AER's face value...
    assert write_off_due(Decimal("4000.00"), aer, today=after) == Decimal("1456.78")
    # ...and nothing is booked when we computed MORE than was borne.
    assert write_off_due(Decimal("12345.67"), aer, today=after) is None


def test_enrolled_register_round_trips_the_new_fields(db_conn):
    save_enrolled_tax(
        db_conn,
        2023,
        amount="12345.67",
        reference="AER AJ2024 art. 000.000.002",
        dispatch_date="1997-06-02",
        contested=True,
        borne_amount="5456.78",
    )
    db_conn.commit()
    aer = load_enrolled_tax(db_conn, 2023)
    assert aer.dispatch_date == "1997-06-02"
    assert aer.contested is True
    assert aer.borne_amount == Decimal("5456.78")

    # Defaults stay empty rather than guessed.
    save_enrolled_tax(db_conn, 2022, amount="100", reference="AER")
    db_conn.commit()
    bare = load_enrolled_tax(db_conn, 2022)
    assert (bare.dispatch_date, bare.contested, bare.borne_amount) == (None, False, None)

    with pytest.raises(ValueError):
        save_enrolled_tax(db_conn, 2021, amount="1", reference="AER", dispatch_date="not-a-date")
    with pytest.raises(ValueError):
        save_enrolled_tax(db_conn, 2021, amount="1", reference="AER", borne_amount="-5")


# ---------------------------------------------------------------------------
# Art. 206/3 §1 CIR92 prior-loss deduction block.
# ---------------------------------------------------------------------------


def test_no_flag_means_not_blocked(db_conn):
    """Zero rows ⇒ the plain computation, field for field."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    db_conn.commit()

    assert load_loss_deduction_block(db_conn, 2024) is None
    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.loss_deduction_blocked is False
    assert fiscal.loss_block_basis is None
    assert fiscal.loss_block_reference is None
    assert fiscal.losses_consumed == Decimal("30000")
    assert fiscal.taxable_base == Decimal("10000")
    assert fiscal.remaining_fiscal_losses == ZERO


def test_blocked_profitable_year_taxes_gross_base_and_keeps_pool(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    save_loss_deduction_block(
        db_conn,
        2024,
        blocked=True,
        basis="accroissement_20pct",
        reference="AER AJ2025 art. 999.999.999",
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.loss_deduction_blocked is True
    assert fiscal.loss_block_basis == "accroissement_20pct"
    assert fiscal.loss_block_reference == "AER AJ2025 art. 999.999.999"
    # Tax on the whole fiscal result...
    assert fiscal.losses_consumed == ZERO
    assert fiscal.taxable_base == Decimal("40000")
    assert fiscal.computed_total == compute_tax_provision(Decimal("40000"))
    # ...and the pool carries forward untouched.
    assert fiscal.opening_fiscal_losses == Decimal("30000")
    assert fiscal.remaining_fiscal_losses == Decimal("30000")

    # Cadre VII / VIII and the XBRL facts behind them follow the engine.
    tr = compute_tax_return(db_conn, 2024)
    assert tr.cadre_vii.losses_consumed == ZERO
    assert tr.cadre_vii.remaining_losses == Decimal("30000")
    assert tr.cadre_viii.prior_losses_deducted == ZERO
    assert tr.cadre_viii.taxable_base == Decimal("40000")
    assert tr.fiscal_tax.loss_deduction_blocked is True


def test_blocked_loss_year_still_grows_the_pool(db_conn):
    """The block bars deduction, not loss creation."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _expense(db_conn, "2024-06-01", "10000")
    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="imposition_office")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.taxable_base == ZERO
    assert fiscal.losses_consumed == ZERO
    assert fiscal.remaining_fiscal_losses == Decimal("40000")
    assert fiscal.computed_total == ZERO


def test_block_propagates_through_the_multi_year_replay(db_conn):
    """A block in year N leaves N+1 a bigger opening pool to deduct from."""
    _base_accounts(db_conn)
    _opening(db_conn, "2023-01-01", loss_141="30000")
    _sale(db_conn, "2023-06-01", "40000")  # 2023 profit 40000
    _sale(db_conn, "2024-06-01", "5000")  # 2024 profit 5000
    db_conn.commit()

    # Unblocked: 2023 burns the whole 30000 pool, 2024 has nothing left.
    unblocked_2024 = compute_fiscal_tax(db_conn, 2024)
    assert unblocked_2024.opening_fiscal_losses == ZERO
    assert unblocked_2024.taxable_base == Decimal("5000")

    save_loss_deduction_block(db_conn, 2023, blocked=True, basis="accroissement_10pct")
    db_conn.commit()

    blocked_2023 = compute_fiscal_tax(db_conn, 2023)
    assert blocked_2023.taxable_base == Decimal("40000")
    assert blocked_2023.remaining_fiscal_losses == Decimal("30000")
    # 2024 is NOT itself blocked, so it deducts the preserved pool.
    then_2024 = compute_fiscal_tax(db_conn, 2024)
    assert then_2024.loss_deduction_blocked is False
    assert then_2024.opening_fiscal_losses == Decimal("30000")
    assert then_2024.losses_consumed == Decimal("5000")
    assert then_2024.taxable_base == ZERO
    assert then_2024.remaining_fiscal_losses == Decimal("25000")


def test_block_flows_through_to_the_injected_provision(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_10pct")
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    detail = pnl.tax_details[-1]
    assert detail.taxable_base == Decimal("40000")
    assert detail.computed_total == Decimal("10000.00")
    assert pnl.tax_provision == Decimal("10000.00")


def test_recorded_but_not_blocked_row_changes_nothing(db_conn):
    """A deliberate "checked, not blocked" finding is inert."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    save_loss_deduction_block(
        db_conn, 2024, blocked=False, basis="", note="AER carries no accroissement"
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.loss_deduction_blocked is False
    assert fiscal.losses_consumed == Decimal("30000")
    assert fiscal.taxable_base == Decimal("10000")


# ---------------------------------------------------------------------------
# Art. 206/3 §1 bars the WHOLE art. 199-206 perimeter, not only the losses
# .  The statute carves the sterilised portion out of the result
# before the art. 207 cascade, so the libéralités (art. 199-200) and the
# investment deduction (art. 201) cannot be operated on it either.
# ---------------------------------------------------------------------------


def _asset_account(conn):
    add_account(conn, "240", "Mobilier", "asset")
    add_account(conn, "630", "Amortissements", "expense")
    add_account(conn, "2409", "Amort. actés mobilier", "asset")


def test_blocked_year_bars_the_current_year_investment_deduction(db_conn):
    """art. 201 is inside 199-206: the current-year grant is barred too."""
    from komptine.fixed_assets import add_asset

    _base_accounts(db_conn)
    _asset_account(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    add_asset(
        db_conn,
        "Mobilier",
        "240",
        "630",
        "2409",
        "2024-03-01",
        Decimal("10000"),
        5,
        deduction_category="standard",
    )
    db_conn.commit()

    # Unblocked: the deduction is taken, and it is non-zero (guards the test).
    open_vi = compute_cadre_vi(db_conn, 2024, Decimal("40000"))
    assert open_vi.current_year_deduction > ZERO
    assert open_vi.deduction_used == open_vi.total_available
    assert open_vi.carryforward_out == ZERO
    open_fiscal = compute_fiscal_tax(db_conn, 2024)
    assert open_fiscal.investment_deduction == open_vi.total_available

    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_20pct")
    db_conn.commit()

    vi = compute_cadre_vi(db_conn, 2024, Decimal("40000"))
    assert vi.total_available == open_vi.total_available
    assert vi.deduction_used == ZERO
    # Barred, never destroyed — the whole pool rolls forward.
    assert vi.carryforward_out == vi.total_available

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.investment_deduction == ZERO
    # The whole result is taxed — the asset's own depreciation still reduces
    # the pre-tax result, it is the *deduction* that is barred.
    assert fiscal.taxable_base == (fiscal.pretax_result + fiscal.non_tax_dna).quantize(
        Decimal("0.01")
    )
    assert fiscal.taxable_base > open_fiscal.taxable_base

    # The Cadre VI display and XBRL 1604/1605 follow the engine, so the
    # cross-check in compute_tax_return stays silent.
    tr = compute_tax_return(db_conn, 2024)
    assert tr.cadre_vi.deduction_used == ZERO
    assert tr.cadre_vi.carryforward_out == vi.total_available
    assert tr.cadre_viii.investment_deduction == ZERO
    assert not [w for w in tr.warnings if "Cadre VI deduction" in w]


def test_blocked_year_bars_the_investment_deduction_carryforward(db_conn):
    """The range draws no current-year / carried-forward distinction."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    save_biztax_filing_data(db_conn, 2024, "VI_carryforward", {"carryforward_amount": "12000"})
    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_10pct")
    db_conn.commit()

    vi = compute_cadre_vi(db_conn, 2024, Decimal("40000"))
    assert vi.carryforward_in == Decimal("12000")
    assert vi.deduction_used == ZERO
    assert vi.carryforward_out == Decimal("12000")
    assert compute_fiscal_tax(db_conn, 2024).taxable_base == Decimal("40000")


def test_blocked_year_bars_the_liberalites_deduction(db_conn):
    """art. 199-200 opens the range; a barred libéralité is simply lost."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    save_liberalites(db_conn, 2024, amount="5000", basis="attest 281.71 n°1/2024")
    db_conn.commit()

    open_fiscal = compute_fiscal_tax(db_conn, 2024)
    assert open_fiscal.liberalites_deduction == Decimal("2000")  # 5 % of 40 000
    assert open_fiscal.taxable_base == Decimal("38000")

    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_30pct")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    # The record is preserved — only the deduction is barred.
    assert fiscal.liberalites_amount == Decimal("5000")
    assert fiscal.liberalites_deduction == ZERO
    assert fiscal.taxable_base == Decimal("40000")
    assert compute_tax_return(db_conn, 2024).cadre_viii.liberalites_deduction == ZERO


def test_blocked_year_taxes_the_whole_result_with_every_deduction_present(db_conn):
    """All three together: taxable_base == pre-tax result + non-tax DNA."""
    from komptine.fixed_assets import add_asset

    _base_accounts(db_conn)
    _asset_account(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    add_asset(
        db_conn,
        "Mobilier",
        "240",
        "630",
        "2409",
        "2024-03-01",
        Decimal("10000"),
        5,
        deduction_category="standard",
    )
    save_biztax_filing_data(db_conn, 2024, "VI_carryforward", {"carryforward_amount": "12000"})
    save_liberalites(db_conn, 2024, amount="5000", basis="attest 281.71 n°1/2024")
    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_20pct")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    gross = (fiscal.pretax_result + fiscal.non_tax_dna).quantize(Decimal("0.01"))
    assert fiscal.liberalites_deduction == ZERO
    assert fiscal.investment_deduction == ZERO
    assert fiscal.losses_consumed == ZERO
    assert fiscal.taxable_base == gross
    # Every pool with a carryforward survives intact.
    assert fiscal.remaining_fiscal_losses == Decimal("30000")
    vi = compute_cadre_vi(db_conn, 2024, gross)
    assert vi.carryforward_out == vi.total_available


def test_block_requires_a_basis_on_write_and_on_read(db_conn):
    with pytest.raises(ValueError):
        save_loss_deduction_block(db_conn, 2024, blocked=True, basis="   ")

    # A hand-edited row blocking without a ground must surface, not compute.
    save_biztax_filing_data(
        db_conn,
        2024,
        LOSS_DEDUCTION_SECTION,
        {"blocked": True, "basis": ""},
        _allow_dedicated_section=True,
    )
    db_conn.commit()
    with pytest.raises(ValueError):
        load_loss_deduction_block(db_conn, 2024)


def test_generic_writer_refuses_the_section(db_conn):
    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2024, LOSS_DEDUCTION_SECTION, {"blocked": True})


def test_block_honours_the_biztax_filed_lock(db_conn):
    from komptine.year_close import close_year, mark_biztax_filed, mark_bnb_filed

    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "1000")
    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_10pct")
    db_conn.commit()

    close_year(db_conn, 2024)
    mark_bnb_filed(db_conn, 2024, filed_by="tester", reference="BNB")
    mark_biztax_filed(db_conn, 2024, filed_by="tester", reference="BIZTAX")
    db_conn.commit()

    with pytest.raises(KomptineError):
        save_loss_deduction_block(db_conn, 2024, blocked=False, basis="")
    with pytest.raises(KomptineError):
        clear_loss_deduction_block(db_conn, 2024, username="tester", reason="test correction")
    # The filed year keeps computing with the flag it was filed with.
    assert compute_fiscal_tax(db_conn, 2024).loss_deduction_blocked is True


def test_checkbox_form_shapes_read_as_booleans(db_conn):
    """An HTML checkbox posts "on"; a JSON client posts a real bool."""
    for raw, expected in (("on", True), ("true", True), ("", False), ("false", False)):
        save_biztax_filing_data(
            db_conn,
            2024,
            LOSS_DEDUCTION_SECTION,
            {"blocked": raw, "basis": "accroissement_10pct"},
            _allow_dedicated_section=True,
        )
        db_conn.commit()
        assert load_loss_deduction_block(db_conn, 2024).blocked is expected


def test_fill_sheet_unchanged_without_a_block_and_deducts_no_loss_with_one(db_conn):
    """No row (or a not-blocked row) ⇒ identical sheet; a block zeroes 1436/1723."""
    from komptine.biztax_fillsheet import compute_fill_sheet

    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01", loss_141="30000")
    _sale(db_conn, "2024-06-01", "40000")
    db_conn.commit()

    baseline = compute_fill_sheet(db_conn, 2024)
    save_loss_deduction_block(db_conn, 2024, blocked=False, basis="", note="checked")
    db_conn.commit()
    assert compute_fill_sheet(db_conn, 2024) == baseline

    save_loss_deduction_block(db_conn, 2024, blocked=True, basis="accroissement_20pct")
    db_conn.commit()
    blocked = compute_fill_sheet(db_conn, 2024)
    assert baseline.line("1436").amount == Decimal("30000.00")
    # Prior losses deducted (1436) and recovered (1723) both read
    # ``losses_consumed``, and fall to zero together.
    assert blocked.line("1436").amount == ZERO
    assert blocked.line("1723").amount == ZERO
    # The stock stays declared: opening (1721) and remaining (1730) unchanged.
    assert blocked.line("1721").amount == Decimal("-30000.00")
    assert blocked.line("1730").amount == Decimal("-30000.00")
    # Which elements the block sterilises is not something the sheet can say.
    assert any("206/3" in b for b in blocked.blockers)


# Per-year SME reduced-rate decision (art. 215 CIR92).
# ---------------------------------------------------------------------------


def test_sme_rate_is_decided_per_year(db_conn):
    """The rate follows the year's own decision, not one company-wide flag."""
    from komptine.biztax import clear_sme_rate, load_sme_rate, save_sme_rate

    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "150000")
    db_conn.commit()

    # No row and no company_info flag → standard 25% (unchanged behaviour).
    assert load_sme_rate(db_conn, 2025) is None
    assert compute_fiscal_tax(db_conn, 2025).is_sme is False
    assert compute_fiscal_tax(db_conn, 2025).computed_total == Decimal("37500.00")

    # Grant the reduced rate for 2025 only: 20% on the first 100k, 25% above.
    save_sme_rate(db_conn, 2025, applies=True, basis="art. 215: 6185 = 50,000.00 >= 45,000")
    db_conn.commit()
    ft = compute_fiscal_tax(db_conn, 2025, _cache={})
    assert ft.is_sme is True
    assert ft.computed_total == Decimal("32500.00")  # 20,000 + 12,500

    # Clearing falls back to the company-wide flag.
    clear_sme_rate(db_conn, 2025, username="tester", reason="test correction")
    db_conn.commit()
    assert compute_fiscal_tax(db_conn, 2025, _cache={}).is_sme is False


def test_sme_rate_falls_back_to_company_info(db_conn):
    from komptine.biztax import save_sme_rate

    _base_accounts(db_conn)
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "150000")
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('is_sme', 'true')")
    db_conn.commit()

    # Company-wide flag applies where no year decision exists...
    assert compute_fiscal_tax(db_conn, 2025).is_sme is True
    # ...and an explicit per-year refusal overrides it.
    save_sme_rate(db_conn, 2025, applies=False, basis="no director remuneration this year")
    db_conn.commit()
    assert compute_fiscal_tax(db_conn, 2025, _cache={}).is_sme is False


def test_sme_rate_requires_a_basis_and_respects_the_filed_lock(db_conn):
    from komptine.biztax import save_sme_rate

    with pytest.raises(ValueError):
        save_sme_rate(db_conn, 2025, applies=True, basis="   ")

    db_conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by, "
        "biztax_filed_at, biztax_filed_by) "
        "VALUES (2025, datetime('now'), 't', datetime('now'), 't')"
    )
    db_conn.commit()
    with pytest.raises(KomptineError):
        save_sme_rate(db_conn, 2025, applies=True, basis="art. 215")


def test_tax_return_shows_the_rate_the_tax_was_computed_at(db_conn):
    """Cadre VIII must not contradict the engine's resolved rate."""
    from komptine.biztax import save_sme_rate

    _base_accounts(db_conn)
    add_account(db_conn, "6185", "Rémunérations des dirigeants", "expense")
    _opening(db_conn, "2025-01-01")
    _sale(db_conn, "2025-03-01", "150000")
    # Per-year decision granted while the company-wide flag stays absent/false.
    save_sme_rate(db_conn, 2025, applies=True, basis="art. 215 al. 3 conditions met")
    db_conn.commit()

    tr = compute_tax_return(db_conn, 2025)
    fiscal = tr.fiscal_tax
    assert fiscal.is_sme is True
    assert tr.cadre_viii.is_sme == fiscal.is_sme
    assert tr.cadre_viii.tax_amount == fiscal.computed_total
    # The remuneration check runs whenever the resolved rate is the SME one —
    # it must not be silently skipped, and its failure must warn.
    assert tr.sme_remuneration is not None
    assert tr.sme_remuneration.condition_met is False
    assert any("SME reduced rate condition not met" in w for w in tr.warnings)


def test_sme_rate_section_has_a_protected_writer(db_conn):
    """The generic section writer refuses sme_rate; junk cannot be stored."""
    from komptine.biztax import SME_RATE_SECTION, load_sme_rate

    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2025, SME_RATE_SECTION, {"note": "no applies key"})

    # A legacy/hand-written junk row reads loud, never as a silent "no".
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (2025, ?, '{\"applies\": \"maybe\"}', datetime('now'))",
        (SME_RATE_SECTION,),
    )
    db_conn.commit()
    with pytest.raises(ValueError, match="sme_rate"):
        load_sme_rate(db_conn, 2025)


# ---------------------------------------------------------------------------
# Art. 218 CIR92 — majoration for absent/insufficient advance payments.
# ---------------------------------------------------------------------------


def _taxable_year(conn, year=2024, sale="150000"):
    """Books producing a plain taxable profit in ``year`` (no losses, no DNA)."""
    _base_accounts(conn)
    _opening(conn, f"{year}-01-01")
    _sale(conn, f"{year}-06-01", sale)
    conn.commit()


def test_no_rate_on_file_computes_no_majoration_but_says_so(db_conn):
    """The rate is read, never inferred — and its absence is loud, not silent."""
    _taxable_year(db_conn)

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.computed_total == Decimal("37500.00")
    # Nothing computed, nothing guessed...
    assert fiscal.va_majoration.rate is None
    assert fiscal.va_majoration_amount == ZERO
    # ...and the untouched provision is the computed figure.
    assert fiscal.total_with_majoration == fiscal.computed_total
    assert any("no rate recorded" in w for w in fiscal.va_majoration.warnings)
    assert any("Majoration art. 218" in w for w in compute_tax_return(db_conn, 2024).warnings)


def test_majoration_is_the_rate_on_the_tax_when_nothing_was_prepaid(db_conn):
    from komptine.biztax import save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal année comptable 2024")
    db_conn.commit()

    va = compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration
    assert va.rate_pct == Decimal("9.00")
    assert va.gross == Decimal("3375.00")  # 37,500 x 9%
    assert va.va_credit == ZERO
    assert va.amount == Decimal("3375.00")
    # Quarterly credit rates: 4% base x 3 / 2.5 / 2 / 1.5.
    assert [pct for _, _, _, pct in va.quarter_breakdown] == [
        Decimal("12.00"),
        Decimal("10.00"),
        Decimal("8.00"),
        Decimal("6.00"),
    ]


def test_the_majoration_is_provisioned_into_the_670_charge_and_the_450(db_conn):
    """It is owed and it is enrolled, so the estimated tax debt carries it.

    ``computed_total`` stays the art. 215–217 tax Cadre VIII declares; the
    accounts add the majoration on top.
    """
    from komptine.biztax import save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024, _cache={})
    assert fiscal.computed_total == Decimal("37500.00")  # the declared tax
    assert fiscal.total_with_majoration == Decimal("40875.00")  # the debt

    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    assert pnl.tax_provision == Decimal("40875.00")
    assert pnl.tax_majoration == Decimal("3375.00")
    # One merged 670 charge, as the PCMN wants — the split lives on the 450.
    row_670 = next(r for r in pnl.rows if r.account_code == "670")
    assert row_670.amount == Decimal("40875.00")

    bs = balance_sheet(db_conn, "2024-12-31")
    row_450 = next(r for r in bs.liabilities_equity if r.account_code == "450")
    assert row_450.balance == Decimal("40875.00")
    assert [(s.account_label, s.balance) for s in row_450.subrows] == [
        ("Impôt estimé 2024", Decimal("37500.00")),
        ("Majoration VA 2024", Decimal("3375.00")),
    ]
    # The bigger charge lands in equity too, and the B/S still balances.
    assert bs.total_assets == bs.total_liabilities_equity


def test_provisioning_the_majoration_does_not_move_the_taxable_base(db_conn):
    """The engine reads the pre-tax path, so the provision cannot feed itself."""
    from komptine.biztax import save_va_majoration

    _taxable_year(db_conn)
    before = compute_fiscal_tax(db_conn, 2024, _cache={})
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    db_conn.commit()
    after = compute_fiscal_tax(db_conn, 2024, _cache={})

    assert after.taxable_base == before.taxable_base
    assert after.computed_total == before.computed_total
    assert after.non_tax_dna == before.non_tax_dna
    assert after.remaining_fiscal_losses == before.remaining_fiscal_losses

    # Cadre I falls by the majoration and Cadre III adds exactly it back, so
    # the base the cadres imply is unchanged and the return raises no drift
    # warning about it.
    tr = compute_tax_return(db_conn, 2024)
    assert tr.cadre_viii.taxable_base == before.taxable_base
    assert tr.cadre_viii.tax_amount == before.computed_total
    assert not [w for w in tr.warnings if "differs from the fiscal engine" in w]

    # The 670 add-back covers the WHOLE charge, majoration included. Adding
    # back only the ISoc would leave the majoration deducted from the base —
    # i.e. not prepaying tax would reduce the income it is charged on.
    majoration = after.va_majoration_amount
    assert majoration == Decimal("3375.00")
    assert tr.cadre_iii.tax_provision_dna == after.computed_total + majoration
    assert (
        tr.cadre_i.result_of_period + tr.cadre_iii.total_dna - majoration
        == before.taxable_base - majoration
    )


def test_four_equal_timely_payments_neutralise_the_majoration_exactly(db_conn):
    """2.25 is the average of 3 / 2.5 / 2 / 1.5 — that is the whole design."""
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    quarter = Decimal("37500.00") / 4
    save_biztax_filing_data(
        db_conn,
        2024,
        "X",
        {"va1": str(quarter), "va2": str(quarter), "va3": str(quarter), "va4": str(quarter)},
    )
    db_conn.commit()

    va = compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration
    assert va.gross == Decimal("3375.00")
    assert va.va_credit == Decimal("3375.00")
    assert va.amount == ZERO
    assert va.payment_to_neutralise(3) is None


def test_a_partial_payment_reduces_the_majoration_at_its_own_quarter_rate(db_conn):
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="6.75", basis="taux légal 2023")
    # Only VA4, credited at 4.5% (3% base x 1.5).
    save_biztax_filing_data(db_conn, 2024, "X", {"va4": "10000"})
    db_conn.commit()

    va = compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration
    assert va.gross == Decimal("2531.25")  # 37,500 x 6.75%
    assert va.va_credit == Decimal("450.00")  # 10,000 x 4.5%
    assert va.amount == Decimal("2081.25")
    # What it would still take to cancel it, per quarter (rounded UP to the cent).
    assert va.payment_to_neutralise(1) == Decimal("23125.00")  # / 9%
    assert va.payment_to_neutralise(4) == Decimal("46250.00")  # / 4.5%
    with pytest.raises(ValueError):
        va.payment_to_neutralise(5)


def test_credit_never_turns_the_majoration_negative(db_conn):
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    save_biztax_filing_data(db_conn, 2024, "X", {"va1": "500000"})
    db_conn.commit()

    assert compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration.amount == ZERO


def test_both_cadre_x_key_spellings_are_read(db_conn):
    """The dashboard posts va1..va4; the XBRL map names them advance_payments_qN."""
    from komptine.biztax import load_advance_payments, save_biztax_filing_data

    save_biztax_filing_data(db_conn, 2024, "X", {"advance_payments_q2": "1234.56"})
    db_conn.commit()
    assert load_advance_payments(db_conn, 2024).quarters[1] == Decimal("1234.56")

    save_biztax_filing_data(db_conn, 2024, "X", {"va2": "1234.56"})
    db_conn.commit()
    assert load_advance_payments(db_conn, 2024).quarters[1] == Decimal("1234.56")


def test_an_undated_total_is_reported_not_credited(db_conn):
    """art. 159 rates each quarter differently — an undated payment cannot be credited."""
    from komptine.biztax import load_advance_payments, save_biztax_filing_data, save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    save_biztax_filing_data(db_conn, 2024, "X", {"advance_payments_total": "20000"})
    db_conn.commit()

    payments = load_advance_payments(db_conn, 2024)
    assert payments.unallocated == Decimal("20000.00")
    assert payments.allocated_total == ZERO

    va = compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration
    assert va.va_credit == ZERO
    assert va.amount == Decimal("3375.00")
    assert any("without a quarterly split" in w for w in va.warnings)


def test_a_zero_total_with_no_split_is_not_a_warning(db_conn):
    """Cadre X recorded as a bare "0" is unambiguous."""
    from komptine.biztax import save_biztax_filing_data, save_va_majoration

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    save_biztax_filing_data(db_conn, 2024, "X", {"advance_payments_total": "0", "note": "none"})
    db_conn.commit()

    va = compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration
    assert va.warnings == ()
    assert va.amount == Decimal("3375.00")


def test_junk_cadre_x_is_refused_at_the_write_choke_point(db_conn):
    """Non-numeric or negative amounts never enter.

    compute_fiscal_tax parses Cadre X on every render, so a junk row here
    would take down every P&L/B/S/biztax surface for the exercise.
    """
    from komptine.biztax import load_biztax_filing_data, save_biztax_filing_data

    with pytest.raises(ValueError, match="VA1 is not a number"):
        save_biztax_filing_data(db_conn, 2024, "X", {"va1": "n/a"})
    with pytest.raises(ValueError, match="VA3 is negative"):
        save_biztax_filing_data(db_conn, 2024, "X", {"advance_payments_q3": "-5"})
    with pytest.raises(ValueError, match="total is not a number"):
        save_biztax_filing_data(db_conn, 2024, "X", {"advance_payments_total": "beaucoup"})
    assert load_biztax_filing_data(db_conn, 2024, "X") is None

    # The dashboard form posts every field; blanks are absent, not junk.
    save_biztax_filing_data(db_conn, 2024, "X", {"va1": "1000", "va2": "", "note": "Q1 only"})
    db_conn.commit()
    assert load_biztax_filing_data(db_conn, 2024, "X")["va1"] == "1000"


def test_a_legacy_junk_cadre_x_row_fails_loud_and_names_the_year(db_conn):
    """A row predating the write guard must be findable, not a bare crash."""
    from komptine.biztax import load_advance_payments

    _taxable_year(db_conn)
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (2024, 'X', ?, datetime('now'))",
        ('{"va1": "n/a"}',),
    )
    db_conn.commit()

    with pytest.raises(ValueError, match="stored Cadre X for 2024"):
        compute_fiscal_tax(db_conn, 2024)
    with pytest.raises(ValueError, match="stored Cadre X for 2024"):
        load_advance_payments(db_conn, 2024)


def test_no_tax_no_majoration_and_no_noise(db_conn):
    from komptine.biztax import save_va_majoration

    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _expense(db_conn, "2024-06-01", "5000")
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    db_conn.commit()

    va = compute_fiscal_tax(db_conn, 2024).va_majoration
    assert va.base == ZERO
    assert va.amount == ZERO
    assert va.warnings == ()


# --- Art. 218 §2: the three first accounting periods ------------------------


def _long_first_exercise_books(conn):
    """A ledger with a long first exercise 2021-2022, then 2023, 2024, 2025."""
    _base_accounts(conn)
    conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2021, 2022]]')"
    )
    _opening(conn, "2021-01-01")
    for year in (2021, 2022, 2023, 2024, 2025):
        _sale(conn, f"{year}-06-01", "40000")
    conn.commit()


def test_the_window_counts_exercises_not_calendar_years(db_conn):
    """A merged long first exercise is ONE accounting period, as art. 218 §2 counts."""
    from komptine.biztax import art218_exemption_window

    _long_first_exercise_books(db_conn)
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2021-03-15')"
    )
    db_conn.commit()

    assert art218_exemption_window(db_conn, 2022).period_index == 1
    assert art218_exemption_window(db_conn, 2023).period_index == 2
    assert art218_exemption_window(db_conn, 2024).within is True
    assert art218_exemption_window(db_conn, 2024).period_index == 3
    # The fourth period is where the exemption lapses — the year that matters.
    assert art218_exemption_window(db_conn, 2025).within is False
    assert art218_exemption_window(db_conn, 2025).period_index == 4


def test_an_exemption_outside_the_window_is_refused(db_conn):
    """The guard is what stops the flag being copied into the fourth period."""
    from komptine.biztax import save_va_majoration

    _long_first_exercise_books(db_conn)
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2021-03-15')"
    )
    db_conn.commit()

    save_va_majoration(
        db_conn,
        2024,
        rate_pct="6.75",
        basis="taux légal 2024",
        exempt=True,
        exempt_basis="petite société art. 1:24 CSA, 3e période depuis le 15.03.2021",
    )
    db_conn.commit()
    assert compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration.exempt is True

    with pytest.raises(ValueError, match="outside the art. 218 §2"):
        save_va_majoration(
            db_conn,
            2025,
            rate_pct="9",
            basis="taux légal 2025",
            exempt=True,
            exempt_basis="petite société art. 1:24 CSA",
        )


def test_an_exemption_needs_a_constitution_date_and_a_size_basis(db_conn):
    """Neither half of art. 218 §2 may be assumed."""
    from komptine.biztax import save_va_majoration

    _long_first_exercise_books(db_conn)

    # No constitution date at all: the window cannot be assessed, so no exemption.
    with pytest.raises(ValueError, match="constitution_date"):
        save_va_majoration(
            db_conn, 2023, rate_pct="6.75", basis="taux 2023", exempt=True, exempt_basis="petite"
        )

    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2021-03-15')"
    )
    db_conn.commit()
    # The art. 1:24 CSA size condition is not in the books — it must be stated.
    with pytest.raises(ValueError, match="requires a basis"):
        save_va_majoration(
            db_conn, 2023, rate_pct="6.75", basis="taux 2023", exempt=True, exempt_basis="  "
        )


def test_the_exemption_is_not_the_art_215_sme_flag(db_conn):
    """A company that flunks art. 215 is still exempt in its first three periods."""
    from komptine.biztax import save_sme_rate, save_va_majoration

    _long_first_exercise_books(db_conn)
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2021-03-15')"
    )
    save_sme_rate(db_conn, 2023, applies=False, basis="no director remuneration")
    save_va_majoration(
        db_conn,
        2023,
        rate_pct="6.75",
        basis="taux légal 2023",
        exempt=True,
        exempt_basis="petite société art. 1:24 CSA — 2e période depuis le 15.03.2021",
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2023, _cache={})
    assert fiscal.is_sme is False  # art. 215 refused...
    assert fiscal.va_majoration.exempt is True  # ...art. 218 §2 granted anyway
    assert fiscal.va_majoration.amount == ZERO


def test_a_constitution_predating_the_books_never_exempts(db_conn):
    """A company constituted years before its first booked exercise."""
    from komptine.biztax import art218_exemption_window

    _taxable_year(db_conn, 2024)
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2009-06-01')"
    )
    db_conn.commit()

    window = art218_exemption_window(db_conn, 2024)
    assert window.within is False
    assert window.period_index is None
    assert "before the first booked exercise" in window.detail


def test_majoration_writer_validation_and_filed_lock(db_conn):
    from komptine.biztax import (
        VA_MAJORATION_SECTION,
        clear_va_majoration,
        load_va_majoration_setting,
        save_va_majoration,
    )
    from komptine.year_close import close_year, mark_biztax_filed, mark_bnb_filed

    with pytest.raises(ValueError, match="requires a basis"):
        save_va_majoration(db_conn, 2024, rate_pct="9", basis="  ")
    with pytest.raises(ValueError, match="out of range"):
        save_va_majoration(db_conn, 2024, rate_pct="900", basis="typo: fraction, not percent")
    with pytest.raises(ValueError, match="Invalid"):
        save_va_majoration(db_conn, 2024, rate_pct="six", basis="nonsense")
    # A raw form post cannot bypass the validating writer.
    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2024, VA_MAJORATION_SECTION, {"rate_pct": "9"})
    # Nor can a hand-edited row compute without a basis.
    db_conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (2024, ?, '{\"rate_pct\": \"9\"}', datetime('now'))",
        (VA_MAJORATION_SECTION,),
    )
    db_conn.commit()
    with pytest.raises(ValueError, match="no basis"):
        load_va_majoration_setting(db_conn, 2024)

    _taxable_year(db_conn)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    db_conn.commit()
    close_year(db_conn, 2024)
    mark_bnb_filed(db_conn, 2024, filed_by="tester", reference="BNB")
    mark_biztax_filed(db_conn, 2024, filed_by="tester", reference="BIZTAX")
    db_conn.commit()
    with pytest.raises(KomptineError):
        save_va_majoration(db_conn, 2024, rate_pct="6.75", basis="correction")
    with pytest.raises(KomptineError):
        clear_va_majoration(db_conn, 2024, username="tester", reason="test correction")
    # The filed year keeps computing with the rate it was filed with.
    assert compute_fiscal_tax(db_conn, 2024, _cache={}).va_majoration.rate_pct == Decimal("9.00")


def test_the_majoration_has_no_code_and_leaves_the_base_alone(db_conn):
    """It is a supplement to the tax, not a declared code — no line of its own.

    It does reach the declaration indirectly, and must: the accounts carry
    a bigger tax charge, so the reserved profit (1080) falls by it and the DNA
    (1201, hence 1240) adds exactly it back. The result (1410) and the base
    (1460) are therefore untouched — which is the invariant that matters.
    """
    from komptine.biztax import save_va_majoration
    from komptine.biztax_fillsheet import compute_fill_sheet

    _taxable_year(db_conn)
    baseline = compute_fill_sheet(db_conn, 2024)
    save_va_majoration(db_conn, 2024, rate_pct="9", basis="taux légal 2024")
    db_conn.commit()
    after = compute_fill_sheet(db_conn, 2024)

    # No line carries the majoration itself.
    assert not [
        line for s in after.sections for line in s.lines if line.amount == Decimal("3375.00")
    ]
    # Result and base are identical...
    assert after.line("1410").amount == baseline.line("1410").amount
    assert after.line("1460").amount == baseline.line("1460").amount
    # ...while the reserved profit drops by exactly the majoration and the
    # tax add-back rises by exactly the same amount.
    assert baseline.line("1080").amount - after.line("1080").amount == Decimal("3375.00")
    assert after.line("1201").amount - baseline.line("1201").amount == Decimal("3375.00")


def _file_bnb(conn, year):
    """Close ``year`` and mark its BNB annual accounts filed."""
    close_year(conn, year, closed_by="tester", force_warnings=True)
    mark_bnb_filed(conn, year, "tester", reference=f"dep-{year}")


# ---------------------------------------------------------------------------
# Deposited exercises are pinned to the provision they were FILED with, and the
# cumulative correction lands in the first non-filed exercise.
# ---------------------------------------------------------------------------


def test_no_anchor_means_the_computed_provision(db_conn):
    """Zero rows ⇒ the pre-anchor behaviour, field for field."""
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    db_conn.commit()

    assert load_filed_provision(db_conn, 2024) is None
    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    assert pnl.tax_provision == compute_tax_provision(Decimal("40000"))
    assert pnl.tax_catchup == ZERO


def test_anchor_pins_a_filed_year_without_touching_the_declaration(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    computed = compute_tax_provision(Decimal("40000"))
    _file_bnb(db_conn, 2024)
    save_filed_provision(
        db_conn, 2024, amount="1000.00", basis="deposit BNB ref dep-2024, exercice 2024"
    )
    db_conn.commit()

    pnl = profit_and_loss(db_conn, "2024-01-01", "2024-12-31")
    # The ACCOUNTS report the deposited figure...
    assert pnl.tax_provision == Decimal("1000.00")
    assert pnl.tax_catchup == ZERO
    # ...while the DECLARATION keeps komptine's own computation.
    assert compute_fiscal_tax(db_conn, 2024).computed_total == computed
    assert compute_tax_return(db_conn, 2024).cadre_viii.tax_amount == computed


def test_catchup_lands_in_the_first_non_filed_exercise(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    _sale(db_conn, "2025-06-01", "10000")
    computed_2024 = compute_tax_provision(Decimal("40000"))
    _file_bnb(db_conn, 2024)
    save_filed_provision(
        db_conn, 2024, amount="1000.00", basis="deposit BNB ref dep-2024, exercice 2024"
    )
    db_conn.commit()

    # 2024 is pinned and carries no catch-up.
    assert profit_and_loss(db_conn, "2024-01-01", "2024-12-31").tax_catchup == ZERO

    # 2025 is the first non-filed exercise: it absorbs the whole difference.
    pnl25 = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    expected = computed_2024 - Decimal("1000.00")
    assert pnl25.tax_catchup == expected
    # ...as part of the 670 charge, so the 450 reaches the corrected total.
    own = compute_fiscal_tax(db_conn, 2025).total_with_majoration
    assert pnl25.tax_provision == (own + expected).quantize(Decimal("0.01"))
    # One row per account code survives the collapse — the BNB aggregation and
    # the by-year matrix both pivot on it.
    assert len([r for r in pnl25.rows if r.account_code == "670"]) == 1


def test_anchor_keeps_the_balance_sheet_balanced(db_conn):
    _base_accounts(db_conn)
    _opening(db_conn, "2024-01-01")
    _sale(db_conn, "2024-06-01", "40000")
    _file_bnb(db_conn, 2024)
    save_filed_provision(
        db_conn, 2024, amount="1000.00", basis="deposit BNB ref dep-2024, exercice 2024"
    )
    db_conn.commit()

    bs = balance_sheet(db_conn, "2024-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    row450 = next((r for r in bs.liabilities_equity if r.account_code == "450"), None)
    assert row450 is not None and row450.balance == Decimal("1000.00")


def test_filed_provision_requires_a_basis_and_refuses_the_generic_writer(db_conn):
    with pytest.raises(ValueError):
        save_filed_provision(db_conn, 2024, amount="100", basis="   ")
    with pytest.raises(ValueError):
        save_filed_provision(db_conn, 2024, amount="-1", basis="deposit BNB")
    with pytest.raises(KomptineError):
        save_biztax_filing_data(db_conn, 2024, FILED_PROVISION_SECTION, {"amount": "1"})

    # A hand-edited row with no basis must surface, not compute.
    save_biztax_filing_data(
        db_conn,
        2024,
        FILED_PROVISION_SECTION,
        {"amount": "1", "basis": ""},
        _allow_dedicated_section=True,
    )
    db_conn.commit()
    with pytest.raises(ValueError):
        load_filed_provision(db_conn, 2024)


# ---------------------------------------------------------------------------
# The carryforward chain is DERIVED, lot by lot, with expiry.
# ---------------------------------------------------------------------------


def test_lot_expiry_follows_the_regime_not_the_column():
    """Art. 201 §1 al. 5 rides on the elevated rates, never on the column."""
    # Corona: one following period, TWO for 2019-2021 acquisitions.
    assert lot_expiry("corona", 2021, "2021-06-01") == 2023
    assert lot_expiry("corona", 2022, "2022-06-01") == 2023
    # The small company's ordinary column before 01.01.2025: former art. 201
    # §1 al. 3, the following period only (EI 2026 explanations to the 275U).
    assert lot_expiry("ordinary", 2023, "2023-06-01") == 2024
    # Al. 3 abrogated for acquisitions from 01.01.2025: the base deduction is
    # unlimited. The enhanced tracks: art. 72, no time limit.
    assert lot_expiry("ordinary", 2025, "2025-06-01") is None
    assert lot_expiry("enhanced", 2023, "2023-06-01") is None
    # The old 20 % numérique carried al. 5 — but it is ABROGATED for
    # acquisitions from 01.01.2025, where 20 % is the base + 10 points.
    assert lot_expiry("digital20", 2019, "2019-06-01") == 2020
    assert lot_expiry("digital20", 2025, "2025-06-01") is None


def test_lot_regime_reads_the_corona_window_off_the_acquisition_date():
    assert lot_regime(Decimal("25"), "ordinaire", "2021-06-01") == "corona"
    # Same rate, acquired outside the window — not a Corona lot.
    assert lot_regime(Decimal("25"), "ordinaire", "2019-06-01") == "ordinary"
    assert lot_regime(Decimal("8"), "ordinaire", "2023-06-01") == "ordinary"
    assert lot_regime(Decimal("20"), "digital", "2025-06-01") == "digital20"
    assert lot_regime(Decimal("13.5"), "energy", "2023-06-01") == "enhanced"


def test_consumption_takes_the_expiring_lot_first(db_conn):
    """Which lot an exercise ate decides next year's 275U bucket."""
    soon = StockLot(2022, "ordinaire", "corona", Decimal("100"), expires_after=2023)
    never = StockLot(2023, "ordinaire", "ordinary", Decimal("100"), expires_after=None)
    consumed, left = _consume_lots((never, soon), Decimal("100"))
    assert [lot.origin_year for lot in consumed] == [2022]
    assert [lot.origin_year for lot in left] == [2023]


def test_a_barred_exercise_carries_its_pool_and_the_lots_expire_later(db_conn):
    """Barring and the expiry clock compose without special-casing."""
    _base_accounts(db_conn)
    _asset_account(db_conn)
    _opening(db_conn, "2022-01-01")
    _sale(db_conn, "2022-06-01", "80000")
    from komptine.fixed_assets import add_asset

    add_asset(
        db_conn,
        "Mobilier",
        "240",
        "630",
        "2409",
        "2022-03-01",
        Decimal("10000"),
        5,
        deduction_category="standard",
    )
    save_loss_deduction_block(db_conn, 2022, blocked=True, basis="accroissement_20pct")
    db_conn.commit()

    vi = compute_cadre_vi(db_conn, 2022, Decimal("80000"))
    assert vi.deduction_used == ZERO
    assert vi.carryforward_out == vi.total_available
    # A 2022 acquisition at the Corona rate: usable in 2023 only.
    assert vi.stock is not None
    assert [lot.regime for lot in vi.stock.lots_out] == ["corona"]
    assert vi.stock.lots_out[0].expires_after == 2023


def test_expiry_is_reported_on_the_exercise_where_it_happens(db_conn):
    """An expiry is a fact, never a stock that quietly got smaller."""
    lot = StockLot(2022, "ordinaire", "corona", Decimal("500"), expires_after=2023)
    stock = CarryforwardStock(year=2024, lots_in=(), expired=(lot,))
    assert stock.expired_total == Decimal("500.00")
    assert stock.opening_total == ZERO


def test_stock_conservation_is_asserted_not_assumed():
    """Nothing appears or vanishes between available and consumed+carried."""
    avail = (StockLot(2023, "ordinaire", "ordinary", Decimal("100"), None),)
    # A carried tranche that does not reconcile must raise, not drift.
    with pytest.raises(AssertionError):
        _assert_stock_conserved(
            2024,
            avail,
            (StockLot(2023, "ordinaire", "ordinary", Decimal("40"), None),),
            consumed_total=Decimal("30"),
        )
    _assert_stock_conserved(
        2024,
        avail,
        (StockLot(2023, "ordinaire", "ordinary", Decimal("40"), None),),
        consumed_total=Decimal("60"),
    )
