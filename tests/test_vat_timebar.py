"""Tests for the input-VAT deduction time-bar classifier (art. 4 AR n°3)."""

import datetime
import json
import sqlite3
from decimal import Decimal

import pytest

from komptine.vat import (
    TIMEBAR_STATES,
    deduction_deadline,
    submission_is_filed,
    vat_timebar_states,
    window_status,
)

TODAY = datetime.date(2026, 7, 26)


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE documents (id TEXT PRIMARY KEY, document_date TEXT, "
        "document_type TEXT, supplier_or_customer TEXT, document_number TEXT, "
        "is_void INTEGER DEFAULT 0, "
        "duplicate_of TEXT, not_invoice_or_assimilated INTEGER DEFAULT 0, "
        "entity_id INTEGER)"
    )
    conn.execute(
        "CREATE TABLE document_vat_lines (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "document_id TEXT, vat_rate TEXT, base_amount TEXT, vat_amount TEXT, vat_grid_code TEXT)"
    )
    conn.execute(
        "CREATE TABLE vat_submissions (id INTEGER PRIMARY KEY AUTOINCREMENT, period_type TEXT, "
        "year INTEGER, period INTEGER, submission_date TEXT, grid_data TEXT)"
    )
    conn.execute(
        "CREATE TABLE accountant_journal_bookings (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "source TEXT, year INTEGER, quarter INTEGER, period TEXT, booking_no TEXT, "
        "document_number TEXT, deducted_vat TEXT, matched_document_id TEXT, match_method TEXT)"
    )
    conn.execute(
        "CREATE TABLE allocations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "bank_transaction_id INTEGER, document_id TEXT, allocated_amount TEXT)"
    )
    conn.execute(
        "CREATE TABLE entry_document_links (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "entry_id INTEGER, document_id TEXT, allocated_amount TEXT)"
    )
    conn.execute("CREATE TABLE journal_entries (id INTEGER, bank_transaction_id INTEGER)")
    return conn


def _doc(
    conn,
    doc_id,
    date,
    *,
    deducted=None,
    period=None,
    vat="100.00",
    grid="82",
    allocated=True,
    entity_id=None,
    **kw,
):
    conn.execute(
        "INSERT INTO documents (id, document_date, supplier_or_customer, document_number, "
        "is_void, duplicate_of, not_invoice_or_assimilated, "
        "entity_id) VALUES (?, ?, 'Acme', 'INV-1', ?, ?, ?, ?)",
        (
            doc_id,
            date,
            kw.get("is_void", 0),
            kw.get("duplicate_of"),
            kw.get("not_invoice", 0),
            entity_id,
        ),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_amount, base_amount, vat_grid_code) "
        "VALUES (?, ?, '1000.00', ?)",
        (doc_id, vat, grid),
    )
    if deducted is not None:
        # The deduction fact lives in the accountants' journal archive, not on
        # the document — the report derives it from here.
        year = int((period or "2024-Q1")[:4])
        conn.execute(
            "INSERT INTO accountant_journal_bookings (source, year, quarter, period, "
            "booking_no, document_number, deducted_vat, matched_document_id, match_method) "
            "VALUES ('accountant_journal', ?, 1, ?, ?, 'INV-1', ?, ?, 'document_number')",
            (year, period, f"bk-{doc_id[:6]}", "100.00" if deducted else "0", doc_id),
        )
    if allocated:
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (1, ?, '1100.00')",
            (doc_id,),
        )


def _submission(conn, year, period, filed, grid59="100.00"):
    # As komptine stores them: a filed quarter carries its accusé grids, a
    # never-filed quarter is the explicit empty-'{}' marker row.
    grid_data = json.dumps({"59": grid59}) if filed else "{}"
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', ?, ?, ?, ?)",
        (year, period, filed, grid_data),
    )


def _state(conn, doc_id):
    report = vat_timebar_states(conn, today=TODAY)
    return next(d.state for d in report.documents if d.document_id == doc_id)


def test_deadline_is_end_of_third_year_after_chargeability():
    assert deduction_deadline(2022) == "2025-12-31"
    assert deduction_deadline(2023) == "2026-12-31"


@pytest.mark.parametrize(
    ("deadline", "expected"),
    [
        ("2028-12-31", "open"),
        ("2026-12-31", "closing_soon"),  # 158 days out — within the 1-year warning
        ("2026-08-01", "closing_soon"),
        ("2025-12-31", "expired"),
    ],
)
def test_window_status(deadline, expected):
    assert window_status(deadline, TODAY)[1] == expected


def test_state_a_deducted_on_a_return_filed_in_time():
    conn = _conn()
    _submission(conn, 2023, 4, "2024-01-19")
    _doc(conn, "a" * 32, "2021-04-25", deducted=1, period="2023-Q4")
    assert _state(conn, "a" * 32) == "A"  # deadline 2024-12-31, filed 2024-01-19


def test_state_b_deducted_on_a_return_filed_after_the_deadline():
    """Invoices deducted on a return filed after their deadline."""
    conn = _conn()
    _submission(conn, 2023, 4, "2024-01-19")
    _doc(conn, "b" * 32, "2020-06-08", deducted=1, period="2023-Q4")
    assert _state(conn, "b" * 32) == "B"  # deadline was 2023-12-31


def test_state_c_never_submitted_window_open():
    conn = _conn()
    _submission(conn, 2023, 1, "")  # explicit "no filing found"
    _doc(conn, "c" * 32, "2023-02-01", deducted=1, period="2023-Q1")
    assert _state(conn, "c" * 32) == "C"  # deadline 2026-12-31, still open


def test_state_d_never_submitted_window_closed():
    conn = _conn()
    _submission(conn, 2022, 3, "")
    _doc(conn, "d" * 32, "2022-08-01", deducted=1, period="2022-Q3")
    assert _state(conn, "d" * 32) == "D"  # deadline 2025-12-31, passed


def test_state_e_booked_as_non_deductible():
    conn = _conn()
    _doc(conn, "e" * 32, "2019-04-25", deducted=0, period="2021-Q4")
    assert _state(conn, "e" * 32) == "E"


def test_state_unknown_when_no_journal_fact():
    conn = _conn()
    _doc(conn, "f" * 32, "2024-01-01", deducted=None)
    assert _state(conn, "f" * 32) == "UNKNOWN"


def test_late_booking_alone_does_not_extend_the_window():
    """Same invoice, same late period — validity turns on the filing date only."""
    conn = _conn()
    _submission(conn, 2021, 4, "2023-03-01")  # filed after the 2019 invoice's deadline
    _doc(conn, "g" * 32, "2019-04-25", deducted=1, period="2021-Q4")
    assert _state(conn, "g" * 32) == "B"


def test_sale_side_vat_is_not_classified():
    conn = _conn()
    _doc(conn, "h" * 32, "2024-01-01", deducted=None, grid="03")
    assert vat_timebar_states(conn, today=TODAY).documents == []


def test_void_and_non_invoice_documents_are_excluded():
    conn = _conn()
    _doc(conn, "i" * 32, "2024-01-01", is_void=1)
    _doc(conn, "k" * 32, "2024-01-01", not_invoice=1)
    assert vat_timebar_states(conn, today=TODAY).documents == []


def test_one_row_per_pièce_the_original_when_nothing_is_allocated():
    conn = _conn()
    _doc(conn, "o" * 32, "2024-01-01", allocated=False)
    _doc(conn, "c" * 32, "2024-01-01", allocated=False, duplicate_of="o" * 32)
    assert [d.document_id for d in vat_timebar_states(conn, today=TODAY).documents] == ["o" * 32]


def test_the_canonical_copy_is_the_one_matched_to_the_bank():
    """The original is not necessarily the copy the bank paid.

    When it isn't, picking the original would hide the pièce completely: it carries no
    allocation, and the allocated copy would be filtered out as a duplicate.
    """
    conn = _conn()
    _doc(conn, "o" * 32, "2024-01-01", allocated=False)
    _doc(conn, "p" * 32, "2024-01-01", allocated=True, duplicate_of="o" * 32)

    docs = vat_timebar_states(conn, today=TODAY).documents

    assert [d.document_id for d in docs] == ["p" * 32]
    assert docs[0].allocated is True


def test_a_welded_chain_keeps_every_separately_paid_copy():
    """Chains bundle distinct invoices, each with its own payment.

    A chain carrying several allocated copies is welded — e.g. one supplier's
    chain holding several annual invoices. Keeping only one would lose VAT; two
    copies of a genuinely single pièce cannot both be allocated without
    over-allocating the transaction, which the allocation audit already refuses.
    """
    conn = _conn()
    _doc(conn, "q" * 32, "2023-07-07", vat="900.00", allocated=True)
    _doc(conn, "r" * 32, "2024-09-09", vat="950.00", allocated=True, duplicate_of="q" * 32)

    docs = vat_timebar_states(conn, today=TODAY).documents

    assert {d.document_id for d in docs} == {"q" * 32, "r" * 32}


def test_each_kept_copy_carries_its_own_deduction_fact():
    """A kept row represents itself, never the chain's first kept row.

    No member points at ``chosen[0]``: in a chain with several allocated copies the
    journal fact of each other row would be moved off it, the row would read UNKNOWN
    while its VAT was counted twice, and — once its window had closed — it would
    surface in :func:`unconfirmed_lost_candidates` as a write-off candidate for VAT the
    archive says was deducted (e.g. a supplier's invoice read A on one copy and
    UNKNOWN on the other, each paid by its own transaction).
    """
    conn = _conn()
    _submission(conn, 2024, 1, "2024-04-12")
    _doc(conn, "q" * 32, "2024-01-01", deducted=True, period="2024-Q1", allocated=True)
    _doc(
        conn,
        "r" * 32,
        "2024-01-01",
        deducted=False,
        period="2024-Q1",
        allocated=True,
        duplicate_of="q" * 32,
    )

    states = {d.document_id: d.state for d in vat_timebar_states(conn, today=TODAY).documents}

    assert states == {"q" * 32: "A", "r" * 32: "E"}


def test_zero_vat_documents_are_excluded():
    conn = _conn()
    _doc(conn, "l" * 32, "2024-01-01", vat="0.00")
    assert vat_timebar_states(conn, today=TODAY).documents == []


def test_totals_expose_every_state_even_when_empty():
    conn = _conn()
    _doc(conn, "m" * 32, "2024-01-01", deducted=None)
    totals = vat_timebar_states(conn, today=TODAY).totals()
    assert set(totals) == set(TIMEBAR_STATES)
    assert totals["UNKNOWN"][0] == 1
    assert totals["B"] == (0, totals["B"][1])


def test_coverage_reports_the_unexplained_share_of_a_filed_return():
    conn = _conn()
    _submission(conn, 2025, 1, "2025-04-14", grid59="1250.00")
    conn.execute(
        "INSERT INTO accountant_journal_bookings (period, deducted_vat) "
        "VALUES ('2025-Q1', '250.00')"
    )
    report = vat_timebar_states(conn, today=TODAY)
    cov = next(c for c in report.coverage if c.period == "2025-Q1")
    assert str(cov.unaccounted) == "1000.00"
    assert str(report.unaccounted_total) == "1000.00"


def test_coverage_skips_periods_that_were_never_filed():
    conn = _conn()
    _submission(conn, 2023, 1, "", grid59="0")
    assert vat_timebar_states(conn, today=TODAY).coverage == []


def test_coverage_never_reports_a_negative_gap():
    conn = _conn()
    _submission(conn, 2025, 1, "2025-04-14", grid59="100.00")
    conn.execute(
        "INSERT INTO accountant_journal_bookings (period, deducted_vat) "
        "VALUES ('2025-Q1', '250.00')"
    )
    cov = vat_timebar_states(conn, today=TODAY).coverage[0]
    assert str(cov.unaccounted) == "0"


def test_at_risk_and_lost_helpers_select_the_right_states():
    conn = _conn()
    _submission(conn, 2023, 4, "2024-01-19")
    _submission(conn, 2022, 3, "")
    _doc(conn, "n" * 32, "2020-06-08", deducted=1, period="2023-Q4", vat="380.00")
    _doc(conn, "o" * 32, "2022-08-01", deducted=1, period="2022-Q3", vat="50.00")
    report = vat_timebar_states(conn, today=TODAY)
    assert [d.document_id for d in report.at_risk()] == ["n" * 32]
    assert [d.document_id for d in report.lost()] == ["o" * 32]


def test_unknown_is_split_by_window_from_the_document_date_alone():
    """The window is knowable from the invoice date even when the treatment is not."""
    conn = _conn()
    _doc(conn, "p" * 32, "2024-06-01", deducted=None, vat="200.00")  # deadline 2027 → open
    _doc(conn, "q" * 32, "2021-06-01", deducted=None, vat="300.00")  # deadline 2024 → expired
    by_window = vat_timebar_states(conn, today=TODAY).totals_by_window()
    assert by_window["UNKNOWN"]["open"] == (1, Decimal("200.00"))
    assert by_window["UNKNOWN"]["expired"] == (1, Decimal("300.00"))


def test_unresolved_in_window_selects_only_open_unknowns_highest_first():
    conn = _conn()
    _doc(conn, "r" * 32, "2024-06-01", deducted=None, vat="50.00")
    _doc(conn, "s" * 32, "2024-07-01", deducted=None, vat="500.00")
    _doc(conn, "t" * 32, "2021-06-01", deducted=None, vat="900.00")  # expired
    _doc(conn, "u" * 32, "2024-06-01", deducted=1, period="2024-Q2")  # not UNKNOWN
    got = vat_timebar_states(conn, today=TODAY).unresolved_in_window()
    assert [d.document_id for d in got] == ["s" * 32, "r" * 32]


def test_own_period_flags_whether_a_return_was_filed_for_the_invoice_quarter():
    """An in-window UNKNOWN whose own quarter was filed may already be claimed."""
    conn = _conn()
    _submission(conn, 2025, 1, "2025-04-14", grid59="1250.00")  # filed
    _submission(conn, 2025, 2, "")  # explicitly not filed
    _doc(conn, "v" * 32, "2025-02-10", deducted=None, vat="100.00")
    _doc(conn, "w" * 32, "2025-05-10", deducted=None, vat="100.00")
    docs = {d.document_id: d for d in vat_timebar_states(conn, today=TODAY).documents}
    assert docs["v" * 32].own_period == "2025-Q1"
    assert docs["v" * 32].own_period_filed is True
    assert docs["w" * 32].own_period == "2025-Q2"
    assert docs["w" * 32].own_period_filed is False


def test_own_period_with_no_submission_row_counts_as_never_filed():
    """No row and the explicit empty-marker row mean the same thing: not filed.

    The no-row case is not a third value (None) that the dashboard would sum into
    neither bucket, hiding some of the cleanest reclaim candidates.
    """
    conn = _conn()
    _doc(conn, "x" * 32, "2024-03-01", deducted=None)
    doc = vat_timebar_states(conn, today=TODAY).documents[0]
    assert doc.own_period == "2024-Q1"
    assert doc.own_period_filed is False


def test_own_period_filed_is_none_only_for_an_undated_document():
    conn = _conn()
    _doc(conn, "x" * 31 + "y", None, deducted=None)
    doc = vat_timebar_states(conn, today=TODAY).documents[0]
    assert doc.own_period is None
    assert doc.own_period_filed is None


@pytest.mark.parametrize(
    ("submission_date", "grid_data", "filed"),
    [
        ("2024-07-20", '{"59": "100.00"}', True),
        ("", '{"59": "100.00"}', True),  # filed, accusé date unknown
        ("2024-07-20", "{}", True),  # a filed nil return
        ("2024-07-20", "", True),
        ("", "{}", False),  # the explicitly-not-filed marker
        ("", "", False),
        ("  ", "null", False),
        (None, None, False),
    ],
)
def test_submission_is_filed_unless_it_has_neither_date_nor_grids(
    submission_date, grid_data, filed
):
    assert submission_is_filed(grid_data, submission_date=submission_date) is filed


def test_filed_predicate_the_marker_has_neither_date_nor_grids():
    """One shared predicate: the marker carries neither an
    accusé date nor a grid.

    A row with grids but no accusé date is a filed return (state A — exercised,
    timeliness unknown); a row with a date but empty grids is a filed nil
    return (deduction to reconcile); only the row with neither is the explicitly-not-filed
    marker (state C — never claimed).
    """
    conn = _conn()
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 1, '', ?)",
        (json.dumps({"59": "100.00"}),),
    )
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 2, '2024-07-20', '{}')"
    )
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 3, '', '{}')"
    )
    _doc(conn, "1" * 32, "2024-01-15", deducted=1, period="2024-Q1")
    _doc(conn, "2" * 32, "2024-04-15", deducted=1, period="2024-Q2")
    _doc(conn, "3" * 32, "2024-07-15", deducted=1, period="2024-Q3")
    report = vat_timebar_states(conn, today=TODAY)
    docs = {d.document_id: d for d in report.documents}
    assert docs["1" * 32].state == "A"
    assert docs["2" * 32].state == "GRID_59_UNCONFIRMED"
    assert docs["3" * 32].state == "C"
    # The nil return is a filed period with nothing submitted on grid 59.
    coverage = {c.period: c.submitted_grid_59 for c in report.coverage}
    assert coverage == {"2024-Q1": Decimal("100.00"), "2024-Q2": Decimal("0.00")}


def test_unallocated_unknown_is_presence_only_and_never_counted():
    """The standing rule: VAT is never tallied from mere document presence."""
    conn = _conn()
    _doc(conn, "a" * 32, "2024-06-01", deducted=None, vat="200.00")  # allocated
    _doc(conn, "b" * 32, "2024-06-01", deducted=None, vat="999.00", allocated=False)
    _doc(conn, "c" * 32, "2021-06-01", deducted=None, vat="55.00", allocated=False)
    report = vat_timebar_states(conn, today=TODAY)
    assert report.totals()["UNKNOWN"] == (1, Decimal("200.00"))
    assert report.totals_by_window()["UNKNOWN"]["open"] == (1, Decimal("200.00"))
    presence = report.presence_only_by_window()
    assert presence["open"] == (1, Decimal("999.00"))
    assert presence["expired"] == (1, Decimal("55.00"))
    # Listed for examination all the same, flagged via .counted/.allocated.
    unresolved = {d.document_id: d for d in report.unresolved_in_window()}
    assert unresolved["b" * 32].counted is False
    assert unresolved["a" * 32].counted is True


def test_journal_anchored_states_count_even_without_an_allocation():
    """A–E rest on a journal fact — the accountant booked the pièce."""
    conn = _conn()
    _submission(conn, 2022, 3, "")
    _doc(conn, "d" * 32, "2022-08-01", deducted=1, period="2022-Q3", allocated=False)
    report = vat_timebar_states(conn, today=TODAY)
    assert report.totals()["D"] == (1, Decimal("100.00"))
    assert report.documents[0].counted is True


def test_purchase_credit_notes_net_the_state_totals():
    conn = _conn()
    _doc(conn, "e" * 32, "2024-06-01", deducted=None, vat="300.00")
    _doc(conn, "f" * 32, "2024-06-15", deducted=None, vat="-100.00")  # credit note
    totals = vat_timebar_states(conn, today=TODAY).totals()
    assert totals["UNKNOWN"] == (2, Decimal("200.00"))


def test_payroll_entity_documents_are_excluded():
    """Payroll-entity input VAT is claimed via the wage redistribution, not here."""
    conn = _conn()
    conn.execute("CREATE TABLE company_info (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO company_info VALUES ('payroll_entity_id', '77')")
    _doc(conn, "g" * 32, "2024-06-01", deducted=None, entity_id=77)
    _doc(conn, "h" * 32, "2024-06-01", deducted=None, entity_id=5)
    report = vat_timebar_states(conn, today=TODAY)
    assert [d.document_id for d in report.documents] == ["h" * 32]


def test_non_deducted_in_window_is_revisitable_and_expired_e_is_not():
    conn = _conn()
    _doc(conn, "y" * 32, "2024-06-01", deducted=0, vat="400.00")  # open
    _doc(conn, "z" * 32, "2021-06-01", deducted=0, vat="700.00")  # expired
    report = vat_timebar_states(conn, today=TODAY)
    assert [d.document_id for d in report.non_deducted_in_window()] == ["y" * 32]
    assert report.totals_by_window()["E"]["expired"] == (1, Decimal("700.00"))


def test_actionable_flag_tracks_window_and_state():
    conn = _conn()
    _submission(conn, 2021, 4, "2022-01-20")
    _doc(conn, "1" * 32, "2024-06-01", deducted=None)  # UNKNOWN, open
    _doc(conn, "2" * 32, "2021-06-01", deducted=None)  # UNKNOWN, expired
    _doc(conn, "3" * 32, "2019-04-25", deducted=1, period="2021-Q4")  # state A
    docs = {d.document_id: d for d in vat_timebar_states(conn, today=TODAY).documents}
    assert docs["1" * 32].actionable is True
    assert docs["2" * 32].actionable is False
    assert docs["3" * 32].actionable is False


def _month(conn, year, month, date, grid59):
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('month', ?, ?, ?, ?)",
        (year, month, date, json.dumps({"59": grid59})),
    )


def test_a_quarter_filed_month_by_month_is_filed():
    """A monthly filer's deduction sits in a filed return: state A, never C."""
    conn = _conn()
    for month, date in ((1, "2023-02-20"), (2, "2023-03-20"), (3, "2023-04-20")):
        _month(conn, 2023, month, date, "100.00" if month == 2 else "0")
    _doc(conn, "m" * 32, "2023-02-01", deducted=1, period="2023-Q1")
    report = vat_timebar_states(conn, today=TODAY)
    assert _state(conn, "m" * 32) == "A"
    assert report.documents[0].filed_on is None  # the archive does not identify the month
    assert report.coverage[0].filed_on == "2023-04-20"
    assert [(c.period, c.submitted_grid_59) for c in report.coverage] == [
        ("2023-Q1", Decimal("100.00"))
    ]


@pytest.mark.parametrize(
    ("october_filed", "state"),
    [("2025-11-20", "TIMING_UNKNOWN"), ("2026-01-03", "B"), ("", "TIMING_UNKNOWN")],
)
def test_only_definitely_late_monthly_deductions_need_regularisation(october_filed, state):
    conn = _conn()
    for month, filed in [(10, october_filed), (11, "2026-01-04"), (12, "2026-01-20")]:
        _month(conn, 2025, month, filed, "21")
    _doc(conn, "old", "2022-05-01", deducted=1, period="2025-Q4")
    report = vat_timebar_states(conn, today=TODAY)
    assert report.documents[0].state == state
    assert bool(report.at_risk()) == (state == "B")


def test_a_quarter_with_some_months_filed_is_to_reconcile():
    """One or two months filed: the booking may sit in one, so it is neither C nor A."""
    conn = _conn()
    _month(conn, 2023, 2, "2023-03-20", "100.00")
    _doc(conn, "p" * 32, "2023-02-01", deducted=1, period="2023-Q1")
    _doc(conn, "u" * 32, "2023-01-15", deducted=None)
    report = vat_timebar_states(conn, today=TODAY)
    assert _state(conn, "p" * 32) == "UNKNOWN"
    # A filed month makes the document's own quarter "filed" for the lost-VAT pool.
    unknown = next(d for d in report.documents if d.document_id == "u" * 32)
    assert unknown.own_period_filed is True


@pytest.mark.parametrize("grids", [{"54": "42", "71": "42"}, {"59": "0.00"}, {}])
def test_late_filed_receipt_without_input_vat_leaves_booking_to_reconcile(grids):
    conn = _conn()
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 1, '2025-08-03', ?)",
        (json.dumps(grids),),
    )
    _doc(conn, "v" * 32, "2024-02-19", deducted=1, period="2024-Q1")
    report = vat_timebar_states(conn, today=TODAY)
    assert report.documents[0].own_period_filed
    assert report.documents[0].state == "GRID_59_UNCONFIRMED"
    assert not report.at_risk()


def test_document_deduction_details():
    from komptine.vat import document_deduction_details

    conn = _conn()
    _doc(conn, "filed", "2022-01-03", vat="200.00", deducted=True, period="2022-Q1")
    _doc(conn, "expired", "2022-04-04", deducted=True, period="2022-Q2")
    _doc(conn, "refused", "2022-04-05", deducted=False, period="2022-Q2")
    _doc(conn, "unknown", "2022-04-05")
    _doc(conn, "copy", "2022-01-03", duplicate_of="filed", allocated=False)
    _doc(conn, "zero", "2022-04-05", vat="0")
    _doc(conn, "sale", "2022-04-05", grid="03")
    _submission(conn, 2022, 1, "2022-04-20")
    conn.execute("CREATE TABLE vat_write_offs (entry_id INTEGER, breakdown_json TEXT)")
    conn.execute(
        "INSERT INTO vat_write_offs VALUES (9, ?)",
        (json.dumps([{"document_id": "expired", "deductible": "75", "dna": "25"}]),),
    )
    details = document_deduction_details(
        conn, ["copy", "expired", "refused", "unknown", "zero", "sale"], today=TODAY
    )
    assert {k: v["doc"].state for k, v in details.items()} == {
        "copy": "A",
        "expired": "D",
        "refused": "E",
        "unknown": "UNKNOWN",
    }
    assert details["copy"]["doc"].filed_on == "2022-04-20"
    assert details["copy"]["doc"].deducted_vat == Decimal("100")
    assert details["expired"]["write_off"] == (9, ["6403", "6404"])
