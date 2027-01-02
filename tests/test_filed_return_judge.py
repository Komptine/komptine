"""A filed ISoc return keeps its figures: every write that would move them is refused.

The accounting judge (``locked_years.hold``) compares a locked year with its snapshot, and
a deposited year whose provision is recorded (``filed_provision``) moves none of its
accounts whatever its tax computation does: the return filed could change beneath it.
Beside it, a second judge compares each filed return's own figures — the official codes of
its fill sheet — before and after the write, and refuses a write that moves them, naming
the return and the way out: withdraw that return first, the later returns before the
earlier ones (third review of #107).
"""

from __future__ import annotations

import pytest

from komptine.accounts import add_account
from komptine.biztax import compute_fiscal_tax, save_filed_provision
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.exceptions import ValidationError
from komptine.vehicles import update_vehicle
from komptine.year_close import (
    close_year,
    integrity_check,
    mark_biztax_filed,
    withdraw_biztax_filing,
)
from tests.test_car_rate_long_first_year import _book, _car_sold_in_2026, _file, _long_first_year


def _codes(conn, year: int) -> dict:
    sheet = compute_fill_sheet(conn, year)
    return {
        (section.tab, line.code): (line.amount, line.start, line.answer)
        for section in sheet.sections
        for line in section.lines
    }


def _loss_then_profit(conn) -> str:
    """A first exercise 2024–2025 at a loss (25,000 of supplies beside the car), 2026 in
    profit: the 2026 return deducts the 2025 loss. Both returns filed before the rules
    were recorded, the accounts deposited."""
    car = _long_first_year(conn, 2024, 2025)
    add_account(conn, "6100", "Fournitures", "expense")
    _book(conn, "2025-07-01", "6100", "550", "25000")
    _book(conn, "2026-06-15", "550", "700", "20000")
    _file(conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    _file(conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")
    return car


def test_withdrawing_an_earlier_return_is_refused_while_a_later_one_carries_its_loss(db_conn):
    """Withdrawn, 2025 reads the rule: its loss grows by 600, and the filed 2026 return
    would deduct it. Refused, naming 2026 and the way out; nothing moves."""
    _loss_then_profit(db_conn)
    filed = compute_fiscal_tax(db_conn, 2026)
    codes = _codes(db_conn, 2026)

    with pytest.raises(ValidationError, match="ISoc return of 2026") as refused:
        withdraw_biztax_filing(db_conn, 2025, "t")

    assert "withdraw" in str(refused.value).lower()
    after = compute_fiscal_tax(db_conn, 2026)
    assert (after.opening_fiscal_losses, after.computed_total) == (
        filed.opening_fiscal_losses,
        filed.computed_total,
    )
    assert _codes(db_conn, 2026) == codes
    assert db_conn.execute(
        "SELECT biztax_filed_at FROM annual_filings WHERE year = 2025"
    ).fetchone()["biztax_filed_at"]


def test_later_returns_withdrawn_first_let_the_earlier_one_take_the_rule(db_conn):
    _loss_then_profit(db_conn)
    old_losses = compute_fiscal_tax(db_conn, 2026).opening_fiscal_losses

    withdraw_biztax_filing(db_conn, 2026, "t")
    withdraw_biztax_filing(db_conn, 2025, "t")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX 2025 bis")
    mark_biztax_filed(db_conn, 2026, "t", reference="BIZTAX 2026 bis")

    # 2025 adds back 500 instead of 1,100: its loss, carried into 2026, grows by 600.
    assert compute_fiscal_tax(db_conn, 2026).opening_fiscal_losses == old_losses + 600


def _filed_and_deposited(conn) -> str:
    """The 2024–2025 exercise closed, deposited and its return filed before the rules."""
    car = _long_first_year(conn, 2024, 2025)
    _file(conn, 2025, biztax="2026-09-30T09:00:00+00:00")
    close_year(conn, 2024, force_warnings=True)
    close_year(conn, 2025, force_warnings=True)
    conn.execute("UPDATE annual_filings SET bnb_filed_at = '2026-06-30' WHERE year = 2025")
    conn.commit()
    return car


def test_a_recorded_provision_does_not_open_a_filed_return(db_conn):
    """The deposit's provision recorded, the accounts no longer move with the tax: the
    filed return still refuses the car's CO2 changed beneath it (review of #107)."""
    car = _filed_and_deposited(db_conn)
    with pytest.raises(ValidationError):
        update_vehicle(db_conn, car, co2_gkm=120)  # the accounts refuse it

    deposited = compute_fiscal_tax(db_conn, 2025).total_with_majoration
    save_filed_provision(db_conn, 2025, amount=deposited, basis="dépôt BNB de l'exercice 2025")
    db_conn.commit()
    codes = _codes(db_conn, 2025)

    with pytest.raises(ValidationError, match="ISoc return of 2025"):
        update_vehicle(db_conn, car, co2_gkm=120)

    assert _codes(db_conn, 2025) == codes
    assert integrity_check(db_conn, 2025)["is_clean"]


def test_a_provision_that_moves_a_filed_return_is_refused(db_conn):
    """Another provision than the one computed moves the filed result after tax and its
    add-back (1080, 1240): refused while the return is filed."""
    _filed_and_deposited(db_conn)
    computed = compute_fiscal_tax(db_conn, 2025).total_with_majoration

    with pytest.raises(ValidationError, match="ISoc return of 2025"):
        save_filed_provision(db_conn, 2025, amount=computed + 100, basis="dépôt BNB 2025")
    save_filed_provision(db_conn, 2025, amount=computed, basis="dépôt BNB 2025")  # no move


def test_filing_an_earlier_return_is_refused_when_a_later_filed_one_reads_it(db_conn):
    """2025 deposited only, 2026 filed before the rules, its disposal reading 2025 in its
    own form. Filing 2025 now, with the rules, would change how the filed 2026 return
    reads it: refused until 2026 is withdrawn."""
    car = _long_first_year(db_conn, 2024, 2025)
    _car_sold_in_2026(db_conn, car)
    _file(db_conn, 2025, bnb="2026-06-30")
    _file(db_conn, 2026, bnb="2027-06-30", biztax="2027-09-30T09:00:00+00:00")
    codes = _codes(db_conn, 2026)

    with pytest.raises(ValidationError, match="ISoc return of 2026"):
        mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX 2025")

    assert _codes(db_conn, 2026) == codes
    withdraw_biztax_filing(db_conn, 2026, "t")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX 2025")


def test_a_write_that_moves_no_filed_return_passes(db_conn):
    """The judge refuses what moves a filed return, nothing else: a car's description."""
    car = _filed_and_deposited(db_conn)

    update_vehicle(db_conn, car, description="Voiture Exemple (grise)")


def test_a_constitution_bound_that_moves_a_filed_return_is_refused(db_conn):
    """Code 1496 reads the bound: « Non » as filed. Moving the bound into the exercise would
    leave it blank, so the write is refused and rolls back, the bound as it was."""
    from komptine.biztax import load_constituted_before, save_constituted_before
    from tests.test_car_rate_long_first_year import _long_first_year

    _long_first_year(db_conn, 2024, 2025)
    save_constituted_before(db_conn, "2000-01-01", basis="KBO extract", username="t")
    db_conn.commit()
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    codes = _codes(db_conn, 2025)
    assert codes[("275.1.A", "1496")][2] == "Non"

    with pytest.raises(ValidationError, match="filed ISoc return of 2025: code 1496"):
        save_constituted_before(db_conn, "2025-06-01", basis="KBO extract", username="t")
    db_conn.rollback()
    assert load_constituted_before(db_conn) == "2000-01-01"
    assert _codes(db_conn, 2025) == codes


def test_a_bound_that_does_not_read_is_repaired_only_once_its_return_is_withdrawn(db_conn):
    """« 2000 » stored over a return filed with 1496 « Non »: no return reads, so the hold
    could not compare it, and the repair left 1496 blank. It is refused; withdrawn, the
    return is repaired and filed again, and reads as it was filed."""
    from komptine.biztax import load_constituted_before, save_constituted_before
    from tests.test_car_rate_long_first_year import _long_first_year

    _long_first_year(db_conn, 2024, 2025)
    save_constituted_before(db_conn, "2000-01-01", basis="KBO extract", username="t")
    db_conn.commit()
    _file(db_conn, 2025, bnb="2026-06-30", biztax="2026-09-30T09:00:00+00:00")
    filed = _codes(db_conn, 2025)
    db_conn.execute("UPDATE company_info SET value = '2000' WHERE key = 'constituted_before'")
    db_conn.commit()

    for value in ("2025-06-01", "2000-01-01"):
        with pytest.raises(ValidationError, match="filed ISoc return of 2025 cannot be read"):
            save_constituted_before(db_conn, value, basis="KBO extract", username="t")
        db_conn.rollback()

    withdraw_biztax_filing(db_conn, 2025, "t")
    db_conn.commit()
    save_constituted_before(db_conn, "2000-01-01", basis="KBO extract", username="t")
    mark_biztax_filed(db_conn, 2025, "t", reference="BIZTAX 2025 again")
    db_conn.commit()
    assert load_constituted_before(db_conn) == "2000-01-01"
    assert _codes(db_conn, 2025)[("275.1.A", "1496")] == filed[("275.1.A", "1496")]
