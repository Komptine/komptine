"""VAT that nobody claimed counts for its amount on 411, and is lost by what was bought."""

import datetime
from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.open_items import book_unpaid
from komptine.reports import trial_balance
from komptine.vat import (
    document_deduction_details,
    lost_vat_breakdown,
    post_vat_write_off,
    set_lost_vat_rate_override,
    vat_timebar_states,
)
from tests.test_vat_filing import _od, _paid
from tests.test_vat_write_off import EXPIRY, TODAY, _accounts, _doc, _unknown_doc

#: The invoices are of May 2021: the window is open here, closed at TODAY.
OPEN = datetime.date(2022, 1, 1)
OTHERS = {
    "240": "asset",
    "406": "asset",
    "440": "liability",
    "489": "liability",
    "550": "asset",
    "6130": "expense",
}


@pytest.fixture
def books(db_conn):
    _accounts(db_conn)
    for code, kind in OTHERS.items():
        add_account(db_conn, code, code, kind)
    return db_conn


def _invoice(conn):
    """1,000 + 210 VAT that no return claimed."""
    _unknown_doc(conn, "invoice", vat="210.00", allocate=False)


def _lost(conn):
    (document,) = lost_vat_breakdown(conn, today=TODAY)[EXPIRY].documents
    return document


@pytest.mark.parametrize("paid_by", ["bank", "director", "nobody"])
@pytest.mark.parametrize(
    "account, on_6403, on_6404",
    [
        ("613", "210.00", "0"),  # ordinary cost
        ("6145", "36.75", "36.75"),  # hire car: VAT 35 %, cost 50 % deductible
        ("6130", "0", "0"),  # restaurant: no VAT deductible
    ],
)
def test_the_write_off_follows_411(books, account, on_6403, on_6404, paid_by):
    _invoice(books)
    if paid_by == "bank":
        _paid(books, 1, "2021-05-12", account, "1210.00", "invoice")
    elif paid_by == "director":
        lines = [(account, "1210.00", "0"), ("489", "0", "1210.00")]
        _od(books, "2021-05-12", lines, "invoice", "1210.00")
    else:
        book_unpaid(books, 2021, username="t", accounts={"invoice": account})

    lost = Decimal(on_6403) + Decimal(on_6404)
    claimable = vat_timebar_states(books, today=OPEN).unresolved_in_window()
    assert [d.vat_amount for d in claimable] == ([lost] if lost else [])

    if lost:
        posted = post_vat_write_off(books, EXPIRY, username="t", basis="closed", today=TODAY)
        # BizTax gives the account its code: a car cost, not « other ».
        assert posted.breakdown[0]["accounts"] == [account]
    else:
        assert lost_vat_breakdown(books, today=TODAY) == {}

    rows = trial_balance(books, to_date="2024-12-31")
    balance = {r.account_code: r.closing_debit - r.closing_credit for r in rows}
    found = [balance.get(code, Decimal(0)) for code in ("411", "6403", "6404")]
    assert found == [Decimal(0), Decimal(on_6403), Decimal(on_6404)]


def test_a_payment_on_440_alone_does_not_say_what_was_bought(books):
    _invoice(books)
    _paid(books, 1, "2021-05-12", "440", "1210.00", "invoice")
    lost = _lost(books)
    assert (lost.deductible, lost.dna, lost.resolved) == (Decimal(0), Decimal("210.00"), False)


def test_a_deposit_follows_the_cost_it_was_paid_for(books):
    _invoice(books)
    _paid(books, 1, "2021-05-12", "406", "363.00", "invoice")
    _paid(books, 2, "2021-06-12", "6145", "847.00", "invoice")
    lost = _lost(books)
    # 63.00 on the deposit, 35 % of 147.00 on the car, all of it at the car's 50 %.
    assert lost.vat_amount == Decimal("114.45")
    assert (lost.accounts, lost.rate) == (("6145",), Decimal("0.5000"))


def test_an_asset_booked_unpaid_keeps_its_nature_when_it_is_paid(books):
    _invoice(books)
    _od(
        books,
        "2021-05-12",
        [("240", "1210.00", "0"), ("440", "0", "1210.00")],
        "invoice",
        "1210.00",
    )
    _paid(books, 1, "2021-07-12", "440", "1210.00", "invoice")
    lost = _lost(books)
    assert (lost.accounts, lost.deductible) == (("240",), Decimal("210.00"))


def test_an_invoice_half_paid_loses_half_its_vat(books):
    _invoice(books)
    _paid(books, 1, "2021-05-12", "613", "605.00", "invoice")
    assert _lost(books).vat_amount == Decimal("105.00")


def test_a_deduction_made_out_of_time_stays_in_sight(books):
    """The accountant deducted a restaurant's VAT, in a return filed after the deadline."""
    _doc(books, "restaurant", vat="210.00")
    _paid(books, 1, "2021-05-12", "6130", "1210.00", "restaurant")
    books.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2021, 2, '2025-02-01', '{\"59\": \"210.00\"}')"
    )
    (late,) = vat_timebar_states(books, today=TODAY).at_risk()
    assert late.vat_amount == Decimal("210.00")


def test_the_invoice_still_shows_what_the_accountant_booked(books):
    """Nothing to claim on a restaurant: it leaves the report, not its own page."""
    _doc(books, "restaurant", vat="210.00")
    books.execute("UPDATE accountant_journal_bookings SET deducted_vat = '0'")
    _paid(books, 1, "2021-05-12", "6130", "1210.00", "restaurant")
    assert vat_timebar_states(books, today=OPEN).documents == []
    details = document_deduction_details(books, ["restaurant"], today=OPEN)
    assert details["restaurant"]["doc"].state == "E"


def test_a_whole_ledger_and_one_invoice_read_the_same_vat(books):
    ids = [f"invoice-{n}" for n in range(150)]  # more than one batch of entries
    for tx, doc_id in enumerate(ids, 1):
        _unknown_doc(books, doc_id, vat="210.00", allocate=False)
        _paid(books, tx, "2021-05-12", "6145", "1210.00", doc_id)
    report = {d.document_id: d for d in vat_timebar_states(books, today=OPEN).documents}
    assert {d.vat_amount for d in report.values()} == {Decimal("73.50")}
    assert set(report) == set(ids)
    details = document_deduction_details(books, ids[:1], today=OPEN)
    assert details[ids[0]]["doc"] == report[ids[0]]


def _booked(conn, doc_id, doc_type, lines, paid_by, tx=1):
    """A document and its entry: ``lines`` = [(account, base, VAT)] as the document states
    them, each account booked on the side its amount says."""
    base = sum(Decimal(b) for _, b, _ in lines)
    vat = sum(Decimal(v) for _, _, v in lines)
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES (?, ?, ?, 'Acme', ?, '2021-05-10', ?, ?, ?, 'f.pdf')",
        (doc_id, "ch-" + doc_id, doc_type, "N-" + doc_id, str(base), str(vat), str(base + vat)),
    )
    for _, line_base, line_vat in lines:
        conn.execute(
            "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
            "vat_grid_code) VALUES (?, '0.21', ?, ?, '82')",
            (doc_id, line_base, line_vat),
        )
    # A credit note's positive line is credited, its negative line charged.
    sign = -1 if doc_type == "credit_note_purchase_reversal" else 1
    booked = [(account, sign * (Decimal(b) + Decimal(v))) for account, b, v in lines]
    net = sum(amount for _, amount in booked)
    legs = [(a, str(max(x, 0)), str(max(-x, 0))) for a, x in booked]
    if paid_by == "bank":
        conn.execute(
            "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount,"
            " counterparty_name, bank_ref, import_batch, account_code)"
            " VALUES (?, 'BE00', '2021-05-12', '2021-05-12', ?, 'X', ?, 'b', '550')",
            (tx, str(-net), f"R{tx}"),
        )
        legs.append(("550", str(max(-net, 0)), str(max(net, 0))))
        entry = _entry(conn, "FIN", legs, bank_transaction_id=tx)
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount,"
            " journal_entry_id) VALUES (?, ?, ?, ?)",
            (tx, doc_id, str(abs(net)), entry),
        )
    else:
        legs.append(("489", str(max(-net, 0)), str(max(net, 0))))
        _od(conn, "2021-05-12", legs, doc_id, str(abs(net)))


def _entry(conn, journal, legs, **kwargs):
    from komptine.journal import JournalEntryLine, create_journal_entry

    lines = [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in legs]
    return create_journal_entry(conn, "2021-05-12", journal, "pay", lines, **kwargs)


def _mixed_credit_note(conn, paid_by):
    """Credits 200 + 42 of a hire car, charges 100 + 21 of an ordinary cost.

    411 holds 21.00 on 613 and 35 % of −42.00 on 6145: 6.30 in all.
    """
    lines = [("6145", "200.00", "42.00"), ("613", "-100.00", "-21.00")]
    _booked(conn, "mixed", "credit_note_purchase_reversal", lines, paid_by)


@pytest.mark.parametrize("paid_by", ["bank", "director"])
def test_a_charge_and_a_reversal_keep_their_signs(books, paid_by):
    """By account, 21.00 is deductible and −14.70 × 50 %: 13.65 on 6403, −7.35 on 6404.

    A blend of the two accounts' weights would post 5.00 and 1.30. A part of the other
    sign is not posted: the document waits for a rate decision, DNA as a precaution.
    """
    _mixed_credit_note(books, paid_by)
    lost = _lost(books)
    assert lost.vat_amount == Decimal("6.30")
    assert (lost.resolved, lost.deductible, lost.dna) == (False, Decimal(0), Decimal("6.30"))
    # What the books say stays in sight, for the decision and for BizTax.
    assert lost.accounts == ("613", "6145")

    posted = post_vat_write_off(books, EXPIRY, username="t", basis="closed", today=TODAY)
    assert (posted.deductible_amount, posted.dna_amount) == (Decimal(0), Decimal("6.30"))
    assert posted.breakdown[0]["resolved"] is False


def test_a_rate_decision_settles_a_charge_and_a_reversal(books):
    _mixed_credit_note(books, "bank")
    set_lost_vat_rate_override(
        books, "mixed", rate="1", username="t", basis="the credit on the hire car outweighs"
    )
    lost = _lost(books)
    assert (lost.resolved, lost.deductible, lost.dna) == (True, Decimal("6.30"), Decimal(0))
    posted = post_vat_write_off(books, EXPIRY, username="t", basis="closed", today=TODAY)
    assert (posted.deductible_amount, posted.dna_amount) == (Decimal("6.30"), Decimal(0))


@pytest.mark.parametrize("paid_by", ["bank", "director"])
def test_two_charges_post_by_account(books, paid_by):
    """21.00 on 613 and 14.70 on 6145: 21.00 + 7.35 deductible, 7.35 not."""
    lines = [("613", "100.00", "21.00"), ("6145", "200.00", "42.00")]
    _booked(books, "two", "purchase_invoice", lines, paid_by)
    lost = _lost(books)
    assert (lost.resolved, lost.deductible, lost.dna) == (True, Decimal("28.35"), Decimal("7.35"))
    posted = post_vat_write_off(books, EXPIRY, username="t", basis="closed", today=TODAY)
    assert (posted.amount, posted.deductible_amount, posted.dna_amount) == (
        Decimal("35.70"),
        Decimal("28.35"),
        Decimal("7.35"),
    )


def test_a_credit_note_nets_at_its_own_rate(books):
    """An invoice of a hire car and its credit note: 73.50 − 14.70, half of it deductible."""
    _booked(books, "car", "purchase_invoice", [("6145", "1000.00", "210.00")], "bank")
    lines = [("6145", "200.00", "42.00")]
    _booked(books, "refund", "credit_note_purchase_reversal", lines, "bank", tx=2)
    pool = lost_vat_breakdown(books, today=TODAY)[EXPIRY]
    splits = {d.document_id: (d.resolved, d.deductible, d.dna) for d in pool.documents}
    assert splits == {
        "car": (True, Decimal("36.75"), Decimal("36.75")),
        "refund": (True, Decimal("-7.35"), Decimal("-7.35")),
    }
    posted = post_vat_write_off(books, EXPIRY, username="t", basis="closed", today=TODAY)
    assert (posted.deductible_amount, posted.dna_amount) == (Decimal("29.40"), Decimal("29.40"))
