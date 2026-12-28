"""VAT already expensed under a dated purchase decision cannot be lost a second time."""

import datetime
from decimal import Decimal

import pytest

from komptine.accounts import add_account, set_vat_deductibility
from komptine.vat import (
    document_deduction_details,
    lost_vat_breakdown,
    post_vat_write_off,
    vat_timebar_states,
)
from tests.test_vat_filing import _od, _paid
from tests.test_vat_write_off import EXPIRY, TODAY, _accounts, _doc, _unknown_doc


def _decision(conn, rate):
    set_vat_deductibility(
        conn,
        "613",
        Decimal(rate),
        effective_from="2021-05-10",
        basis="Business share of the service",
        username="tester",
    )


def test_unclaimed_and_expired_vat_follow_the_amount_on_411(db_conn):
    _accounts(db_conn)
    add_account(db_conn, "550", "Bank", "asset")
    _unknown_doc(db_conn, "before", vat="210.00", date="2021-05-09", allocate=False)
    _unknown_doc(db_conn, "mixed", vat="210.00", allocate=False)
    _paid(db_conn, 1, "2021-05-12", "613", "1210.00", "before")
    _paid(db_conn, 2, "2021-05-12", "613", "1210.00", "mixed")
    _decision(db_conn, "0.5")

    report = vat_timebar_states(db_conn, today=datetime.date(2022, 1, 1))
    assert {d.document_id: d.vat_amount for d in report.unresolved_in_window()} == {
        "before": Decimal("210.00"),
        "mixed": Decimal("105.00"),
    }
    posted = post_vat_write_off(
        db_conn, EXPIRY, username="tester", basis="Expired without a return", today=TODAY
    )
    assert posted.amount == Decimal("315.00")
    assert posted.deductible_amount == posted.amount
    assert posted.dna_amount == Decimal("0")


def test_no_vat_to_write_off_when_the_service_was_booked_gross(db_conn):
    _accounts(db_conn)
    add_account(db_conn, "550", "Bank", "asset")
    _unknown_doc(db_conn, "private", vat="210.00", allocate=False)
    _paid(db_conn, 1, "2021-05-12", "613", "1210.00", "private")
    _decision(db_conn, "0")
    assert lost_vat_breakdown(db_conn, today=TODAY) == {}
    with pytest.raises(ValueError, match="No lost VAT"):
        post_vat_write_off(db_conn, EXPIRY, username="tester", basis="Expired", today=TODAY)
    _unknown_doc(db_conn, "unrelated", vat="210.00", date="2021-01-01", allocate=False)
    details = document_deduction_details(db_conn, ["private", "unrelated"], today=TODAY)
    assert set(details) == {"unrelated"}


def test_split_write_off_follows_each_accounts_recoverable_vat(db_conn):
    _accounts(db_conn)
    _doc(db_conn, "split", vat="210.00", date="2021-05-09")
    _od(
        db_conn,
        "2021-05-10",
        [("613", "726.00", "0"), ("6145", "484.00", "0"), ("5500", "0", "1210.00")],
        "split",
        "1210.00",
    )
    _decision(db_conn, "0.5")
    # 60% of the VAT at half recovery, 40% at 35%. Only the latter has a 50% income cap.
    pool = lost_vat_breakdown(db_conn, today=TODAY)[EXPIRY]
    assert pool.total == Decimal("63.00") + Decimal("29.40")
    assert pool.deductible_total == Decimal("77.70")
    assert pool.dna_total == Decimal("14.70")
