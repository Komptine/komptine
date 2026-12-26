"""The year-end answers: stock, provisions, doubtful customers.

Each is a fact of the closing date that no document carries. The human gives it with
its basis; komptine books it and carries its tax treatment into the return: a taxed
provision in 1009, a taxed write-down in 1020, an exempt one left as booked with the
form 204.3 named. Books without such an answer compute as before.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine import open_items, year_end
from komptine.accounts import add_account
from komptine.biztax import compute_tax_return
from komptine.biztax_fillsheet import compute_fill_sheet
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_entry_by_hand,
    delete_journal_entry,
    update_journal_entry,
)
from komptine.matching import add_rule
from komptine.write_downs import exercise_taxed_reserve_parts

ZERO = Decimal("0")
WHO = "agent"
BASIS = "inventory of 31 December, counted by the manager"


def _je(conn, day, journal, *lines):
    entry_id = create_journal_entry(
        conn,
        day,
        journal,
        "t",
        [JournalEntryLine(code, Decimal(debit), Decimal(credit)) for code, debit, credit in lines],
    )
    conn.commit()
    return entry_id


@pytest.fixture
def books(db_conn):
    """Alpha NV: opened 2024 with 100.000 in the bank, sells 20.000 a year."""
    for code, label, kind in (
        ("100", "Capital", "equity"),
        ("140", "Profit carried forward", "equity"),
        ("400", "Customers", "asset"),
        ("440", "Suppliers", "liability"),
        ("550", "Bank", "asset"),
        ("604", "Purchases of goods", "expense"),
        ("700", "Sales", "income"),
    ):
        add_account(db_conn, code, label, kind)
    _je(db_conn, "2024-01-01", "OUV", ("550", "100000", "0"), ("100", "0", "100000"))
    for year in (2024, 2025, 2026):
        _je(db_conn, f"{year}-03-01", "VEN", ("550", "20000", "0"), ("700", "0", "20000"))
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'customer')")
    db_conn.commit()
    add_rule(db_conn, entity_id=1, account_code="700")
    db_conn.commit()
    return db_conn


def _invoice(conn, doc_id, day, gross, *, due=None):
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
        "amount_incl_vat, source_file, entity_id) "
        "VALUES (?, ?, 'sale_invoice', 'Beta SRL', ?, ?, ?, ?, '0', ?, 'f.pdf', 1)",
        (doc_id, "hash-" + doc_id, doc_id.upper(), day, due, gross, gross),
    )
    conn.commit()


def _entry(conn, entry_id):
    return [
        (r["account_code"], Decimal(r["debit"]), Decimal(r["credit"]))
        for r in conn.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines WHERE entry_id = ? "
            "ORDER BY id",
            (entry_id,),
        ).fetchall()
    ]


def _on_closing_date(conn, *, journal=None, day="2025-12-31"):
    sql = "SELECT COUNT(*) FROM journal_entries WHERE entry_date = ?"
    params = [day]
    if journal:
        sql += " AND journal_code = ?"
        params.append(journal)
    return conn.execute(sql, params).fetchone()[0]


def _close(conn, year):
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, '2026-02-01T00:00:00', '{}', '{}', '[]', '[]', '{}')",
        (year,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Stock
# ---------------------------------------------------------------------------


def test_the_counted_stock_is_booked_at_the_closing_date(books):
    answer = year_end.set_stock(
        books, 2025, counts={"goods": Decimal("5000")}, basis=BASIS, username=WHO
    )

    assert _entry(books, answer.entry_id) == [
        ("340", Decimal("5000.00"), ZERO),
        ("609", ZERO, Decimal("5000.00")),
    ]
    stored = year_end.get_answer(books, 2025, "stock")
    assert stored.answer == {"counts": {"goods": "5000.00"}} and stored.basis == BASIS
    assert compute_tax_return(books, 2025).fiscal_tax.pretax_result == Decimal("25000.00")

    # The next count is lower: the difference is consumed.
    later = year_end.set_stock(
        books, 2026, counts={"goods": Decimal("3000")}, basis=BASIS, username=WHO
    )
    assert _entry(books, later.entry_id) == [
        ("609", Decimal("2000.00"), ZERO),
        ("340", ZERO, Decimal("2000.00")),
    ]


def test_production_in_stock_goes_through_class_71(books):
    answer = year_end.set_stock(
        books,
        2025,
        counts={"work_in_progress": Decimal("700"), "finished_goods": Decimal("1300")},
        basis=BASIS,
        username=WHO,
    )

    assert _entry(books, answer.entry_id) == [
        ("320", Decimal("700.00"), ZERO),
        ("712", ZERO, Decimal("700.00")),
        ("330", Decimal("1300.00"), ZERO),
        ("713", ZERO, Decimal("1300.00")),
    ]


def test_recording_the_stock_again_replaces_the_entry(books):
    year_end.set_stock(books, 2025, counts={"goods": Decimal("5000")}, basis=BASIS, username=WHO)
    second = year_end.set_stock(
        books, 2025, counts={"goods": Decimal("4200")}, basis=BASIS, username=WHO
    )

    assert _on_closing_date(books) == 1
    assert _entry(books, second.entry_id)[0] == ("340", Decimal("4200.00"), ZERO)
    assert books.execute("SELECT COUNT(*) FROM entry_deletions").fetchone()[0] == 1
    audited = books.execute(
        "SELECT COUNT(*) FROM audit_log WHERE entity_type = 'year_end_answer' "
        "AND entity_id = '2025:stock'"
    ).fetchone()[0]
    assert audited == 2


def test_no_stock_is_an_answer_too_but_never_empties_an_account_unasked(books):
    answer = year_end.set_stock(books, 2025, counts=None, basis="services only", username=WHO)
    assert answer.none and answer.entry_id is None

    year_end.set_stock(books, 2025, counts={"goods": Decimal("900")}, basis=BASIS, username=WHO)
    with pytest.raises(ValidationError, match="carry 900.00 of goods"):
        year_end.set_stock(books, 2026, counts=None, basis="sold out", username=WHO)
    emptied = year_end.set_stock(
        books, 2026, counts={"goods": Decimal("0")}, basis="sold out", username=WHO
    )
    assert _entry(books, emptied.entry_id) == [
        ("609", Decimal("900.00"), ZERO),
        ("340", ZERO, Decimal("900.00")),
    ]


def test_the_stock_needs_a_name_a_basis_a_known_kind_and_an_open_year(books):
    with pytest.raises(ValidationError, match="username"):
        year_end.set_stock(books, 2025, counts=None, basis=BASIS, username="")
    with pytest.raises(ValidationError, match="basis"):
        year_end.set_stock(books, 2025, counts=None, basis=" ", username=WHO)
    with pytest.raises(ValidationError, match="Unknown kind"):
        year_end.set_stock(books, 2025, counts={"gold": Decimal("1")}, basis=BASIS, username=WHO)
    _close(books, 2025)
    with pytest.raises(KomptineError):
        year_end.set_stock(books, 2025, counts=None, basis=BASIS, username=WHO)


def test_the_stock_question_is_asked_of_a_company_that_buys_goods(books):
    assert not year_end.stock_question_due(books, 2025)

    _je(books, "2025-05-01", "ACH", ("604", "3000", "0"), ("550", "0", "3000"))

    assert year_end.stock_question_due(books, 2025)
    assert not year_end.stock_question_due(books, 2024)


def test_an_answer_can_be_withdrawn_with_a_reason(books):
    answer = year_end.set_stock(
        books, 2025, counts={"goods": Decimal("5000")}, basis=BASIS, username=WHO
    )
    with pytest.raises(ValidationError):
        year_end.clear_answer(books, 2025, "stock", username=WHO, reason="")

    year_end.clear_answer(books, 2025, "stock", username=WHO, reason="counted the wrong shelf")

    assert year_end.get_answer(books, 2025, "stock") is None
    assert _entry(books, answer.entry_id) == []


# ---------------------------------------------------------------------------
# Provisions
# ---------------------------------------------------------------------------

LAWSUIT = {
    "kind": "other",
    "label": "claim of a former supplier",
    "amount": "5000",
    "tax": "taxed",
    "tax_basis": "a general risk, no event of the year",
}
#: Exempt for a company only as an obligation it contracted, or a legal or regulatory
#: one other than accounting law (art. 194 CIR92): a repair merely planned is neither.
CLEAN_UP = {
    "kind": "environmental",
    "label": "soil clean-up ordered in 2025",
    "amount": "2000",
    "tax": "exempt",
    "tax_basis": "ordered by the regional authority on 3 October 2025 (art. 194 CIR92)",
}


def test_provisions_are_booked_and_the_taxed_one_enters_the_base(books):
    answer = year_end.set_provisions(
        books, 2025, items=[LAWSUIT, CLEAN_UP], basis="reviewed with the manager", username=WHO
    )

    assert _entry(books, answer.entry_id) == [
        ("6370", Decimal("2000.00"), ZERO),
        ("163", ZERO, Decimal("2000.00")),
        ("6380", Decimal("5000.00"), ZERO),
        ("164", ZERO, Decimal("5000.00")),
    ]
    fiscal = compute_tax_return(books, 2025).fiscal_tax
    assert fiscal.pretax_result == Decimal("13000.00")
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (
        ZERO,
        Decimal("5000.00"),
    )
    assert fiscal.taxable_base == Decimal("18000.00")  # 13.000 result + 5.000 taxed

    sheet = compute_fill_sheet(books, 2025)
    line = sheet.line("1009")
    assert (line.start, line.amount) == (ZERO, Decimal("5000.00"))
    with pytest.raises(KeyError):
        sheet.line("1020")
    assert sheet.blockers == ()
    (note,) = [n for n in sheet.notes if "204.3" in str(n)]
    assert "2000,00" in str(note) and "soil clean-up ordered in 2025" in str(note)
    assert "194" in str(note)
    reserves = sheet.line("1040")
    assert reserves.amount - reserves.start == sheet.line("1080").amount


def test_a_provision_used_the_next_year_lowers_the_taxed_reserve(books):
    year_end.set_provisions(books, 2025, items=[LAWSUIT], basis="reviewed", username=WHO)

    settled = {**LAWSUIT, "amount": "1000"}
    answer = year_end.set_provisions(books, 2026, items=[settled], basis="reviewed", username=WHO)

    assert _entry(books, answer.entry_id) == [
        ("164", Decimal("4000.00"), ZERO),
        ("6381", ZERO, Decimal("4000.00")),
    ]
    fiscal = compute_tax_return(books, 2026).fiscal_tax
    assert fiscal.taxed_write_downs_change == Decimal("-4000.00")
    assert fiscal.taxable_base == Decimal("20000.00")  # 24.000 result − 4.000 already taxed
    line = compute_fill_sheet(books, 2026).line("1009")
    assert (line.start, line.amount) == (Decimal("5000.00"), Decimal("1000.00"))


def test_no_provision_is_an_answer_but_a_standing_one_must_be_listed(books):
    none = year_end.set_provisions(
        books, 2025, items=None, basis="no dispute, no warranty, no repair plan", username=WHO
    )
    assert none.none and none.entry_id is None

    year_end.set_provisions(books, 2025, items=[LAWSUIT], basis="reviewed", username=WHO)
    with pytest.raises(ValidationError, match="carry a provision of 5000.00 for other"):
        year_end.set_provisions(books, 2026, items=None, basis="case won", username=WHO)
    reversed_ = year_end.set_provisions(
        books, 2026, items=[{**LAWSUIT, "amount": "0"}], basis="case won", username=WHO
    )
    assert _entry(books, reversed_.entry_id) == [
        ("164", Decimal("5000.00"), ZERO),
        ("6381", ZERO, Decimal("5000.00")),
    ]


def test_a_provision_needs_its_tax_treatment_and_the_basis_of_it(books):
    for broken in (
        {**LAWSUIT, "tax": ""},
        {**LAWSUIT, "tax_basis": " "},
        {**LAWSUIT, "label": ""},
        {**LAWSUIT, "kind": "weather"},
        {**LAWSUIT, "amount": "-1"},
    ):
        with pytest.raises(ValidationError):
            year_end.set_provisions(books, 2025, items=[broken], basis="reviewed", username=WHO)
    assert year_end.get_answer(books, 2025, "provisions") is None


def test_a_provision_booked_by_hand_keeps_its_blocker(books):
    add_account(books, "164", "Provisions for other risks", "liability")
    add_account(books, "6380", "Provisions for other risks - additions", "expense")
    _je(books, "2025-12-31", "OD", ("6380", "700", "0"), ("164", "0", "700"))

    (blocker,) = compute_fill_sheet(books, 2025).blockers

    assert "(16)" in str(blocker) and "700,00" in str(blocker)
    assert compute_tax_return(books, 2025).fiscal_tax.taxed_write_downs_end == ZERO


# ---------------------------------------------------------------------------
# Provisions the books open with
# ---------------------------------------------------------------------------

RETURN_2023 = "code 1009 of the return of assessment year 2024"


@pytest.fixture
def carried(books):
    """The books open on 1 January 2024 with a provision of 5.000 from earlier years."""
    add_account(books, "164", "Provisions for other risks", "liability")
    _je(books, "2024-01-01", "OUV", ("140", "5000", "0"), ("164", "0", "5000"))
    return books


def _class_16_blockers(conn, year):
    return [b for b in compute_fill_sheet(conn, year).blockers if "(16)" in str(b)]


def test_a_provision_the_books_open_with_is_not_taxed_a_second_time(carried):
    with pytest.raises(ValidationError, match="--opening-taxed"):
        year_end.set_provisions(carried, 2024, items=[LAWSUIT], basis="reviewed", username=WHO)
    assert year_end.get_answer(carried, 2024, "provisions") is None

    answer = year_end.set_provisions(
        carried,
        2024,
        items=[LAWSUIT],
        basis="reviewed",
        username=WHO,
        opening_taxed=Decimal("5000"),
        opening_basis=RETURN_2023,
    )

    assert answer.entry_id is None  # the books carry it already
    assert answer.answer["opening"] == {
        "balance": "5000.00",
        "taxed": "5000.00",
        "basis": RETURN_2023,
    }
    fiscal = compute_tax_return(carried, 2024).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (
        Decimal("5000.00"),
        Decimal("5000.00"),
    )
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("20000.00")
    line = compute_fill_sheet(carried, 2024).line("1009")
    assert (line.start, line.amount) == (Decimal("5000.00"), Decimal("5000.00"))
    assert _class_16_blockers(carried, 2024) == []


def test_an_opening_provision_reversed_gives_back_what_was_taxed(carried):
    answer = year_end.set_provisions(
        carried,
        2024,
        items=[{**LAWSUIT, "amount": "0"}],
        basis="case won",
        username=WHO,
        opening_taxed=Decimal("5000"),
        opening_basis=RETURN_2023,
    )

    assert _entry(carried, answer.entry_id) == [
        ("164", Decimal("5000.00"), ZERO),
        ("6381", ZERO, Decimal("5000.00")),
    ]
    fiscal = compute_tax_return(carried, 2024).fiscal_tax
    assert fiscal.pretax_result == Decimal("25000.00")
    assert fiscal.taxed_write_downs_change == Decimal("-5000.00")
    assert fiscal.taxable_base == Decimal("20000.00")  # the reversal was taxed in its day
    assert _class_16_blockers(carried, 2024) == []


def test_an_opening_provision_that_was_exempt_is_named_with_its_form(carried):
    exempt = {**LAWSUIT, "tax": "exempt", "tax_basis": "claim lodged in court in 2023"}
    year_end.set_provisions(
        carried,
        2024,
        items=[exempt],
        basis="reviewed",
        username=WHO,
        opening_taxed=Decimal("0"),
        opening_basis="form 204.3 attached to the return of assessment year 2024",
    )

    fiscal = compute_tax_return(carried, 2024).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (ZERO, ZERO)
    sheet = compute_fill_sheet(carried, 2024)
    (note,) = [n for n in sheet.notes if "204.3" in str(n)]
    assert "début 5000,00, fin 5000,00" in str(note)
    assert _class_16_blockers(carried, 2024) == []


def test_the_opening_statement_fits_what_the_books_open_with(carried):
    listed = {"items": [LAWSUIT], "basis": "reviewed", "username": WHO}
    with pytest.raises(ValidationError, match="basis"):
        year_end.set_provisions(carried, 2024, **listed, opening_taxed=Decimal("5000"))
    with pytest.raises(ValidationError, match="5000.00"):
        year_end.set_provisions(
            carried, 2024, **listed, opening_taxed=Decimal("5000.01"), opening_basis=RETURN_2023
        )
    assert year_end.get_answer(carried, 2024, "provisions") is None

    year_end.set_provisions(
        carried, 2024, **listed, opening_taxed=Decimal("5000"), opening_basis=RETURN_2023
    )
    # The year after starts from the answer of 2024: it takes no second statement.
    with pytest.raises(ValidationError, match="2024"):
        year_end.set_provisions(
            carried, 2025, **listed, opening_taxed=Decimal("5000"), opening_basis=RETURN_2023
        )
    year_end.set_provisions(carried, 2025, **listed)
    assert compute_tax_return(carried, 2025).fiscal_tax.taxed_write_downs_change == ZERO


def test_books_that_open_without_a_provision_take_no_opening_statement(books):
    with pytest.raises(ValidationError, match="no provision"):
        year_end.set_provisions(
            books,
            2025,
            items=[LAWSUIT],
            basis="reviewed",
            username=WHO,
            opening_taxed=Decimal("100"),
            opening_basis=RETURN_2023,
        )
    assert year_end.get_answer(books, 2025, "provisions") is None


def test_a_provision_booked_in_an_earlier_year_is_an_opening_too(books):
    add_account(books, "164", "Provisions for other risks", "liability")
    add_account(books, "6380", "Provisions for other risks - additions", "expense")
    _je(books, "2024-12-31", "OD", ("6380", "700", "0"), ("164", "0", "700"))
    kept = {**LAWSUIT, "amount": "700"}
    with pytest.raises(ValidationError, match="--opening-taxed"):
        year_end.set_provisions(books, 2025, items=[kept], basis="reviewed", username=WHO)

    year_end.set_provisions(
        books,
        2025,
        items=[kept],
        basis="reviewed",
        username=WHO,
        opening_taxed=Decimal("700"),
        opening_basis="code 1009 of the return of assessment year 2025",
    )

    fiscal = compute_tax_return(books, 2025).fiscal_tax
    assert (fiscal.taxed_write_downs_start, fiscal.taxed_write_downs_end) == (
        Decimal("700.00"),
        Decimal("700.00"),
    )
    assert fiscal.taxable_base == fiscal.pretax_result
    assert _class_16_blockers(books, 2025) == []
    # The earlier year keeps its figures: no record says how the provision moved in it.
    assert compute_tax_return(books, 2024).fiscal_tax.taxed_write_downs_change == ZERO


# ---------------------------------------------------------------------------
# Doubtful customers
# ---------------------------------------------------------------------------


@pytest.fixture
def late(books):
    """An invoice of May 2025, due in June, still unpaid at the closing date."""
    _invoice(books, "inv1", "2025-05-10", "3000.00", due="2025-06-10")
    open_items.book_unpaid(books, 2025, username=WHO)
    return books


def test_an_old_unpaid_invoice_is_put_to_the_human_until_decided(late):
    _invoice(late, "recent", "2025-12-01", "500.00", due="2025-12-31")
    open_items.book_unpaid(late, 2025, username=WHO)

    assert [i.document_id for i in year_end.receivables_to_review(late, 2025)] == ["inv1"]

    year_end.set_write_down(
        late, "inv1", 2025, amount=Decimal("0"), reason="payment plan agreed", username=WHO
    )

    assert year_end.receivables_to_review(late, 2025) == []
    assert late.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 6


def test_a_taxed_write_down_is_booked_and_enters_the_base(late):
    done = year_end.set_write_down(
        late,
        "inv1",
        2025,
        amount=Decimal("1000"),
        reason="customer in arrears, no answer",
        tax_treatment="taxed",
        tax_basis="no event particular to this receivable in 2025",
        username=WHO,
    )

    assert _entry(late, done.entry_id) == [
        ("6340", Decimal("1000.00"), ZERO),
        ("409", ZERO, Decimal("1000.00")),
    ]
    fiscal = compute_tax_return(late, 2025).fiscal_tax
    assert fiscal.pretax_result == Decimal("22000.00")  # 20.000 + 3.000 − 1.000
    assert fiscal.taxable_base == Decimal("23000.00")
    sheet = compute_fill_sheet(late, 2025)
    line = sheet.line("1020")
    assert (line.start, line.amount) == (ZERO, Decimal("1000.00"))
    assert sheet.blockers == ()


def test_an_exempt_write_down_stays_deducted_and_names_the_form(late):
    year_end.set_write_down(
        late,
        "inv1",
        2025,
        amount=Decimal("3000"),
        reason="customer declared bankrupt on 3 November 2025",
        tax_treatment="exempt",
        tax_basis="art. 48 CIR92: bankruptcy of the year, claim filed",
        username=WHO,
    )

    fiscal = compute_tax_return(late, 2025).fiscal_tax
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("20000.00")
    sheet = compute_fill_sheet(late, 2025)
    assert sheet.blockers == ()
    (note,) = [n for n in sheet.notes if "1101" in str(n)]
    assert "INV1 3000,00" in str(note) and "204.3" in str(note)


def test_a_write_down_reversed_the_next_year_leaves_the_base_alone(late):
    year_end.set_write_down(
        late,
        "inv1",
        2025,
        amount=Decimal("1000"),
        reason="in arrears",
        tax_treatment="taxed",
        tax_basis="general risk",
        username=WHO,
    )
    assert [i.document_id for i in year_end.receivables_to_review(late, 2026)] == ["inv1"]

    back = year_end.set_write_down(
        late, "inv1", 2026, amount=Decimal("0"), reason="paid in full in March", username=WHO
    )

    assert _entry(late, back.entry_id) == [
        ("409", Decimal("1000.00"), ZERO),
        ("6341", ZERO, Decimal("1000.00")),
    ]
    fiscal = compute_tax_return(late, 2026).fiscal_tax
    assert fiscal.pretax_result == Decimal("21000.00")
    assert fiscal.taxable_base == Decimal("20000.00")  # the reversal was taxed in 2025
    assert year_end.receivables_to_review(late, 2026) == []


def test_recording_a_write_down_again_replaces_the_year_s_entry(late):
    common = {"reason": "in arrears", "tax_treatment": "taxed", "tax_basis": "general risk"}
    year_end.set_write_down(late, "inv1", 2025, amount=Decimal("1000"), username=WHO, **common)
    second = year_end.set_write_down(
        late, "inv1", 2025, amount=Decimal("1500"), username=WHO, **common
    )

    assert _on_closing_date(late, journal="OD") == 1
    assert _entry(late, second.entry_id)[0] == ("6340", Decimal("1500.00"), ZERO)

    year_end.clear_write_down(late, "inv1", 2025, username=WHO, reason="the wrong invoice")
    assert _on_closing_date(late, journal="OD") == 0
    assert year_end.write_downs_standing(late, "2025-12-31") == ()


def test_a_write_down_is_refused_without_an_open_invoice_a_fitting_amount_or_a_treatment(late):
    _invoice(late, "paid", "2025-07-01", "100.00")
    with pytest.raises(ValidationError, match="not a customer invoice booked unpaid"):
        year_end.set_write_down(late, "paid", 2024, amount=Decimal("0"), reason="x", username=WHO)
    with pytest.raises(ValidationError, match="exceeds"):
        year_end.set_write_down(
            late,
            "inv1",
            2025,
            amount=Decimal("3000.01"),
            reason="x",
            tax_treatment="taxed",
            tax_basis="y",
            username=WHO,
        )
    with pytest.raises(ValidationError, match="tax treatment"):
        year_end.set_write_down(late, "inv1", 2025, amount=Decimal("10"), reason="x", username=WHO)
    with pytest.raises(ValidationError, match="basis"):
        year_end.set_write_down(late, "inv1", 2025, amount=Decimal("0"), reason="", username=WHO)


def test_a_write_down_booked_by_hand_keeps_its_blocker_beside_a_recorded_one(late):
    year_end.set_write_down(
        late,
        "inv1",
        2025,
        amount=Decimal("1000"),
        reason="in arrears",
        tax_treatment="taxed",
        tax_basis="general risk",
        username=WHO,
    )
    _je(late, "2025-12-31", "OD", ("6340", "250", "0"), ("409", "0", "250"))

    (blocker,) = compute_fill_sheet(late, 2025).blockers

    assert "409 : dotations 250,00" in str(blocker)


# ---------------------------------------------------------------------------
# An answer a later year rests on
# ---------------------------------------------------------------------------


def test_an_answer_a_later_year_was_computed_from_is_not_changed_or_withdrawn(books):
    for year, count in ((2025, "5000"), (2026, "3000")):
        year_end.set_stock(books, year, counts={"goods": Decimal(count)}, basis=BASIS, username=WHO)
        year_end.set_provisions(books, year, items=[LAWSUIT], basis="reviewed", username=WHO)

    with pytest.raises(ValidationError, match="2026"):
        year_end.set_stock(
            books, 2025, counts={"goods": Decimal("4000")}, basis=BASIS, username=WHO
        )
    with pytest.raises(ValidationError, match="2026"):
        year_end.clear_answer(books, 2025, "stock", username=WHO, reason="counted again")
    with pytest.raises(ValidationError, match="2026"):
        year_end.set_provisions(
            books, 2025, items=[{**LAWSUIT, "amount": "1"}], basis="reviewed", username=WHO
        )
    with pytest.raises(ValidationError, match="2026"):
        year_end.clear_answer(books, 2025, "provisions", username=WHO, reason="reviewed again")
    assert year_end.get_answer(books, 2025, "stock").answer == {"counts": {"goods": "5000.00"}}

    # The later answer withdrawn, the earlier one changes; the later one is given again.
    year_end.clear_answer(books, 2026, "stock", username=WHO, reason="2025 counted again")
    year_end.set_stock(books, 2025, counts={"goods": Decimal("4000")}, basis=BASIS, username=WHO)
    again = year_end.set_stock(
        books, 2026, counts={"goods": Decimal("3000")}, basis=BASIS, username=WHO
    )
    assert _entry(books, again.entry_id) == [
        ("609", Decimal("1000.00"), ZERO),
        ("340", ZERO, Decimal("1000.00")),
    ]


def test_an_answer_is_not_changed_under_a_later_closed_year(books):
    year_end.set_stock(books, 2025, counts={"goods": Decimal("5000")}, basis=BASIS, username=WHO)
    _close(books, 2026)

    with pytest.raises(KomptineError, match="2026"):
        year_end.set_stock(
            books, 2025, counts={"goods": Decimal("4000")}, basis=BASIS, username=WHO
        )
    with pytest.raises(KomptineError, match="2026"):
        year_end.clear_answer(books, 2025, "stock", username=WHO, reason="counted again")
    with pytest.raises(KomptineError, match="2026"):
        year_end.set_provisions(books, 2025, items=None, basis="reviewed", username=WHO)
    assert year_end.get_answer(books, 2025, "stock").answer == {"counts": {"goods": "5000.00"}}


def _decide(conn, year, amount, **more):
    return year_end.set_write_down(
        conn, "inv1", year, amount=Decimal(amount), reason="reviewed", username=WHO, **more
    )


TAXED = {"tax_treatment": "taxed", "tax_basis": "no event particular to this receivable"}
EXEMPT = {"tax_treatment": "exempt", "tax_basis": "bankruptcy opened in the year, claim filed"}


def test_a_write_down_a_later_year_was_computed_from_is_not_changed_or_withdrawn(late):
    _decide(late, 2025, "1000", **TAXED)
    _decide(late, 2026, "0")

    with pytest.raises(ValidationError, match="2026"):
        _decide(late, 2025, "500", **TAXED)
    with pytest.raises(ValidationError, match="2026"):
        year_end.clear_write_down(late, "inv1", 2025, username=WHO, reason="reviewed again")

    year_end.clear_write_down(late, "inv1", 2026, username=WHO, reason="2025 reviewed again")
    assert _decide(late, 2025, "500", **TAXED).amount == Decimal("500.00")
    _close(late, 2026)
    with pytest.raises(KomptineError, match="2026"):
        _decide(late, 2025, "400", **TAXED)
    with pytest.raises(KomptineError, match="2026"):
        year_end.clear_write_down(late, "inv1", 2025, username=WHO, reason="reviewed again")


def test_an_exempt_write_down_reversed_keeps_its_note(late):
    _decide(late, 2025, "1000", **EXEMPT)
    _decide(late, 2026, "0")

    (note,) = [n for n in compute_fill_sheet(late, 2026).notes if "204.3" in str(n)]

    assert "début 1000,00, fin 0,00" in str(note)


def test_a_write_down_whose_invoice_is_no_longer_booked_unpaid_is_reported(late):
    _decide(late, 2025, "1000", **TAXED)
    (item,) = open_items.open_items(late)
    delete_journal_entry(late, item.entry_ids[0], "booked twice", deleted_by=WHO)
    late.commit()

    (finding,) = open_items.inconsistencies(late)

    assert "write-down" in finding[1] and "INV1" in finding[1] and finding[2] == "error"


def test_a_refused_answer_adds_no_account_to_the_chart(books):
    add_account(books, "300", "Raw materials", "asset")
    add_account(books, "164", "Provisions for other risks", "liability")
    add_account(books, "6380", "Provisions for other risks - additions", "expense")
    _je(books, "2025-06-30", "OD", ("300", "800", "0"), ("604", "0", "800"))
    _je(books, "2025-12-31", "OD", ("6380", "700", "0"), ("164", "0", "700"))

    with pytest.raises(ValidationError, match="carry 800.00 of raw_materials"):
        year_end.set_stock(
            books, 2025, counts={"goods": Decimal("5000")}, basis=BASIS, username=WHO
        )
    with pytest.raises(ValidationError, match="carry a provision of 700.00"):
        year_end.set_provisions(
            books,
            2025,
            items=[{**LAWSUIT, "kind": "major_repairs"}],
            basis="reviewed",
            username=WHO,
        )

    added = books.execute(
        "SELECT code FROM accounts WHERE code IN ('340', '609', '162', '6360', '6361')"
    ).fetchall()
    assert added == []


# ---------------------------------------------------------------------------
# Books without an answer
# ---------------------------------------------------------------------------


def test_books_without_an_answer_compute_as_before(books):
    parts = exercise_taxed_reserve_parts(books, 2025, (2025,), "2025-12-31", _cache={})

    assert parts == {"bonds": (ZERO, ZERO), "receivables": (ZERO, ZERO), "provisions": (ZERO, ZERO)}
    fiscal = compute_tax_return(books, 2025).fiscal_tax
    assert fiscal.taxable_base == fiscal.pretax_result == Decimal("20000.00")
    assert compute_fill_sheet(books, 2025).blockers == ()


# ---------------------------------------------------------------------------
# Second review: what an answer must never leave behind
# ---------------------------------------------------------------------------


def test_an_opening_statement_reads_at_the_start_of_its_exercise_and_never_earlier(books):
    """Recorded with the answer of 2025, it says nothing about 2024 or before."""
    add_account(books, "164", "Provisions for other risks", "liability")
    add_account(books, "6380", "Provisions for other risks - additions", "expense")
    _je(books, "2024-12-31", "OD", ("6380", "700", "0"), ("164", "0", "700"))
    before = compute_tax_return(books, 2024).fiscal_tax
    year_end.set_provisions(
        books,
        2025,
        items=[{**LAWSUIT, "amount": "700"}],
        basis="reviewed",
        username=WHO,
        opening_taxed=Decimal("700"),
        opening_basis="code 1009 of the return of assessment year 2025",
    )

    earlier = compute_tax_return(books, 2024).fiscal_tax
    assert (earlier.taxed_write_downs_start, earlier.taxed_write_downs_end) == (ZERO, ZERO)
    assert earlier.taxable_base == before.taxable_base
    sheet = compute_fill_sheet(books, 2024)
    with pytest.raises(KeyError):
        sheet.line("1009")  # no provision of 700 that 2024 never opened with
    assert len(_class_16_blockers(books, 2024)) == 1  # nothing on record explains its 164
    assert year_end.provisions_at(books, "2023-12-31", opening=True) is None
    assert year_end.provisions_at(books, "2024-12-31") is None  # the end of 2024
    assert year_end.provisions_at(books, "2024-12-31", opening=True) == (
        Decimal("700.00"),
        Decimal("700.00"),
    )  # the start of 2025
    line = compute_fill_sheet(books, 2025).line("1009")
    assert (line.start, line.amount) == (Decimal("700.00"), Decimal("700.00"))


def test_an_entry_booked_from_an_answer_is_not_deleted_or_rewritten_by_hand(late):
    """Deleted alone, a taxed write-down would stay in the base with nothing in the books."""
    done = _decide(late, 2025, "1000", **TAXED)
    provisions = year_end.set_provisions(
        late, 2025, items=[LAWSUIT], basis="reviewed", username=WHO
    )
    stock = year_end.set_stock(
        late, 2025, counts={"goods": Decimal("800")}, basis=BASIS, username=WHO
    )
    base = compute_tax_return(late, 2025).fiscal_tax.taxable_base

    for entry_id, owner in (
        (done.entry_id, "write-down decision of 2025 on document inv1"),
        (provisions.entry_id, "provisions answer of 2025"),
        (stock.entry_id, "stock answer of 2025"),
    ):
        with pytest.raises(ValidationError, match=owner):
            delete_entry_by_hand(late, entry_id, username=WHO, reason="tidying up")
        with pytest.raises(ValidationError, match=owner):
            update_journal_entry(
                late,
                entry_id,
                "2025-12-31",
                "OD",
                "rewritten",
                [
                    JournalEntryLine("604", Decimal("1"), ZERO),
                    JournalEntryLine("700", ZERO, Decimal("1")),
                ],
            )
    assert compute_tax_return(late, 2025).fiscal_tax.taxable_base == base
    assert _on_closing_date(late, journal="OD") == 3

    # Withdrawn with its answer, the entry goes and the base follows.
    year_end.clear_write_down(late, "inv1", 2025, username=WHO, reason="recorded on the wrong one")
    assert _on_closing_date(late, journal="OD") == 2
    assert compute_tax_return(late, 2025).fiscal_tax.taxable_base == base


def test_a_write_down_on_an_invoice_paid_since_is_reported_until_decided_again(late):
    _decide(late, 2025, "1000", **TAXED)
    assert open_items.inconsistencies(late) == []
    open_items.settle_without_payment(
        late, "inv1", settled_on="2026-01-20", reason="paid in cash, receipt 12", username=WHO
    )

    (finding,) = open_items.inconsistencies(late)
    assert finding[0] == "2026-01-20" and finding[2] == "warning"
    assert "write-down of 1000.00 on INV1" in finding[1] and "has 0.00 open" in finding[1]
    assert [i.document_id for i in year_end.receivables_to_review(late, 2026)] == ["inv1"]

    _decide(late, 2026, "0")
    assert open_items.inconsistencies(late) == []
    assert year_end.receivables_to_review(late, 2026) == []


def test_a_write_down_above_what_was_open_at_its_closing_date_is_an_error(late):
    _decide(late, 2025, "1000", **TAXED)
    open_items.settle_without_payment(
        late,
        "inv1",
        amount=Decimal("2500"),
        settled_on="2025-12-31",
        reason="set off against their invoice of December",
        username=WHO,
    )

    (finding,) = open_items.inconsistencies(late)
    assert finding[0] == "2025-12-31" and finding[2] == "error"
    assert "had only 500.00 open on 2025-12-31" in finding[1]


def test_a_provision_takes_text_never_a_null_or_a_number(books):
    """A JSON null is no basis: it must not be stored as the word « None »."""
    for broken, said in (
        ({**LAWSUIT, "tax_basis": None}, "on what basis"),
        ({**LAWSUIT, "label": None}, "needs a label"),
        ({**LAWSUIT, "tax": None}, "on what basis"),
        ({**LAWSUIT, "tax_basis": 12}, "is not text"),
        ({**LAWSUIT, "label": ["a", "b"]}, "is not text"),
    ):
        with pytest.raises(ValidationError, match=said):
            year_end.set_provisions(books, 2025, items=[broken], basis="reviewed", username=WHO)
    assert year_end.get_answer(books, 2025, "provisions") is None
