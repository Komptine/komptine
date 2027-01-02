"""An accrual on a payment whose invoice is dated on the other side of the year end.

The bank entry is gross and dated on the payment; the VAT comes off at read time, at the
date of the invoice. An invoice of December paid in January leaves its gross amount in
January and its VAT, as a negative cost, in December: the accrual moves both, so that each
year holds its own share of the net amount (art. 3:11 AR 29/04/2019).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account, set_vat_deductibility
from komptine.exceptions import KomptineError
from komptine.exercise import load_closing
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.reports import profit_and_loss
from komptine.year_close import (
    accrual_drift_audit,
    create_accrual,
    delete_accrual,
    preview_accrual,
)

D = Decimal
WHO = {"username": "agent", "reason": "the period the invoice covers"}


@pytest.fixture
def books(db_conn):
    for code, kind in (
        ("411", "asset"),
        ("451", "liability"),
        ("490", "asset"),
        ("491", "asset"),
        ("492", "liability"),
        ("493", "liability"),
        ("5500", "asset"),
        ("613", "expense"),
        ("6145", "expense"),
        ("6560", "expense"),
        ("700", "income"),
    ):
        add_account(db_conn, code, code, kind)
    db_conn.commit()
    return db_conn


def _invoice(conn, doc_id, day, *, kind="purchase_invoice", net="1000.00", grid=None) -> D:
    """An invoice at 21 %, or one under the reverse charge (grid 87). Returns its gross amount."""
    vat = D("0.00") if grid == "87" else (D(net) * D("0.21")).quantize(D("0.01"))
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file) VALUES (?, ?, ?, 'Alpha NV', ?, ?, ?, ?, ?, 'f.pdf')",
        (doc_id, f"hash-{doc_id}", kind, doc_id, day, net, str(vat), str(D(net) + vat)),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, ?, ?, ?, ?)",
        (
            doc_id,
            "0" if grid else "0.21",
            net,
            str(vat),
            grid or ("03" if "sale" in kind else "82"),
        ),
    )
    return D(net) + vat


def _payment(conn, day, *lines: tuple[str, str]) -> int:
    """A movement booked on ``lines`` (account, amount; a cost positive), against the bank."""
    amount = -sum(D(value) for _, value in lines)
    tx_id = conn.execute(
        "INSERT INTO bank_transactions (bank_account, currency, tx_date, booking_date, amount, "
        "counterparty_name, account_code, import_batch) "
        "VALUES ('BE-TEST', 'EUR', ?, ?, ?, 'Alpha NV', '5500', 'batch')",
        (day, day, str(amount)),
    ).lastrowid
    entry = [
        JournalEntryLine(code, max(D(value), D(0)), max(-D(value), D(0)))
        for code, value in (*lines, ("5500", str(amount)))
    ]
    create_journal_entry(conn, day, "FIN", "Alpha NV", entry, bank_transaction_id=tx_id)
    return tx_id


def _match(conn, tx_id, doc_id, amount) -> None:
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount, "
        "journal_entry_id) SELECT ?, ?, ?, id FROM journal_entries WHERE bank_transaction_id = ?",
        (tx_id, doc_id, str(abs(amount)), tx_id),
    )
    conn.commit()


def _costs(conn, *years) -> list[D]:
    """What each year's result holds: a cost positive, an income negative."""
    closing = load_closing(conn)
    return [-profit_and_loss(conn, *closing.bounds(y)).result_before_tax for y in years]


def _paid_invoice(conn, invoiced, paid, *, account="613", kind="purchase_invoice", grid=None):
    gross = _invoice(conn, "doc", invoiced, kind=kind, grid=grid)
    received = kind in ("sale_invoice", "credit_note_purchase_reversal")
    tx_id = _payment(conn, paid, (account, str(-gross if received else gross)))
    _match(conn, tx_id, "doc", gross)
    return tx_id


DECEMBER, JANUARY = ("2024-12-17", "2025-01-10"), ("2025-01-05", "2024-12-20")


@pytest.mark.parametrize(
    ("dates", "how", "direction", "percentage", "moved", "account_49", "costs"),
    [
        pytest.param(DECEMBER, {}, "backward", 100, "1210", "492", (1000, 0), id="december"),
        pytest.param(DECEMBER, {}, "backward", 50, "710", "492", (500, 500), id="december-half"),
        pytest.param(JANUARY, {}, "forward", 100, "1210", "490", (0, 1000), id="prepaid"),
        pytest.param(JANUARY, {}, "forward", 40, "610", "490", (600, 400), id="prepaid-part"),
        pytest.param(
            DECEMBER,
            {"kind": "sale_invoice", "account": "700"},
            *("backward", 50, "710", "491", (-500, -500)),
            id="sale",
        ),
        pytest.param(
            DECEMBER,
            {"kind": "credit_note_purchase_reversal"},
            *("backward", 50, "710", "491", (-500, -500)),
            id="credit-note",
        ),
        # Of 210 VAT, 73.50 is recoverable on 6145: the rest is part of the cost.
        pytest.param(
            DECEMBER,
            {"account": "6145"},
            *("backward", 50, "641.75", "492", ("568.25", "568.25")),
            id="limited-vat",
        ),
        # No VAT to recover from the supplier: nothing was taken off in December.
        pytest.param(
            DECEMBER,
            {"grid": "87"},
            *("backward", 50, "500", "492", (500, 500)),
            id="reverse-charge",
        ),
        # Invoice and payment in one year: its VAT came off there.
        pytest.param(
            ("2025-01-05", "2025-01-10"),
            *({}, "backward", 50, "500", "492", (500, 500)),
            id="one-year",
        ),
    ],
)
def test_each_year_holds_its_share(
    books, dates, how, direction, percentage, moved, account_49, costs
):
    tx_id = _paid_invoice(books, *dates, **how)
    preview = preview_accrual(books, tx_id, direction, D(percentage))

    accrual = create_accrual(books, tx_id, direction, D(percentage), **WHO)

    assert D(accrual["amount"]) == D(moved) == D(preview["deferred_amount"])
    assert accrual["accrual_account"] == account_49 == preview["accrual_account"]
    assert _costs(books, 2024, 2025) == [D(c) for c in costs]
    assert accrual_drift_audit(books, 2024) == accrual_drift_audit(books, 2025) == []


@pytest.mark.parametrize(
    ("direction", "paid", "other_year", "payment_year"),
    [
        ("backward", "2025-01-10", "2024-12-31", "2025-01-01"),
        ("forward", "2024-12-20", "2025-01-01", "2024-12-31"),
    ],
)
def test_the_last_and_the_first_day_of_a_year(books, direction, paid, other_year, payment_year):
    """The VAT moves along from the first day on the other side of the year end."""
    for doc_id, invoiced, moved in (("a", other_year, "1210"), ("b", payment_year, "1000")):
        gross = _invoice(books, doc_id, invoiced)
        tx_id = _payment(books, paid, ("613", str(gross)))
        _match(books, tx_id, doc_id, gross)
        assert D(preview_accrual(books, tx_id, direction, D("100"))["deferred_amount"]) == D(moved)


def test_an_account_moves_its_own_vat_only(books):
    """One payment of one invoice of December, booked for three quarters on 613."""
    gross = _invoice(books, "doc", DECEMBER[0])
    tx_id = _payment(books, DECEMBER[1], ("613", "907.50"), ("6560", "302.50"))
    _match(books, tx_id, "doc", gross)

    accrual = create_accrual(books, tx_id, "backward", D("50"), "613", **WHO)

    assert D(accrual["amount"]) == D("375") + D("157.50")
    # December keeps the VAT of the line that stays in January.
    assert _costs(books, 2024, 2025) == [D("375") - D("52.50"), D("375") + D("302.50")]


def test_each_account_of_the_payment_takes_its_own_accrual(books):
    """The same invoice, three quarters on 613 and a quarter on 6560, all of it December's:
    accrued on 613 alone, the quarter on 6560 stays in January, and the drift audit names
    it until 6560 is accrued too. Each moves its own lines: nothing moves twice."""
    gross = _invoice(books, "doc", DECEMBER[0])
    tx_id = _payment(books, DECEMBER[1], ("613", "907.50"), ("6560", "302.50"))
    _match(books, tx_id, "doc", gross)
    first = create_accrual(books, tx_id, "backward", D("100"), "613", **WHO)

    (drift,) = accrual_drift_audit(books, 2024)
    assert (drift["id"], drift["expected_amount"]) == (first["id"], None)
    assert "302.50 of it stays in the next exercise on 6560" in drift["error"]
    with pytest.raises(KomptineError, match="already exists"):
        create_accrual(books, tx_id, "backward", D("50"), "613", **WHO)

    second = create_accrual(books, tx_id, "backward", D("100"), "6560", **WHO)

    assert (D(first["amount"]), D(second["amount"])) == (D("907.50"), D("302.50"))
    assert _costs(books, 2024, 2025) == [D("1000"), D("0")]
    assert accrual_drift_audit(books, 2024) == accrual_drift_audit(books, 2025) == []


def test_the_preview_names_the_vat_of_the_other_year(books):
    tx_id = _paid_invoice(books, *DECEMBER)

    preview = preview_accrual(books, tx_id, "backward", D("50"))

    amounts = ("net_base", "vat_other_year", "deferred_amount")
    assert [preview[key] for key in amounts] == ["1000.00", "210.00", "710.00"]
    # The same signs for an income: 210 more on top of half of 1,000.
    gross = _invoice(books, "sale", DECEMBER[0], kind="sale_invoice")
    received = _payment(books, DECEMBER[1], ("700", str(-gross)))
    _match(books, received, "sale", gross)
    income = preview_accrual(books, received, "backward", D("50"))
    assert [income[key] for key in amounts] == ["1000.00", "210.00", "710.00"]
    # Carried into the year after, the VAT of the year before stays where it came off.
    preview = preview_accrual(books, tx_id, "forward", D("50"))
    assert [preview[key] for key in amounts] == ["1000.00", "0.00", "500.00"]


def test_one_payment_of_two_invoices_moves_the_vat_of_the_december_one(books):
    gross = _invoice(books, "december", "2024-12-17")
    _invoice(books, "january", "2025-01-05")
    tx_id = _payment(books, "2025-01-10", ("613", str(2 * gross)))
    _match(books, tx_id, "december", gross)
    _match(books, tx_id, "january", gross)

    accrual = create_accrual(books, tx_id, "backward", D("50"), **WHO)

    assert D(accrual["amount"]) == D("1210")
    assert _costs(books, 2024, 2025) == [D("1000"), D("1000")]


def test_a_payment_spread_over_three_years_moves_the_vat_once(books):
    tx_id = _paid_invoice(books, *DECEMBER)

    back = create_accrual(books, tx_id, "backward", D("30"), **WHO)
    forward = create_accrual(books, tx_id, "forward", D("20"), **WHO)

    assert (D(back["amount"]), D(forward["amount"])) == (D("510"), D("200"))
    assert _costs(books, 2024, 2025, 2026) == [D("300"), D("500"), D("200")]


def test_the_closing_date_of_the_company_decides(books):
    """Closing on 30 June: an invoice of June paid in July, both in one calendar year."""
    books.execute("INSERT INTO company_info (key, value) VALUES ('financial_year_end', '06-30')")
    tx_id = _paid_invoice(books, "2024-06-17", "2024-07-10")

    accrual = create_accrual(books, tx_id, "backward", D("100"), **WHO)

    assert D(accrual["amount"]) == D("1210")
    assert _costs(books, 2024, 2025) == [D("1000"), D("0")]


def test_the_vat_of_a_long_first_exercise_moves_with_it(books):
    """An invoice of 2024, paid in 2026, in a first exercise of 2024 and 2025."""
    books.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
    )
    tx_id = _paid_invoice(books, "2024-11-17", "2026-01-10")

    accrual = create_accrual(books, tx_id, "backward", D("100"), **WHO)

    assert D(accrual["amount"]) == D("1210")
    assert sum(_costs(books, 2024, 2025)) == D("1000")
    assert _costs(books, 2026) == [D("0")]


def test_the_fee_of_a_payout_is_a_cost_though_money_comes_in(books):
    tx_id = _payment(books, "2025-01-10", ("6560", "3.00"), ("700", "-100.00"))

    accrual = create_accrual(books, tx_id, "backward", D("100"), "6560", **WHO)

    assert accrual["accrual_account"] == "492"
    assert _costs(books, 2024, 2025) == [D("3"), D("-100")]


@pytest.mark.parametrize(
    ("percentage", "moved", "account_49", "costs"),
    [("100", "1000", "492", ("1105", "0")), ("5", "49.75", "491", ("55.25", "1049.75"))],
)
def test_vat_lost_under_the_reverse_charge_is_a_cost_of_december(
    books, percentage, moved, account_49, costs
):
    """Half of the 210 VAT is lost: 105 more cost, which December holds already. Beyond
    its share, it moves the other way."""
    set_vat_deductibility(
        books, "613", D("0.5"), effective_from="2024-01-01", basis="mixed use", username="agent"
    )
    tx_id = _paid_invoice(books, *DECEMBER, grid="87")
    assert _costs(books, 2024, 2025) == [D("105"), D("1000")]
    assert preview_accrual(books, tx_id, "backward", D("100"))["vat_other_year"] == "-105.00"

    accrual = create_accrual(books, tx_id, "backward", D(percentage), **WHO)

    assert (D(accrual["amount"]), accrual["accrual_account"]) == (D(moved), account_49)
    assert _costs(books, 2024, 2025) == [D(c) for c in costs]
    assert accrual_drift_audit(books, 2024) == []


def test_an_account_the_payment_is_not_booked_on_has_nothing_to_move(books):
    tx_id = _paid_invoice(books, *DECEMBER)

    for make in (
        lambda: preview_accrual(books, tx_id, "backward", D("100"), "6560"),
        lambda: create_accrual(books, tx_id, "backward", D("100"), "6560", **WHO),
    ):
        with pytest.raises(KomptineError, match="leaves nothing on 6560 to move"):
            make()
    assert books.execute("SELECT COUNT(*) FROM accruals").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The drift audit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("invoiced", "expected"), [("2024-12-17", None), ("2025-01-05", "1000.00")]
)
def test_the_invoice_matched_after_the_accrual(books, invoiced, expected):
    """Accrued without its invoice, the payment moved its gross amount. That is right for an
    invoice of December; the VAT of one of January came off in the year of the payment."""
    tx_id = _payment(books, "2025-01-10", ("613", "1210.00"))
    create_accrual(books, tx_id, "backward", D("100"), **WHO)

    _match(books, tx_id, "doc", _invoice(books, "doc", invoiced))

    drift = [(d["stored_amount"], d["expected_amount"]) for d in accrual_drift_audit(books, 2024)]
    assert drift == ([] if expected is None else [("1210.00", expected)])


def test_an_accrual_on_the_wrong_side_is_reported(books):
    """The fee of a payout used to move as an income, because money comes in."""
    tx_id = _payment(books, "2025-01-10", ("6560", "3.00"), ("700", "-100.00"))
    create_accrual(books, tx_id, "backward", D("100"), "6560", **WHO)
    books.execute("UPDATE accruals SET accrual_account = '491'")

    (drift,) = accrual_drift_audit(books, 2025)
    assert (drift["stored_amount"], drift["expected_amount"]) == ("3.00", "-3.00")


def _accrued_without_its_vat(conn, dates=DECEMBER, direction="backward") -> tuple[int, int]:
    """A payment and its accrual, as made when only the share of the net amount moved."""
    tx_id = _paid_invoice(conn, *dates)
    accrual = create_accrual(conn, tx_id, direction, D("100"), **WHO)
    conn.execute("UPDATE accruals SET amount = '1000.00' WHERE id = ?", (accrual["id"],))
    for side in ("debit", "credit"):
        conn.execute(
            f"UPDATE journal_entry_lines SET {side} = '1000.00' "
            f"WHERE {side} = '1210.00' AND entry_id IN (?, ?)",
            (accrual["entry_id_source"], accrual["entry_id_target"]),
        )
    conn.commit()
    return tx_id, accrual["id"]


def _close(conn, year) -> None:
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2025-02-01T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )
    conn.commit()


def test_an_accrual_without_the_vat_of_the_other_year_is_reported_until_made_again(books):
    tx_id, accrual_id = _accrued_without_its_vat(books)
    assert _costs(books, 2024, 2025) == [D("790"), D("210")]

    for year in (2024, 2025):
        (drift,) = accrual_drift_audit(books, year)
        assert (drift["stored_amount"], drift["expected_amount"]) == ("1000.00", "1210.00")

    delete_accrual(books, accrual_id, **WHO)
    create_accrual(books, tx_id, "backward", D("100"), **WHO)
    assert accrual_drift_audit(books, 2024) == []
    assert _costs(books, 2024, 2025) == [D("1000"), D("0")]


@pytest.mark.parametrize(("dates", "direction"), [(DECEMBER, "backward"), (JANUARY, "forward")])
def test_a_filed_year_keeps_the_accrual_it_was_filed_with(books, dates, direction):
    """Filed, the year cannot move any more: the open year beside it must still close. Closed
    but not filed, it can be reopened, so the accrual stays reported."""
    _, accrual_id = _accrued_without_its_vat(books, dates, direction)
    _close(books, 2024)
    assert len(accrual_drift_audit(books, 2025)) == 1

    books.execute("INSERT INTO annual_filings (year, bnb_filed_at) VALUES (2024, '2025-07-01')")
    assert accrual_drift_audit(books, 2024) == accrual_drift_audit(books, 2025) == []

    # Only the amount of the former rule passes, not any amount.
    books.execute("UPDATE accruals SET amount = '900.00' WHERE id = ?", (accrual_id,))
    assert len(accrual_drift_audit(books, 2025)) == 1
