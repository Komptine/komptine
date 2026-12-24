"""Tests for biztax (ISoc/VenB) corporate tax return computation."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import (
    check_sme_remuneration,
    compute_cadre_i,
    compute_cadre_iii,
    compute_fiscal_tax,
    compute_tax_return,
    exercise_for_year,
    load_all_biztax_filing_data,
    load_biztax_filing_data,
    save_biztax_filing_data,
)
from komptine.journal import JournalEntryLine, create_journal_entry

ZERO = Decimal("0")


@pytest.fixture
def biztax_db(db_conn):
    """DB with accounts, periods, and sample entries for biztax tests."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "130", "Réserve légale", "equity")
    add_account(db_conn, "131", "Réserve disponible", "equity")
    add_account(db_conn, "140", "Bénéfice reporté", "equity")
    add_account(db_conn, "141", "Perte reportée", "equity")
    add_account(db_conn, "400", "Clients", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "6130", "Frais de restaurant", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Opening balances
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("130", Decimal("0"), Decimal("5000")),
            JournalEntryLine("140", Decimal("0"), Decimal("35000")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )

    # Revenue
    create_journal_entry(
        db_conn,
        "2025-03-15",
        "VEN",
        "Consulting revenue",
        [
            JournalEntryLine("400", Decimal("20000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("20000")),
        ],
    )

    # Expenses
    create_journal_entry(
        db_conn,
        "2025-04-01",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("5000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("5000")),
        ],
    )

    # Restaurant expense (DNA: 31% non-deductible)
    create_journal_entry(
        db_conn,
        "2025-06-15",
        "ACH",
        "Business dinner",
        [
            JournalEntryLine("6130", Decimal("1000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("1000")),
        ],
    )

    # Reserve transfer: move 2000 to legal reserve
    create_journal_entry(
        db_conn,
        "2025-12-31",
        "OD",
        "Reserve transfer",
        [
            JournalEntryLine("140", Decimal("2000"), Decimal("0")),
            JournalEntryLine("130", Decimal("0"), Decimal("2000")),
        ],
    )

    db_conn.commit()
    return db_conn


# ---------------------------------------------------------------------------
# Cadre I tests
# ---------------------------------------------------------------------------


def test_cadre_i_reserves(biztax_db):
    """Reserves opening and closing reflect OUV + period movements."""
    cadre_i = compute_cadre_i(biztax_db, 2025)

    # 130 opening = 5000, period movement = +2000 (reserve transfer)
    assert cadre_i.reserves_start == Decimal("5000")
    assert cadre_i.reserves_end == Decimal("7000")
    assert cadre_i.reserves_movement == Decimal("2000")


def test_cadre_i_carried_forward(biztax_db):
    """Carried forward = OUV opening + accumulated result − booked reserves.

    The year's result flows into carried-forward at read time with no posted
    appropriation; the 2000 reserve transfer moves out of it.
    """
    from komptine.reports import profit_and_loss

    cadre_i = compute_cadre_i(biztax_db, 2025)
    result = profit_and_loss(biztax_db, "2025-01-01", "2025-12-31").net_result

    # 140 opening = 35000; absorbs the year's result, loses 2000 to reserves.
    assert cadre_i.carried_forward_start == Decimal("35000")
    assert cadre_i.carried_forward_end == Decimal("35000") + result - Decimal("2000")
    assert cadre_i.carried_forward_movement == result - Decimal("2000")


def test_cadre_i_result_of_period(biztax_db):
    """Result of the period is derived from the P&L, not posted appropriation."""
    from komptine.reports import profit_and_loss

    cadre_i = compute_cadre_i(biztax_db, 2025)

    assert (
        cadre_i.result_of_period
        == profit_and_loss(biztax_db, "2025-01-01", "2025-12-31").net_result
    )


def test_cadre_i_result_ties_to_pnl(biztax_db):
    """Cross-check passes: Cadre I result == P&L net result even though komptine
    never posts an 'affectation du résultat' entry into accounts 13/14."""
    tax_return = compute_tax_return(biztax_db, 2025)

    assert tax_return.cadre_i.result_of_period == tax_return.pnl_net_result
    assert tax_return.cross_check_ok


def test_cadre_i_carried_forward_chains_across_years(biztax_db):
    """Carried-forward opening of year N+1 equals the closing of year N,
    accumulating the prior result without any posted appropriation."""
    # 2026: a 3000 loss.
    create_journal_entry(
        biztax_db,
        "2026-05-01",
        "ACH",
        "Office supplies",
        [
            JournalEntryLine("6110", Decimal("3000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("3000")),
        ],
    )
    biztax_db.commit()

    y2025 = compute_cadre_i(biztax_db, 2025)
    y2026 = compute_cadre_i(biztax_db, 2026)

    # Opening of 2026 == closing of 2025 (the prior result accumulated).
    assert y2026.carried_forward_start == y2025.carried_forward_end
    assert y2026.result_of_period == Decimal("-3000")
    # No reserve movement in 2026, so carried-forward moves by exactly the result.
    assert y2026.reserves_movement == ZERO
    assert y2026.carried_forward_movement == Decimal("-3000")
    assert y2026.carried_forward_end == y2025.carried_forward_end + Decimal("-3000")


def test_cadre_i_lines(biztax_db):
    """CadreI.lines returns the correct biztax codes."""
    cadre_i = compute_cadre_i(biztax_db, 2025)
    lines = cadre_i.lines
    codes = [line.code for line in lines]
    assert codes == [1001, 1011, 1021, 1030, 1040, 1050, 1060]


def test_cadre_i_no_reserve_accounts(db_conn):
    """Cadre I works when no reserve/carried-forward accounts exist."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "100", "Capital", "equity")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("10000")),
        ],
    )
    db_conn.commit()

    cadre_i = compute_cadre_i(db_conn, 2025)
    assert cadre_i.reserves_start == ZERO
    assert cadre_i.reserves_end == ZERO
    assert cadre_i.carried_forward_start == ZERO
    assert cadre_i.carried_forward_end == ZERO
    assert cadre_i.result_of_period == ZERO


# ---------------------------------------------------------------------------
# Cadre III tests
# ---------------------------------------------------------------------------


def test_cadre_iii_includes_restaurant_dna(biztax_db):
    """DNA includes restaurant costs (31% non-deductible)."""
    cadre_iii = compute_cadre_iii(biztax_db, 2025)

    # Restaurant: 1000 × (1 - 0.69) = 310 non-deductible
    # Plus tax provision (which is itself non-deductible)
    assert cadre_iii.total_dna >= Decimal("310")


def test_cadre_iii_tax_provision_dna(biztax_db):
    """Tax provision is added as non-deductible DNA."""
    cadre_iii = compute_cadre_iii(biztax_db, 2025)
    assert cadre_iii.tax_provision_dna > ZERO


# ---------------------------------------------------------------------------
# Fiscal engine tests (Cadres VII/VIII are views over compute_fiscal_tax)
# ---------------------------------------------------------------------------


def test_fiscal_no_prior_losses(biztax_db):
    """No losses consumed when there are no prior losses."""
    fiscal = compute_fiscal_tax(biztax_db, 2025)
    assert fiscal.opening_fiscal_losses == ZERO
    assert fiscal.losses_consumed == ZERO
    assert fiscal.remaining_fiscal_losses == ZERO


def test_fiscal_prior_losses_consumed(db_conn):
    """Prior losses (OUV 141 + replayed loss years) are consumed by profit."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141", "Perte reportée", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")

    # Opening balance with accumulated losses (debit on 141 = loss)
    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("1000"), Decimal("0")),
            JournalEntryLine("141", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("51000")),
        ],
    )

    # Loss year 2024
    create_journal_entry(
        db_conn,
        "2024-06-01",
        "ACH",
        "Expense",
        [
            JournalEntryLine("6110", Decimal("10000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("10000")),
        ],
    )
    # Profit year 2025 large enough to absorb the whole carryforward
    create_journal_entry(
        db_conn,
        "2025-06-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal("100000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("100000")),
        ],
    )
    db_conn.commit()

    # By 2025, losses = 50000 (opening) + 10000 (2024 loss) = 60000
    fiscal = compute_fiscal_tax(db_conn, 2025)
    assert fiscal.opening_fiscal_losses == Decimal("60000")
    assert fiscal.losses_consumed == Decimal("60000")
    assert fiscal.remaining_fiscal_losses == ZERO
    assert fiscal.taxable_base == Decimal("40000")
    assert fiscal.computed_total == Decimal("10000")  # 25% of 40k


def test_fiscal_prior_losses_on_141_sub_account(db_conn):
    """The 141 anchor matches a SUB-ACCOUNT, not just the bare rubric.

    A chart may post retained losses to ``141000`` rather than ``141``.  An
    equality test on the rubric finds nothing there, the loss-carryforward
    recursion anchors at zero, and every exercise silently declares a pool
    short by the whole opening balance.
    """
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141", "Perte reportée", "equity")
    add_account(db_conn, "141000", "Overgedragen verlies", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "700", "Ventes", "income")

    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("1000"), Decimal("0")),
            JournalEntryLine("141000", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("51000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2024-06-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal("20000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("20000")),
        ],
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.opening_fiscal_losses == Decimal("50000")
    assert fiscal.losses_consumed == Decimal("20000")
    assert fiscal.remaining_fiscal_losses == Decimal("30000")
    assert fiscal.taxable_base == ZERO
    assert fiscal.computed_total == ZERO


def test_fiscal_declared_opening_losses_win_over_141_anchor(db_conn):
    """A recorded opening_losses section replaces the OUV-141 accounting anchor.

    The accounting carryforward ignores the pre-komptine years' DNA; the record
    states the FISCAL figure (code 1730 of the last filed return) and the
    whole recursion chains from it.
    """
    from komptine.biztax import save_opening_fiscal_losses

    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141000", "Overgedragen verlies", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "700", "Ventes", "income")

    create_journal_entry(
        db_conn,
        "2024-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("1000"), Decimal("0")),
            JournalEntryLine("141000", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("51000")),
        ],
    )
    db_conn.commit()

    # No record → the accounting anchor
    assert compute_fiscal_tax(db_conn, 2024).opening_fiscal_losses == Decimal("50000")

    # The filed return carried DNA, so its 1730 is smaller than the books
    save_opening_fiscal_losses(
        db_conn, 2024, amount="47000.00", basis="code 1730 déclaration EI2024"
    )
    db_conn.commit()
    fiscal = compute_fiscal_tax(db_conn, 2024)
    assert fiscal.opening_fiscal_losses == Decimal("47000.00")
    # And the next exercise chains from the declared figure, not the books
    create_journal_entry(
        db_conn,
        "2025-06-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal("10"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("10")),
        ],
    )
    db_conn.commit()
    assert compute_fiscal_tax(db_conn, 2025).opening_fiscal_losses == Decimal("47000.00")


def test_opening_losses_writer_validation(db_conn):
    """The dedicated writer refuses a missing basis, a negative amount, a
    non-first year, and the generic save; the loader raises on a junk row."""
    import pytest

    from komptine.biztax import (
        OPENING_LOSSES_SECTION,
        load_opening_fiscal_losses,
        save_biztax_filing_data,
        save_opening_fiscal_losses,
    )
    from komptine.exceptions import KomptineError

    add_account(db_conn, "550", "Banque", "asset")
    create_journal_entry(
        db_conn,
        "2024-03-01",
        "FIN",
        "seed",
        [
            JournalEntryLine("550", Decimal("1"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1")),
        ],
    )
    db_conn.commit()

    with pytest.raises(ValueError, match="basis"):
        save_opening_fiscal_losses(db_conn, 2024, amount="100", basis="  ")
    with pytest.raises(ValueError, match=">= 0"):
        save_opening_fiscal_losses(db_conn, 2024, amount="-5", basis="x")
    with pytest.raises(ValueError, match="FIRST Komptine exercise"):
        save_opening_fiscal_losses(db_conn, 2025, amount="100", basis="x")
    with pytest.raises(KomptineError, match="dedicated writer"):
        save_biztax_filing_data(db_conn, 2024, OPENING_LOSSES_SECTION, {"amount": "1"})

    # A junk row stored before validation existed raises on read
    save_biztax_filing_data(
        db_conn,
        2024,
        OPENING_LOSSES_SECTION,
        {"amount": "100"},
        _allow_dedicated_section=True,
    )
    db_conn.commit()
    with pytest.raises(ValueError, match="no basis"):
        load_opening_fiscal_losses(db_conn, 2024)


def test_fiscal_loss_year_accumulates(db_conn):
    """A loss year consumes nothing and grows the carryforward."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141", "Perte reportée", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("141", Decimal("5000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("15000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2025-06-01",
        "ACH",
        "Expense",
        [
            JournalEntryLine("6110", Decimal("3000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("3000")),
        ],
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2025)
    assert fiscal.opening_fiscal_losses == Decimal("5000")
    assert fiscal.losses_consumed == ZERO
    assert fiscal.taxable_base == ZERO
    assert fiscal.remaining_fiscal_losses == Decimal("8000")
    assert fiscal.computed_total == ZERO


def test_fiscal_dna_flips_accounting_loss_to_taxable_profit(db_conn):
    """Non-deductible spending can turn an accounting loss into a fiscal profit."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6133", "Vêtements", "expense")  # 0% deductible
    add_account(db_conn, "700", "Ventes", "income")

    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("50000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2025-03-01",
        "VEN",
        "Sale",
        [
            JournalEntryLine("550", Decimal("10000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("10000")),
        ],
    )
    # 12k of fully non-deductible clothes: accounting result −2000,
    # fiscal base = −2000 + 12000 = 10000.
    create_journal_entry(
        db_conn,
        "2025-04-01",
        "ACH",
        "Clothes",
        [
            JournalEntryLine("6133", Decimal("12000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("12000")),
        ],
    )
    db_conn.commit()

    fiscal = compute_fiscal_tax(db_conn, 2025)
    assert fiscal.pretax_result == Decimal("-2000")
    assert fiscal.non_tax_dna == Decimal("12000")
    assert fiscal.taxable_base == Decimal("10000")
    assert fiscal.computed_total == Decimal("2500")
    # And the P&L injects exactly that provision despite the accounting loss.
    from komptine.reports import profit_and_loss

    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert pnl.tax_provision == Decimal("2500")
    assert pnl.result_before_tax == Decimal("-2000")
    assert pnl.net_result == Decimal("-4500")
    # The loss carryforward is FISCAL: nothing carries out of this year.
    assert fiscal.remaining_fiscal_losses == ZERO


def test_fiscal_not_an_exercise_end_raises(db_conn):
    """A stub year inside a merged exercise is not a valid fiscal end year."""
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    create_journal_entry(
        db_conn,
        "2020-11-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("1000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("1000")),
        ],
    )
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2020, 2021]]')"
    )
    db_conn.commit()

    with pytest.raises(ValueError):
        compute_fiscal_tax(db_conn, 2020)


# ---------------------------------------------------------------------------
# Full return integration test
# ---------------------------------------------------------------------------


def test_compute_tax_return(biztax_db):
    """Full tax return computation produces consistent results."""
    tax_return = compute_tax_return(biztax_db, 2025)

    assert tax_return.year == 2025
    assert tax_return.assessment_year == 2026
    assert tax_return.cadre_i is not None
    assert tax_return.cadre_iii is not None
    assert tax_return.cadre_vii is not None
    assert tax_return.cadre_viii is not None


def test_compute_tax_return_sme(biztax_db):
    """SME flag affects tax computation."""
    biztax_db.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('is_sme', 'true')")
    biztax_db.commit()

    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.cadre_viii.is_sme is True


def test_compute_tax_return_non_sme(biztax_db):
    """Non-SME uses standard rate."""
    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.cadre_viii.is_sme is False


def test_compute_tax_return_warnings(biztax_db):
    """Warnings list is populated when cross-check fails."""
    tax_return = compute_tax_return(biztax_db, 2025)
    assert isinstance(tax_return.warnings, list)


# ---------------------------------------------------------------------------
# Filing data persistence tests
# ---------------------------------------------------------------------------


def test_save_and_load_filing_data(db_conn):
    """Save and load a single filing data section."""
    data = {"dividends": "1000", "recipient": "Shareholder A"}
    save_biztax_filing_data(db_conn, 2025, "IV", data)
    db_conn.commit()

    loaded = load_biztax_filing_data(db_conn, 2025, "IV")
    assert loaded == data


def test_load_filing_data_missing(db_conn):
    """Loading non-existent section returns None."""
    loaded = load_biztax_filing_data(db_conn, 2025, "IV")
    assert loaded is None


def test_save_filing_data_upsert(db_conn):
    """Saving the same section twice updates it."""
    save_biztax_filing_data(db_conn, 2025, "IV", {"v": "1"})
    save_biztax_filing_data(db_conn, 2025, "IV", {"v": "2"})
    db_conn.commit()

    loaded = load_biztax_filing_data(db_conn, 2025, "IV")
    assert loaded == {"v": "2"}


def test_load_all_filing_data(db_conn):
    """Load all sections for a year."""
    save_biztax_filing_data(db_conn, 2025, "IV", {"a": "1"})
    save_biztax_filing_data(db_conn, 2025, "IX", {"b": "2"})
    save_biztax_filing_data(db_conn, 2026, "IV", {"c": "3"})
    db_conn.commit()

    all_data = load_all_biztax_filing_data(db_conn, 2025)
    assert len(all_data) == 2
    assert all_data["IV"] == {"a": "1"}
    assert all_data["IX"] == {"b": "2"}


def test_load_all_filing_data_empty(db_conn):
    """Empty result when no sections exist for the year."""
    all_data = load_all_biztax_filing_data(db_conn, 2025)
    assert all_data == {}


# ---------------------------------------------------------------------------
# DNA expansion tests (670 ISoc provision, 658 fines)
# ---------------------------------------------------------------------------


def test_dna_report_includes_670_tax_provision(biztax_db):
    """dna_report() includes the synthetic 670 ISoc provision."""
    from komptine.reports import dna_report

    report = dna_report(biztax_db, 2025)
    row_670 = next((r for r in report.rows if r.account_code == "670"), None)
    assert row_670 is not None
    assert row_670.income_deductibility_pct == Decimal("0")
    assert row_670.expense_amount > ZERO
    # 0% deductible → non-deductible = full amount
    assert row_670.non_deductible_amount == row_670.expense_amount
    assert row_670.deductible_amount == ZERO


def test_dna_report_includes_fines(biztax_db):
    """dna_report() includes 658x fines as 100% non-deductible."""
    add_account(biztax_db, "6580", "Amendes et pénalités", "expense")
    create_journal_entry(
        biztax_db,
        "2025-05-01",
        "ACH",
        "Parking fine",
        [
            JournalEntryLine("6580", Decimal("200"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("200")),
        ],
    )
    biztax_db.commit()

    from komptine.reports import dna_report

    report = dna_report(biztax_db, 2025)
    row_6580 = next((r for r in report.rows if r.account_code == "6580"), None)
    assert row_6580 is not None
    assert row_6580.income_deductibility_pct == Decimal("0")
    assert row_6580.expense_amount == Decimal("200.00")
    assert row_6580.non_deductible_amount == Decimal("200.00")
    assert row_6580.deductible_amount == ZERO


def test_dna_report_adds_back_the_seeded_fines_account(biztax_db):
    """6430 « Amendes et pénalités » is the seeded chart's fines account: a
    VAT fine booked there is added back in full (art. 53, 6° CIR/92), never
    resolved to 100 % deductible."""
    add_account(biztax_db, "6430", "Amendes et pénalités", "expense")
    create_journal_entry(
        biztax_db,
        "2025-05-01",
        "ACH",
        "Amende TVA dépôt tardif",
        [
            JournalEntryLine("6430", Decimal("250"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("250")),
        ],
    )
    biztax_db.commit()

    from komptine.reports import dna_report

    row = next(r for r in dna_report(biztax_db, 2025).rows if r.account_code == "6430")
    assert row.income_deductibility_pct == Decimal("0")
    assert row.non_deductible_amount == Decimal("250.00")
    assert row.deductible_amount == ZERO


def test_dna_report_income_override_wins(biztax_db):
    """A per-account income override lifts the greedy DNA prefix cap.

    A chart may hang honoraires under the "6131" réception prefix (e.g. a
    fees sub-account 613150) — without an override the DNA report manufactures
    50% DNA on a fully deductible charge; a row in
    account_income_deductibility declares the actual rate.
    """
    from komptine.reports import dna_report

    add_account(biztax_db, "613150", "Honoraires", "expense")
    create_journal_entry(
        biztax_db,
        "2025-04-01",
        "ACH",
        "Fees invoice",
        [
            JournalEntryLine("613150", Decimal("1000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("1000")),
        ],
    )
    biztax_db.commit()

    # include_tax_provision=False = the fiscal engine's own non-tax-DNA pass;
    # with the provision included the total would also move by the second-order
    # 670 change (the smaller base shrinks the synthetic provision too).
    before = dna_report(biztax_db, 2025, include_tax_provision=False)
    row = next(r for r in before.rows if r.account_code == "613150")
    assert row.income_deductibility_pct == Decimal("0.50")
    assert row.non_deductible_amount == Decimal("500.00")

    biztax_db.execute(
        "INSERT INTO account_income_deductibility (account_code, rate, note) "
        "VALUES ('613150', '1', 'honoraires — 100% deductible')"
    )
    biztax_db.commit()

    after = dna_report(biztax_db, 2025, include_tax_provision=False)
    row = next((r for r in after.rows if r.account_code == "613150"), None)
    # Fully deductible → zero DNA; the row still surfaces for review.
    assert row is not None
    assert row.income_deductibility_pct == Decimal("1")
    assert row.non_deductible_amount == ZERO
    assert row.deductible_amount == Decimal("1000.00")
    # The fiscal engine reads the same report: total DNA fell by the 500.
    assert after.total_non_deductible == before.total_non_deductible - Decimal("500.00")


def test_dna_report_includes_liberalites(biztax_db):
    """dna_report() includes 6490 libéralités as 100% non-deductible."""
    add_account(biztax_db, "6490", "Libéralités", "expense")
    create_journal_entry(
        biztax_db,
        "2025-05-01",
        "ACH",
        "Patronage membership",
        [
            JournalEntryLine("6490", Decimal("3000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("3000")),
        ],
    )
    biztax_db.commit()

    from komptine.reports import dna_report

    report = dna_report(biztax_db, 2025)
    row_6490 = next((r for r in report.rows if r.account_code == "6490"), None)
    assert row_6490 is not None
    assert row_6490.income_deductibility_pct == Decimal("0")
    assert row_6490.expense_amount == Decimal("3000.00")
    assert row_6490.non_deductible_amount == Decimal("3000.00")
    assert row_6490.deductible_amount == ZERO


def test_dna_report_deductible_donation_added_back_as_charge(biztax_db):
    """6491 dons déductibles is 0% deductible *as a charge* (added back in DNA);
    the donation is instead claimed via the ISoc return (libéralité deduction),
    so booking it must not reduce the taxable base as an ordinary expense."""
    add_account(biztax_db, "6491", "Dons déductibles", "expense")
    create_journal_entry(
        biztax_db,
        "2025-05-20",
        "FIN",
        "Donation to approved vzw (281.71 received)",
        [
            JournalEntryLine("6491", Decimal("1000.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1000.00")),
        ],
    )
    biztax_db.commit()

    from komptine.reports import dna_report

    report = dna_report(biztax_db, 2025)
    row = next((r for r in report.rows if r.account_code == "6491"), None)
    assert row is not None
    assert row.income_deductibility_pct == Decimal("0")
    assert row.non_deductible_amount == Decimal("1000.00")
    assert row.deductible_amount == ZERO


def test_cadre_iii_includes_670_in_total(biztax_db):
    """CadreIII total_dna includes 670 from dna_report (no separate addition)."""
    cadre_iii = compute_cadre_iii(biztax_db, 2025)

    # tax_provision_dna should match the provision amount
    assert cadre_iii.tax_provision_dna > ZERO
    # total_dna includes both restaurant DNA and the 670 provision
    assert cadre_iii.total_dna >= cadre_iii.tax_provision_dna


def test_cadre_iii_rows_populated(biztax_db):
    """CadreIII.rows contains breakdown of DNA accounts."""
    cadre_iii = compute_cadre_iii(biztax_db, 2025)
    assert len(cadre_iii.rows) > 0
    codes = [r.account_code for r in cadre_iii.rows]
    # At minimum: restaurant (6130) and tax provision (670)
    assert "6130" in codes
    assert "670" in codes


def test_cadre_iii_with_fines(biztax_db):
    """CadreIII includes fines (6580) in the DNA breakdown."""
    add_account(biztax_db, "6580", "Amendes et pénalités", "expense")
    create_journal_entry(
        biztax_db,
        "2025-07-01",
        "ACH",
        "Fine",
        [
            JournalEntryLine("6580", Decimal("500"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("500")),
        ],
    )
    biztax_db.commit()

    cadre_iii = compute_cadre_iii(biztax_db, 2025)
    codes = [r.account_code for r in cadre_iii.rows]
    assert "6580" in codes
    fines_row = next(r for r in cadre_iii.rows if r.account_code == "6580")
    assert fines_row.non_deductible_amount == Decimal("500.00")


# ---------------------------------------------------------------------------
# SME remuneration check tests
# ---------------------------------------------------------------------------


def test_sme_remuneration_check_met(biztax_db):
    """Condition met when director remuneration >= 45k."""
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    create_journal_entry(
        biztax_db,
        "2025-12-31",
        "OD",
        "Director fees",
        [
            JournalEntryLine("6185", Decimal("50000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("50000")),
        ],
    )
    biztax_db.commit()

    result = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    assert result.director_remuneration == Decimal("50000.00")
    assert result.threshold == Decimal("45000")
    assert result.condition_met is True
    assert result.shortfall == ZERO


def test_the_remuneration_minimum_follows_the_assessment_year():
    """€45,000 up to assessment year 2026, the indexed €25,000 base (€51,000) from 2027."""
    from komptine.biztax import sme_remuneration_minimum

    assert sme_remuneration_minimum(2019) == (Decimal("45000"), True)
    assert sme_remuneration_minimum(2026) == (Decimal("45000"), True)
    assert sme_remuneration_minimum(2027) == (Decimal("51000"), True)
    # A year whose indexed amount is not known yet: the latest known one, said so.
    assert sme_remuneration_minimum(2028) == (Decimal("51000"), False)


def test_the_2026_exercise_is_held_to_the_2027_minimum(biztax_db):
    """Books of 2026 are assessed in 2027: €48,000 no longer clears the test."""
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    for year in (2025, 2026):
        create_journal_entry(
            biztax_db,
            f"{year}-12-31",
            "OD",
            "Director fees",
            [
                JournalEntryLine("6185", Decimal("48000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("48000")),
            ],
        )
    biztax_db.commit()

    before = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    after = check_sme_remuneration(biztax_db, 2026, Decimal("100000"))
    assert (before.minimum, before.condition_met) == (Decimal("45000"), True)
    assert (after.minimum, after.threshold, after.condition_met) == (
        Decimal("51000"),
        Decimal("51000"),
        False,
    )
    assert after.shortfall == Decimal("3000.00")
    assert after.minimum_confirmed is True
    # A taxable result below the minimum still sets the bar.
    lower = check_sme_remuneration(biztax_db, 2026, Decimal("40000"))
    assert (lower.threshold, lower.condition_met) == (Decimal("40000"), True)


def test_sme_remuneration_check_not_met(biztax_db):
    """Condition not met when director remuneration < threshold."""
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    create_journal_entry(
        biztax_db,
        "2025-12-31",
        "OD",
        "Director fees",
        [
            JournalEntryLine("6185", Decimal("20000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("20000")),
        ],
    )
    biztax_db.commit()

    result = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    assert result.director_remuneration == Decimal("20000.00")
    assert result.threshold == Decimal("45000")
    assert result.condition_met is False
    assert result.shortfall == Decimal("25000.00")


def test_the_remuneration_test_starts_with_the_fifth_taxable_period(biztax_db):
    """Art. 215 al. 3, 4° applies « à partir de la cinquième période imposable depuis leur
    constitution »: in the first four, a low remuneration costs nothing and warns of nothing."""
    from komptine.biztax import save_constitution_date, save_sme_rate

    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    save_sme_rate(biztax_db, 2025, applies=True, basis="petite société, conditions réunies")
    biztax_db.commit()

    before = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    assert (before.applies, before.period_index) == (True, None)  # constitution unknown
    assert any("art. 215 al. 3, 4°" in str(w) for w in compute_tax_return(biztax_db, 2025).warnings)

    save_constitution_date(biztax_db, "2025-02-01", basis="acte constitutif", username="tester")
    biztax_db.commit()

    check = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    assert (check.applies, check.period_index) == (False, 1)
    assert check.condition_met is False  # the figures are still shown
    warnings = [str(w) for w in compute_tax_return(biztax_db, 2025).warnings]
    assert not any("art. 215 al. 3, 4°" in w for w in warnings)


def test_no_warning_names_the_withdrawn_separate_assessment(biztax_db):
    """Art. 219quinquies, the assessment on a remuneration shortfall, was withdrawn by the
    law of 13 April 2019 before it ever applied; the number now holds something else."""
    from komptine.biztax import save_sme_rate

    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    save_sme_rate(biztax_db, 2025, applies=True, basis="petite société, conditions réunies")
    biztax_db.commit()
    warnings = [str(w) for w in compute_tax_return(biztax_db, 2025).warnings]
    assert any("reduced rate" in w and "art. 215 al. 3, 4°" in w for w in warnings)
    assert not any("219quinquies" in w or "cotisation distincte" in w for w in warnings)


def test_sme_remuneration_threshold_capped_by_taxable_base(biztax_db):
    """Threshold = min(45k, taxable_base) when taxable_base < 45k."""
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    create_journal_entry(
        biztax_db,
        "2025-12-31",
        "OD",
        "Director fees",
        [
            JournalEntryLine("6185", Decimal("30000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("30000")),
        ],
    )
    biztax_db.commit()

    result = check_sme_remuneration(biztax_db, 2025, Decimal("25000"))
    assert result.threshold == Decimal("25000")
    assert result.condition_met is True
    assert result.shortfall == ZERO


def test_sme_remuneration_zero_directors_fees(biztax_db):
    """No director fees at all → condition not met."""
    result = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    assert result.director_remuneration == ZERO
    assert result.condition_met is False
    assert result.shortfall == Decimal("45000.00")


def test_sme_remuneration_negative_taxable_base(biztax_db):
    """Negative taxable base → threshold clamped to 0, condition trivially met."""
    result = check_sme_remuneration(biztax_db, 2025, Decimal("-5000"))
    assert result.threshold == ZERO
    assert result.condition_met is True
    assert result.shortfall == ZERO


def test_sme_remuneration_excludes_honoraires_accounts(biztax_db):
    """Only 6185 counts — 6180-6183 honoraires (accountant/lawyer/consultant/
    notary fees) must NOT be treated as director remuneration.

    Summing the whole 618x range would let a company paying its director nothing
    but large professional fees falsely clear the €45k threshold and qualify for
    the 20% reduced rate.
    """
    add_account(biztax_db, "6180", "Honoraires comptables", "expense")
    add_account(biztax_db, "6181", "Honoraires avocats", "expense")
    add_account(biztax_db, "6182", "Honoraires consultants", "expense")
    add_account(biztax_db, "6183", "Honoraires notaire", "expense")
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    create_journal_entry(
        biztax_db,
        "2025-12-31",
        "OD",
        "Professional fees + small director pay",
        [
            JournalEntryLine("6180", Decimal("30000"), Decimal("0")),
            JournalEntryLine("6181", Decimal("40000"), Decimal("0")),
            JournalEntryLine("6182", Decimal("25000"), Decimal("0")),
            JournalEntryLine("6183", Decimal("5000"), Decimal("0")),
            JournalEntryLine("6185", Decimal("10000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("110000")),
        ],
    )
    biztax_db.commit()

    result = check_sme_remuneration(biztax_db, 2025, Decimal("100000"))
    # Only the 6185 line counts — the €100k of honoraires is ignored.
    assert result.director_remuneration == Decimal("10000.00")
    assert result.condition_met is False
    assert result.shortfall == Decimal("35000.00")


def test_compute_tax_return_sme_remuneration_warning(biztax_db):
    """SME tax return includes remuneration warning when condition not met."""
    biztax_db.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('is_sme', 'true')")
    biztax_db.commit()

    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.sme_remuneration is not None
    # No 6185 director remuneration → condition not met
    assert tax_return.sme_remuneration.condition_met is False
    assert any("SME reduced rate" in w for w in tax_return.warnings)


def test_compute_tax_return_non_sme_no_remuneration_check(biztax_db):
    """Non-SME returns do not include the remuneration check."""
    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.sme_remuneration is None


def test_compute_tax_return_sme_remuneration_met(biztax_db):
    """SME with sufficient director remuneration → no warning."""
    biztax_db.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('is_sme', 'true')")
    add_account(biztax_db, "6185", "Rémunérations des dirigeants", "expense")
    create_journal_entry(
        biztax_db,
        "2025-12-31",
        "OD",
        "Director fees",
        [
            JournalEntryLine("6185", Decimal("50000"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("50000")),
        ],
    )
    biztax_db.commit()

    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.sme_remuneration is not None
    assert tax_return.sme_remuneration.condition_met is True
    assert not any("SME reduced rate" in w for w in tax_return.warnings)


# ---------------------------------------------------------------------------
# Cadre VI — deduction_category handling
# ---------------------------------------------------------------------------


def _add_vi_asset(conn, label, category, *, cost="1000", date="2025-06-01", attestation=None):
    from komptine.fixed_assets import add_asset

    return add_asset(
        conn,
        label=label,
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date=date,
        acquisition_cost=Decimal(cost),
        useful_life_years=5,
        deduction_category=category,
        deduction_attestation=attestation,
    )


@pytest.fixture
def vi_db(db_conn):
    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2409", "Amortissements sur mobilier", "asset")
    add_account(db_conn, "6302", "Dotations aux amortissements", "expense")
    return db_conn


def test_cadre_vi_none_category_excluded(vi_db):
    """An asset with deduction_category='none' contributes zero and is
    reported under excluded_assets — never silently dropped."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Voiture", "none", cost="30000")
    _add_vi_asset(vi_db, "Bureau", "standard", cost="1000")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert len(cadre_vi.assets) == 1
    assert cadre_vi.assets[0].label == "Bureau"
    # 2025 standard rate 10% on 1000
    assert cadre_vi.current_year_deduction == Decimal("100.00")

    assert len(cadre_vi.excluded_assets) == 1
    excluded = cadre_vi.excluded_assets[0]
    assert excluded.label == "Voiture"
    assert excluded.deduction_category == "none"
    assert excluded.deduction_rate == ZERO
    assert excluded.deduction_amount == ZERO


def test_cadre_vi_null_category_uses_ordinary_rate(vi_db):
    """An unclassified asset computes at the ordinary rate."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Machine", None, cost="2000")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert len(cadre_vi.assets) == 1
    assert cadre_vi.assets[0].deduction_category is None
    assert cadre_vi.assets[0].column == "ordinaire"
    assert cadre_vi.assets[0].deduction_rate == Decimal("10")
    assert cadre_vi.current_year_deduction == Decimal("200.00")
    assert cadre_vi.excluded_assets == []


def test_cadre_vi_energy_without_attestation_falls_back_to_ordinary(vi_db):
    """The enhanced energy rate needs a regional attestation (art. 69 CIR92).

    Without one the asset is NOT excluded — it is declared in the ordinary
    275U column at that column's rate.
    """
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Chaudière pellets", "energy", cost="10000", date="2023-05-01")
    _add_vi_asset(vi_db, "Mobilier", "standard", cost="10000", date="2023-05-01")

    cadre_vi = compute_cadre_vi(vi_db, 2023, Decimal("100000"))

    by_label = {a.label: a for a in cadre_vi.assets}
    pellets = by_label["Chaudière pellets"]
    assert pellets.deduction_rate == Decimal("8")
    assert pellets.deduction_amount == Decimal("800.00")
    # The register still says what the asset IS; only the column changes.
    assert pellets.deduction_category == "energy"
    assert pellets.column == "ordinaire"
    assert by_label["Mobilier"].deduction_rate == Decimal("8")
    assert cadre_vi.current_year_deduction == Decimal("1600.00")
    assert cadre_vi.excluded_assets == []


def test_cadre_vi_energy_with_attestation_takes_enhanced_rate(vi_db):
    """With an attestation on the register, the enhanced column applies."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(
        vi_db,
        "Chaudière pellets",
        "energy",
        cost="10000",
        date="2023-05-01",
        attestation="SPW Énergie 2023/4711 du 12/03/2024",
    )

    cadre_vi = compute_cadre_vi(vi_db, 2023, Decimal("100000"))

    asset = cadre_vi.assets[0]
    assert asset.deduction_rate == Decimal("20.5")
    assert asset.deduction_amount == Decimal("2050.00")
    assert asset.column == "energy"


def test_cadre_vi_corona_boost_beats_the_enhanced_column(vi_db):
    """2021-2022: the 25 % ordinary rate is better than 13,5 % energy.

    The two columns are alternatives, so the better AVAILABLE rate wins — an
    attested energy asset of 2022 is still declared as an ordinary investment.
    """
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(
        vi_db,
        "Pompe à chaleur",
        "energy",
        cost="10000",
        date="2022-06-01",
        attestation="attestation régionale",
    )

    cadre_vi = compute_cadre_vi(vi_db, 2022, Decimal("100000"))

    asset = cadre_vi.assets[0]
    assert asset.deduction_rate == Decimal("25")
    assert asset.column == "ordinaire"


def test_corona_boost_window_runs_on_the_acquisition_date(vi_db):
    """The boost is defined by acquisition date, not by the exercise."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Avant", "standard", cost="10000", date="2020-03-11")
    _add_vi_asset(vi_db, "Après", "standard", cost="10000", date="2020-03-12")

    cadre_vi = compute_cadre_vi(vi_db, 2020, Decimal("100000"))

    by_label = {a.label: a for a in cadre_vi.assets}
    assert by_label["Avant"].deduction_rate == Decimal("8")
    assert by_label["Après"].deduction_rate == Decimal("25")


def test_deduction_rate_unknown_year_raises(vi_db):
    """An unrecorded year raises rather than deducting at a guessed rate."""
    from komptine.biztax import compute_cadre_vi, resolve_deduction_rate

    with pytest.raises(ValueError, match="no ordinary investment-deduction rate"):
        resolve_deduction_rate(2031, "standard", acquisition_date="2031-05-01")

    _add_vi_asset(vi_db, "Mobilier", "standard", cost="1000", date="2031-05-01")
    with pytest.raises(ValueError, match="income year 2031"):
        compute_cadre_vi(vi_db, 2031, Decimal("100000"))


# ---------------------------------------------------------------------------
# Cadre VI — art. 1:24 CSA gates the ordinary column
# ---------------------------------------------------------------------------


def test_small_company_unassessed_changes_no_figure(vi_db):
    """None = never assessed: the ordinary column stays open, nothing moves."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Mobilier", "standard", cost="10000")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert cadre_vi.small_company is None
    assert cadre_vi.current_year_deduction == Decimal("1000.00")


def test_small_company_false_closes_the_ordinary_column(vi_db):
    """A company outside art. 1:24 deducts 0 % there (art. 201 §1 2°)."""
    from komptine.biztax import compute_cadre_vi, save_small_company

    _add_vi_asset(vi_db, "Mobilier", "standard", cost="10000")
    save_small_company(
        vi_db,
        2025,
        applies=False,
        basis="total du bilan et chiffre d'affaires dépassés en 2024 et 2025",
    )

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert cadre_vi.small_company is False
    assert cadre_vi.assets == []
    assert cadre_vi.current_year_deduction == ZERO
    # Reported, not dropped: the asset shows with a zero.
    assert [a.label for a in cadre_vi.excluded_assets] == ["Mobilier"]


def test_small_company_true_is_byte_identical_to_unassessed(vi_db):
    from komptine.biztax import compute_cadre_vi, save_small_company

    _add_vi_asset(vi_db, "Mobilier", "standard", cost="10000")
    before = compute_cadre_vi(vi_db, 2025, Decimal("100000"))
    save_small_company(vi_db, 2025, applies=True, basis="aucun critère dépassé")
    after = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert after.current_year_deduction == before.current_year_deduction
    assert after.small_company is True


def test_small_company_requires_a_basis(vi_db):
    from komptine.biztax import save_small_company

    with pytest.raises(ValueError, match="requires a basis"):
        save_small_company(vi_db, 2025, applies=True, basis="  ")


def test_small_company_is_not_sme_rate(vi_db):
    """The two decisions are independent.

    A company can be a petite société at art. 1:24 CSA (so the ordinary column
    is open) while failing art. 215 al. 3's remuneration floor (so the reduced
    rate does not apply). Neither may be read off the other.
    """
    from komptine.biztax import load_small_company, load_sme_rate, save_small_company, save_sme_rate

    save_small_company(vi_db, 2025, applies=True, basis="un seul critère dépassé")
    save_sme_rate(vi_db, 2025, applies=False, basis="aucun dirigeant rémunéré à 45.000 EUR")

    assert load_small_company(vi_db, 2025) is True
    assert load_sme_rate(vi_db, 2025) is False


def test_generic_writer_refuses_small_company(vi_db):
    from komptine.biztax import save_biztax_filing_data
    from komptine.exceptions import KomptineError

    with pytest.raises(KomptineError, match="dedicated writer"):
        save_biztax_filing_data(vi_db, 2025, "small_company", {"applies": "1"})


# ---------------------------------------------------------------------------
# Cadre VI — art. 75, 3° cession of use
# ---------------------------------------------------------------------------


def _verdict(conn, asset_id, verdict, kept, *, basis="facture au dossier"):
    from komptine.fixed_assets import set_deduction_verdict

    set_deduction_verdict(
        conn,
        asset_id,
        verdict=verdict,
        kept_fraction=kept,
        basis=basis,
        username="tester",
    )


def test_cadre_vi_without_verdicts_is_unchanged(vi_db):
    """Zero verdict rows reproduce the behaviour from before the test existed."""
    from komptine.biztax import compute_cadre_vi

    _add_vi_asset(vi_db, "Mobilier", "standard", cost="10000")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    asset = cadre_vi.assets[0]
    assert asset.deduction_amount == Decimal("1000.00")
    assert asset.kept_fraction == Decimal("1")
    assert asset.art75_verdict == ""
    assert cadre_vi.unresolved_assets == []
    assert cadre_vi.art75_excluded_amount == ZERO


def test_cadre_vi_partial_verdict_apportions_the_deduction(vi_db):
    """A mixed asset keeps the deduction on its own share, not all or nothing."""
    from komptine.biztax import compute_cadre_vi

    asset_id = _add_vi_asset(vi_db, "Aménagement A", "standard", cost="30000")
    _verdict(
        vi_db,
        asset_id,
        "partiel",
        Decimal(5) / Decimal(6),
        basis="cinq sixièmes à usage professionnel, le reste cédé",
    )

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    asset = cadre_vi.assets[0]
    # 30000 * 10% = 3000 gross, five sixths retained
    assert asset.gross_deduction_amount == Decimal("3000.00")
    assert asset.deduction_amount == Decimal("2500.00")
    assert asset.art75_verdict == "partiel"
    assert cadre_vi.current_year_deduction == Decimal("2500.00")
    assert cadre_vi.art75_excluded_amount == Decimal("500.00")


def test_cadre_vi_excluded_verdict_reports_the_asset_with_zero(vi_db):
    """A wholly ceded asset is listed, never silently dropped."""
    from komptine.biztax import compute_cadre_vi

    asset_id = _add_vi_asset(vi_db, "Équipement B", "standard", cost="10000")
    _add_vi_asset(vi_db, "Tondeuse", "standard", cost="10000")
    _verdict(vi_db, asset_id, "exclu", Decimal("0"), basis="usage cédé à un tiers")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert [a.label for a in cadre_vi.assets] == ["Tondeuse"]
    assert cadre_vi.current_year_deduction == Decimal("1000.00")
    excluded = [a for a in cadre_vi.excluded_assets if a.label == "Équipement B"]
    assert len(excluded) == 1
    assert excluded[0].deduction_amount == ZERO
    assert excluded[0].gross_deduction_amount == Decimal("1000.00")
    assert excluded[0].art75_verdict == "exclu"


def test_cadre_vi_unresolved_verdict_computes_but_is_flagged(vi_db):
    """'a_verifier' claims as before AND shows up as unfinished work."""
    from komptine.biztax import compute_cadre_vi

    asset_id = _add_vi_asset(vi_db, "Mobilier 2021", "standard", cost="10000")
    _verdict(vi_db, asset_id, "a_verifier", Decimal("1"), basis="affectation à identifier")

    cadre_vi = compute_cadre_vi(vi_db, 2025, Decimal("100000"))

    assert cadre_vi.current_year_deduction == Decimal("1000.00")
    assert [a.label for a in cadre_vi.unresolved_assets] == ["Mobilier 2021"]


def test_deduction_verdict_requires_a_basis_and_a_username(vi_db):
    from komptine.exceptions import ValidationError
    from komptine.fixed_assets import set_deduction_verdict

    asset_id = _add_vi_asset(vi_db, "Mobilier", "standard")

    with pytest.raises(ValidationError, match="requires a basis"):
        set_deduction_verdict(
            vi_db,
            asset_id,
            verdict="exclu",
            kept_fraction=Decimal("0"),
            basis="   ",
            username="tester",
        )
    with pytest.raises(ValidationError, match="requires a username"):
        set_deduction_verdict(
            vi_db, asset_id, verdict="exclu", kept_fraction=Decimal("0"), basis="louée", username=""
        )


def test_deduction_verdict_refuses_a_self_contradicting_row(vi_db):
    """The word and the number must agree — 'exclu' keeping 100% is a trap."""
    from komptine.exceptions import ValidationError
    from komptine.fixed_assets import set_deduction_verdict

    asset_id = _add_vi_asset(vi_db, "Mobilier", "standard")

    with pytest.raises(ValidationError, match="kept_fraction must be 0"):
        set_deduction_verdict(
            vi_db,
            asset_id,
            verdict="exclu",
            kept_fraction=Decimal("1"),
            basis="louée",
            username="tester",
        )
    with pytest.raises(ValidationError, match="kept_fraction must be 1"):
        set_deduction_verdict(
            vi_db,
            asset_id,
            verdict="ok",
            kept_fraction=Decimal("0.5"),
            basis="gardée",
            username="tester",
        )
    with pytest.raises(ValidationError, match="strictly between 0 and 1"):
        set_deduction_verdict(
            vi_db,
            asset_id,
            verdict="partiel",
            kept_fraction=Decimal("1"),
            basis="mixte",
            username="tester",
        )


def test_deduction_verdict_is_audited(vi_db):
    from komptine.fixed_assets import set_deduction_verdict

    asset_id = _add_vi_asset(vi_db, "Mobilier", "standard")
    set_deduction_verdict(
        vi_db,
        asset_id,
        verdict="exclu",
        kept_fraction=Decimal("0"),
        basis="usage cédé à un tiers",
        username="tester",
    )

    rows = vi_db.execute(
        "SELECT username, action, entity_type, entity_id FROM audit_log "
        "WHERE entity_type = 'fixed_asset_deduction_verdict'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["username"] == "tester"
    assert rows[0]["action"] == "update"


# ---------------------------------------------------------------------------
# No accroissement d'impôt is modelled (art. 444 CIR92 is the administration's
# sanction on enrolment, not a declaration figure) — the tax due IS Cadre VIII.
# ---------------------------------------------------------------------------


def test_tax_due_is_the_cadre_viii_amount(biztax_db):
    tax_return = compute_tax_return(biztax_db, 2025)
    assert tax_return.cadre_viii.tax_amount == tax_return.fiscal_tax.computed_total
    # The return object carries no accroissement or total-tax-due field.
    for gone in ("accroissement_rate", "accroissement_amount", "total_tax_due"):
        assert not hasattr(tax_return, gone)
    assert not hasattr(tax_return.fiscal_tax, "tax_before_accroissement")


# ---------------------------------------------------------------------------
# Long first exercise (pnl_year_groups): the cadre VIEWS must span the whole
# merged exercise, not just its end calendar year. The fiscal
# engine is exercise-aware, and so is the presentation, so the base-from-cadres
# consistency guard ties with no warning.
# ---------------------------------------------------------------------------


@pytest.fixture
def merged_exercise_db(db_conn):
    """A 2022–2023 long first exercise (``pnl_year_groups`` [[2022, 2023]]):
    a 2022 stub with a small loss and DNA, plus a 2023 profit with DNA. No
    13/14 opening, so the carried-forward start is 0.

    Figures (non-SME):
      exercise pre-tax  = -1000 (2022) + 39000 (2023)       = 38000
      non-tax DNA       = 310 (2022) + 310 (2023)           =   620
      taxable base      = 38000 + 620                        = 38620
      provision (25%)   = 9655.00
      exercise net      = 38000 - 9655                       = 28345
    """
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "141", "Perte reportée", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6130", "Frais de restaurant", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2022, 2023]]')"
    )
    create_journal_entry(
        db_conn,
        "2022-11-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), ZERO),
            JournalEntryLine("100", ZERO, Decimal("50000")),
        ],
    )
    # 2022 stub: restaurant 1000 → pre-tax -1000, DNA 310.
    create_journal_entry(
        db_conn,
        "2022-12-01",
        "ACH",
        "Dinner 2022",
        [
            JournalEntryLine("6130", Decimal("1000"), ZERO),
            JournalEntryLine("550", ZERO, Decimal("1000")),
        ],
    )
    # 2023: sale 40000 and restaurant 1000 → pre-tax 39000, DNA 310.
    create_journal_entry(
        db_conn,
        "2023-06-01",
        "VEN",
        "Sale 2023",
        [
            JournalEntryLine("550", Decimal("40000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("40000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2023-09-01",
        "ACH",
        "Dinner 2023",
        [
            JournalEntryLine("6130", Decimal("1000"), ZERO),
            JournalEntryLine("550", ZERO, Decimal("1000")),
        ],
    )
    db_conn.commit()
    return db_conn


def test_exercise_for_year(merged_exercise_db):
    """The merged member years share one exercise tuple; a later year is its own."""
    assert exercise_for_year(merged_exercise_db, 2022) == (2022, 2023)
    assert exercise_for_year(merged_exercise_db, 2023) == (2022, 2023)
    # A year outside any group is a single-year exercise even when a group exists.
    assert exercise_for_year(merged_exercise_db, 2024) == (2024,)


def test_merged_cadre_i_spans_exercise(merged_exercise_db):
    """Cadre I result_of_period is the EXERCISE net; the start boundary sits
    before the exercise's first year, so carried-forward starts at 0."""
    ci = compute_cadre_i(merged_exercise_db, 2023)
    assert ci.result_of_period == Decimal("28345.00")
    assert ci.carried_forward_start == ZERO
    assert ci.carried_forward_end == Decimal("28345.00")
    assert ci.carried_forward_movement == Decimal("28345.00")
    assert ci.reserves_start == ZERO
    assert ci.reserves_end == ZERO


def test_merged_cadre_iii_aggregates_both_years(merged_exercise_db):
    """Cadre III aggregates DNA over both calendar years — the 2022 stub's own
    restaurant DNA is kept — while the 670 provision (end year
    only) is counted exactly once."""
    c3 = compute_cadre_iii(merged_exercise_db, 2023)
    assert c3.tax_provision_dna == Decimal("9655.00")
    assert c3.total_dna == Decimal("10275.00")  # 620 DNA + 9655 provision
    by_code = {r.account_code: r for r in c3.rows}
    assert by_code["6130"].expense_amount == Decimal("2000.00")  # 1000 + 1000
    assert by_code["6130"].non_deductible_amount == Decimal("620.00")  # 310 + 310
    assert by_code["670"].non_deductible_amount == Decimal("9655.00")


def test_merged_tax_return_ties_no_warning(merged_exercise_db):
    """The full return ties: cross-check passes and the base-from-cadres guard
    does not fire."""
    tr = compute_tax_return(merged_exercise_db, 2023)
    assert tr.fiscal_tax.exercise_years == (2022, 2023)
    assert tr.cadre_viii.taxable_base == Decimal("38620.00")
    assert tr.cadre_viii.tax_amount == Decimal("9655.00")
    assert tr.cadre_i.result_of_period == Decimal("28345.00")
    assert tr.pnl_net_result == Decimal("28345.00")
    assert tr.cross_check_ok
    assert not any("differs from the fiscal engine" in w for w in tr.warnings)
    # The base reconstructs from the (now exercise-wide) cadres.
    base = (
        tr.cadre_i.result_of_period
        + tr.cadre_iii.total_dna
        - tr.cadre_vi.deduction_used
        - tr.cadre_vii.losses_consumed
    )
    assert base == tr.fiscal_tax.taxable_base


def test_merged_stub_year_raises(merged_exercise_db):
    """A stub year inside the exercise files no return of its own and raises,
    pointing at the exercise end year."""
    with pytest.raises(ValueError, match="stub year"):
        compute_tax_return(merged_exercise_db, 2022)


def test_merged_fill_sheet_spans_exercise(merged_exercise_db):
    """The fill sheet's period opens on the exercise's first calendar year; the
    end date and assessment year stay the income (end) year."""
    from komptine.biztax_fillsheet import compute_fill_sheet

    sheet = compute_fill_sheet(merged_exercise_db, 2023)
    assert (sheet.period_from, sheet.period_to) == ("2022-01-01", "2023-12-31")
    assert sheet.assessment_year == 2024
    # The whole exercise's result + DNA, not the end year's alone.
    assert sheet.line("1410").amount == Decimal("38620.00")
    assert sheet.line("1208").amount == Decimal("620.00")


def test_merged_sme_remuneration_sums_over_exercise(merged_exercise_db):
    """Director remuneration (6185) sums over the exercise window — art. 215 §3
    refers to the taxable period, which is the whole long first exercise."""
    add_account(merged_exercise_db, "6185", "Rémunérations des dirigeants", "expense")
    # 25k in each calendar year: 50k over the exercise, but only 25k in 2023 alone.
    for date in ("2022-12-31", "2023-12-31"):
        create_journal_entry(
            merged_exercise_db,
            date,
            "OD",
            "Director fees",
            [
                JournalEntryLine("6185", Decimal("25000"), ZERO),
                JournalEntryLine("550", ZERO, Decimal("25000")),
            ],
        )
    merged_exercise_db.commit()

    over_exercise = check_sme_remuneration(
        merged_exercise_db,
        2023,
        Decimal("100000"),
        from_date="2022-01-01",
        to_date="2023-12-31",
    )
    assert over_exercise.director_remuneration == Decimal("50000.00")
    assert over_exercise.condition_met is True

    # The default (calendar-2023) window still sees only the 2023 slice.
    calendar_only = check_sme_remuneration(merged_exercise_db, 2023, Decimal("100000"))
    assert calendar_only.director_remuneration == Decimal("25000.00")


def test_normal_year_after_merged_is_single_year(merged_exercise_db):
    """A normal year following the merged exercise reduces to the single-year
    computation exactly — the byte-identical invariant for non-grouped years."""
    from komptine.reports import profit_and_loss

    create_journal_entry(
        merged_exercise_db,
        "2024-05-01",
        "VEN",
        "Sale 2024",
        [
            JournalEntryLine("550", Decimal("10000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("10000")),
        ],
    )
    merged_exercise_db.commit()

    tr = compute_tax_return(merged_exercise_db, 2024)
    assert tr.fiscal_tax.exercise_years == (2024,)
    single = profit_and_loss(merged_exercise_db, "2024-01-01", "2024-12-31").net_result.quantize(
        Decimal("0.01")
    )
    assert tr.cadre_i.result_of_period == single
    assert tr.cross_check_ok


# ---------------------------------------------------------------------------
# Libéralités (art. 199-200 CIR92) deduction tests
# ---------------------------------------------------------------------------


def test_liberalites_no_record_is_byte_identical(biztax_db):
    """With no liberalites record the fiscal computation is unchanged."""
    fiscal = compute_fiscal_tax(biztax_db, 2025)
    assert fiscal.liberalites_amount == ZERO
    assert fiscal.liberalites_deduction == ZERO
    assert fiscal.liberalites_basis is None
    tr = compute_tax_return(biztax_db, 2025)
    assert tr.cadre_viii.liberalites_deduction == ZERO


def test_liberalites_deduction_capped_at_5pct(biztax_db):
    """A certified amount above the art. 200 cap deducts only 5% of the base."""
    from komptine.biztax import save_liberalites

    baseline = compute_fiscal_tax(biztax_db, 2025)
    save_liberalites(biztax_db, 2025, amount="9000", basis="attest 281.71 n°1/2025 Test vzw")
    biztax_db.commit()
    fiscal = compute_fiscal_tax(biztax_db, 2025)
    base = baseline.pretax_result + baseline.non_tax_dna
    expected = (base * Decimal("0.05")).quantize(Decimal("0.01"))
    assert fiscal.liberalites_amount == Decimal("9000.00")
    assert fiscal.liberalites_deduction == expected
    assert fiscal.taxable_base == (baseline.taxable_base - expected).quantize(Decimal("0.01"))
    tr = compute_tax_return(biztax_db, 2025)
    assert tr.cadre_viii.liberalites_deduction == expected
    # The cadre-derived base still ties to the engine (no drift warning).
    assert not any("differs from the" in w and "engine" in w for w in tr.warnings)


def test_liberalites_small_amount_fully_deducted(biztax_db):
    """A certified amount below both caps deducts in full."""
    from komptine.biztax import save_liberalites

    baseline = compute_fiscal_tax(biztax_db, 2025)
    save_liberalites(biztax_db, 2025, amount="100", basis="attest 281.71 n°2/2025")
    biztax_db.commit()
    fiscal = compute_fiscal_tax(biztax_db, 2025)
    assert fiscal.liberalites_deduction == Decimal("100.00")
    assert fiscal.taxable_base == (baseline.taxable_base - Decimal("100")).quantize(Decimal("0.01"))


def test_liberalites_clear_restores_default(biztax_db):
    from komptine.biztax import clear_liberalites, load_liberalites, save_liberalites

    save_liberalites(biztax_db, 2025, amount="100", basis="attest x")
    biztax_db.commit()
    assert load_liberalites(biztax_db, 2025) is not None
    clear_liberalites(biztax_db, 2025, username="tester", reason="test correction")
    biztax_db.commit()
    assert load_liberalites(biztax_db, 2025) is None
    assert compute_fiscal_tax(biztax_db, 2025).liberalites_deduction == ZERO


def test_liberalites_writer_validations(biztax_db):
    from komptine.biztax import LIBERALITES_SECTION, save_liberalites
    from komptine.exceptions import KomptineError

    with pytest.raises(ValueError):
        save_liberalites(biztax_db, 2025, amount="100", basis="")
    with pytest.raises(ValueError):
        save_liberalites(biztax_db, 2025, amount="0", basis="attest")
    with pytest.raises(ValueError):
        save_liberalites(biztax_db, 2025, amount="-5", basis="attest")
    with pytest.raises(ValueError):
        save_liberalites(biztax_db, 2025, amount="junk", basis="attest")
    with pytest.raises(KomptineError):
        save_biztax_filing_data(biztax_db, 2025, LIBERALITES_SECTION, {"amount": "1", "basis": "x"})


def test_liberalites_warning_when_6491_unclaimed(biztax_db):
    """A 6491 balance with no record surfaces a warning on the return."""
    add_account(biztax_db, "6491", "Dons déductibles", "expense")
    create_journal_entry(
        biztax_db,
        "2025-07-01",
        "ACH",
        "Certified donation",
        [
            JournalEntryLine("6491", Decimal("500"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("500")),
        ],
    )
    biztax_db.commit()
    tr = compute_tax_return(biztax_db, 2025)
    assert any("liberalites" in w for w in tr.warnings)
    # Recording the gift makes the warning go away.
    from komptine.biztax import save_liberalites

    save_liberalites(biztax_db, 2025, amount="500", basis="attest 281.71")
    biztax_db.commit()
    tr2 = compute_tax_return(biztax_db, 2025)
    assert not any("liberalites" in w for w in tr2.warnings)


def test_liberalites_on_the_fill_sheet(biztax_db):
    """The deduction lands on 1432 (éléments non imposables, via 1601)."""
    from komptine.biztax import save_liberalites
    from komptine.biztax_fillsheet import compute_fill_sheet

    save_liberalites(biztax_db, 2025, amount="100", basis="attest")
    biztax_db.commit()
    tr = compute_tax_return(biztax_db, 2025)
    sheet = compute_fill_sheet(biztax_db, 2025)
    assert sheet.line("1432").amount == tr.fiscal_tax.liberalites_deduction == Decimal("100.00")


def test_liberalites_never_creates_a_loss(db_conn):
    """No deduction on a loss-making exercise: the record is inert."""
    from komptine.biztax import save_liberalites

    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "6110", "Entretien", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    create_journal_entry(
        db_conn,
        "2025-03-01",
        "ACH",
        "Expense only",
        [
            JournalEntryLine("6110", Decimal("1000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1000")),
        ],
    )
    db_conn.commit()
    save_liberalites(db_conn, 2025, amount="100", basis="attest")
    db_conn.commit()
    fiscal = compute_fiscal_tax(db_conn, 2025)
    assert fiscal.liberalites_deduction == ZERO
    assert fiscal.taxable_base == ZERO


# ---------------------------------------------------------------------------
# Retiring a filing section says what was there
# ---------------------------------------------------------------------------


class TestDeleteBiztaxFilingData:
    def test_removes_the_row_and_records_the_old_value(self, db_conn):
        from komptine.biztax import (
            delete_biztax_filing_data,
            load_biztax_filing_data,
            save_biztax_filing_data,
        )

        save_biztax_filing_data(
            db_conn,
            2024,
            "VI_carryforward",
            {"carryforward_amount": "20000.00", "note": "derived"},
        )

        removed = delete_biztax_filing_data(
            db_conn,
            2024,
            "VI_carryforward",
            username="tester",
            reason="inerte — la chaîne est dérivée lot par lot",
        )

        assert removed["carryforward_amount"] == "20000.00"
        assert load_biztax_filing_data(db_conn, 2024, "VI_carryforward") is None
        row = db_conn.execute(
            "SELECT username, action, entity_id, changes FROM audit_log "
            "WHERE entity_type = 'biztax_filing_data' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert (row["username"], row["action"], row["entity_id"]) == (
            "tester",
            "delete",
            "2024/VI_carryforward",
        )
        assert "20000.00" in row["changes"] and "inerte" in row["changes"]

    def test_absent_row_is_not_an_error_and_logs_nothing(self, db_conn):
        from komptine.biztax import delete_biztax_filing_data

        assert (
            delete_biztax_filing_data(
                db_conn, 2024, "VI_carryforward", username="tester", reason="ménage"
            )
            is None
        )
        assert (
            db_conn.execute(
                "SELECT COUNT(*) c FROM audit_log WHERE entity_type = 'biztax_filing_data'"
            ).fetchone()["c"]
            == 0
        )

    def test_requires_a_username_and_a_reason(self, db_conn):
        from komptine.biztax import delete_biztax_filing_data, save_biztax_filing_data

        save_biztax_filing_data(db_conn, 2024, "VI_carryforward", {"carryforward_amount": "1"})

        from komptine.exceptions import ValidationError

        with pytest.raises(ValidationError, match="username"):
            delete_biztax_filing_data(
                db_conn, 2024, "VI_carryforward", username=" ", reason="parce que"
            )
        with pytest.raises(ValidationError, match="reason"):
            delete_biztax_filing_data(
                db_conn, 2024, "VI_carryforward", username="tester", reason="  "
            )

    def test_refuses_a_recorded_decision(self, db_conn):
        """A section with a dedicated writer and a mandatory basis is not housekeeping."""
        from komptine.biztax import delete_biztax_filing_data, save_opening_fiscal_losses
        from komptine.exceptions import KomptineError

        save_opening_fiscal_losses(db_conn, 2021, amount=Decimal("1000"), basis="XBRL 2020")

        with pytest.raises(KomptineError, match="not a cleanup"):
            delete_biztax_filing_data(
                db_conn, 2021, "opening_losses", username="tester", reason="ménage"
            )


@pytest.mark.parametrize(
    "section", ["enrolled-tax", "Enrolled_Tax", "loss-deduction", " sme_rate "]
)
def test_a_dedicated_section_is_refused_in_any_spelling(biztax_db, section):
    """The generic writer refuses a dedicated section however it is spelled."""
    from komptine.biztax import save_biztax_filing_data
    from komptine.exceptions import KomptineError

    with pytest.raises(KomptineError, match="dedicated writer"):
        save_biztax_filing_data(biztax_db, 2025, section, {"amount": "1.00"})
    assert biztax_db.execute("SELECT COUNT(*) FROM biztax_filing_data").fetchone()[0] == 0


def test_empty_books_say_there_is_nothing_to_compute_yet(db_conn):
    """A new company before its first booking has nothing to compute yet: the error says so,
    not that « 2025 is not the final year of a fiscal exercise »."""
    from komptine.biztax import compute_tax_return

    with pytest.raises(ValueError, match="no journal entry up to 2025: nothing to compute yet"):
        compute_tax_return(db_conn, 2025)
