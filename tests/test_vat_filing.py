"""The VAT return of a company whose returns komptine prepares (``komptine.vat_filing``).

Synthetic company, quarter 2026-Q3. The grid rules under test are those of the SPF
Finances explanatory notice for the periodic return (numbers quoted per test).
"""

from __future__ import annotations

import datetime
import json
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.accounts import add_account, set_vat_deductibility
from komptine.cli import main
from komptine.documents import validate_vat_lines
from komptine.entities import create_entity, ensure_own_entity
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.matching import add_rule
from komptine.vat import compute_vat_return, vat_grid_detail
from komptine.vat_filing import (
    add_regularisation,
    delete_regularisation,
    enable_vat_filing,
    filing_mode,
    prepare_return,
)

Q3 = (2026, 3)


class Books:
    """A synthetic company and helpers to add its documents."""

    def __init__(self, conn):
        self.conn = conn
        self.own = ensure_own_entity(conn, "Exemple SRL")
        for code, label, kind in (
            ("2400", "Mobilier", "asset"),
            ("550", "Banque", "asset"),
            ("6040", "Achats de marchandises", "expense"),
            ("6100", "Services et biens divers", "expense"),
            ("6130", "Restaurant", "expense"),
            ("700", "Ventes", "income"),
        ):
            add_account(conn, code, label, kind)
        self.customer = create_entity(conn, "Client SA", "customer").id
        self.supplier = create_entity(conn, "Fournisseur SRL").id
        self.restaurant = create_entity(conn, "Restaurant Le Coin").id
        self.eu_supplier = create_entity(conn, "EU Software GmbH").id
        self.unknown = create_entity(conn, "Sans Règle SPRL").id
        add_rule(conn, entity_id=self.supplier, account_code="6100")
        add_rule(conn, entity_id=self.restaurant, account_code="6130")
        add_rule(conn, entity_id=self.eu_supplier, account_code="6100")
        self.count = 0

    def doc(
        self,
        doc_type: str,
        lines: list[tuple[str, str, str, str]],
        *,
        on: str = "2026-08-15",
        entity: int | None = None,
        addressee: int | None | str = "own",
        currency: str = "EUR",
        duplicate_of: str | None = None,
    ) -> str:
        """Insert a document; ``lines`` are (rate, base, vat, grid)."""
        self.count += 1
        doc_id = f"doc{self.count:03d}"
        base = sum(Decimal(b) for _, b, _, _ in lines)
        vat = sum(Decimal(v) for _, _, v, _ in lines)
        self.conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
            " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
            " currency, source_file, entity_id, addressee_entity_id, duplicate_of)"
            " VALUES (?, ?, ?, 'X', ?, ?, ?, ?, ?, ?, 'x.pdf', ?, ?, ?)",
            (
                doc_id,
                f"h-{doc_id}",
                doc_type,
                f"N-{self.count}",
                on,
                str(base),
                str(vat),
                str(base + vat),
                currency,
                entity,
                self.own if addressee == "own" else addressee,
                duplicate_of,
            ),
        )
        for rate, line_base, line_vat, grid in lines:
            self.conn.execute(
                "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
                " vat_grid_code) VALUES (?, ?, ?, ?, ?)",
                (doc_id, rate, line_base, line_vat, grid),
            )
        return doc_id


@pytest.fixture
def books(db_conn):
    b = Books(db_conn)
    enable_vat_filing(db_conn, start="2026-Q3", basis="test company", username="tester")
    db_conn.commit()
    return b


def test_a_stale_duplicate_mark_on_a_purchase_warns(books):
    """An automatic mark whose original was redated since: a purchase left out is a deduction
    not taken, which a later return can still take, so the return warns and does not block."""
    lines = [("0.21", "100.00", "21.00", "82")]
    original = books.doc("purchase_invoice", lines)
    copy = books.doc("purchase_invoice", lines, duplicate_of=original)
    books.conn.execute(
        "UPDATE documents SET document_date = '2026-10-02' WHERE id = ?", (original,)
    )
    books.conn.commit()

    result = prepare_return(books.conn, 2026, 3)
    assert "stale_duplicate" not in {b.code for b in result.blockers}
    assert [w.document_id for w in result.warnings if w.code == "stale_duplicate"] == [copy]


def _scan(conn):
    from komptine.documents import detect_duplicates

    detect_duplicates(conn)
    conn.commit()


def test_a_purchase_credit_note_whose_original_moved_blocks(books):
    """A purchase credit note left out is VAT due undeclared (63): its automatic mark, no
    longer held once the original moved to October, blocks until the scan runs again."""
    books.doc("purchase_invoice", [("0.21", "400.00", "84.00", "82")], entity=books.supplier)
    lines = [("0.21", "100.00", "21.00", "82")]
    original = books.doc("credit_note_purchase_reversal", lines, entity=books.supplier)
    copy = books.doc("credit_note_purchase_reversal", lines, entity=books.supplier)
    _scan(books.conn)
    assert prepare_return(books.conn, *Q3).grids["63"] == Decimal("21.00")
    books.conn.execute(
        "UPDATE documents SET document_date = '2026-10-02' WHERE id = ?", (original,)
    )
    books.conn.commit()

    result = prepare_return(books.conn, *Q3)
    assert [b.document_id for b in result.blockers if b.code == "stale_duplicate"] == [copy]
    assert result.grids["63"] == Decimal("0")

    _scan(books.conn)
    result = prepare_return(books.conn, *Q3)
    assert "stale_duplicate" not in {b.code for b in result.blockers}
    assert result.grids["63"] == Decimal("21.00")


def test_a_reverse_charged_purchase_whose_original_moved_blocks(books):
    """A reverse-charged purchase declares VAT due (55) which 59 may not deduct in full:
    left out for nothing, it blocks like a sale."""
    lines = [("0", "1000.00", "0", "88")]
    original = books.doc("purchase_invoice", lines, entity=books.eu_supplier)
    copy = books.doc("purchase_invoice", lines, entity=books.eu_supplier)
    _scan(books.conn)
    books.conn.execute(
        "UPDATE documents SET document_date = '2026-10-02' WHERE id = ?", (original,)
    )
    books.conn.commit()

    result = prepare_return(books.conn, *Q3)
    assert [b.document_id for b in result.blockers if b.code == "stale_duplicate"] == [copy]


def test_a_purchase_credit_note_whose_original_is_excluded_blocks_until_decided(books):
    """The original marked as not an invoice since: the copy is a second scan of it, or a
    credit note of its own. The scan cannot tell and keeps the mark; the return blocks until
    a human clears it (or excludes the copy too)."""
    from komptine.documents import (
        clear_duplicate_mark,
        get_document,
        set_not_invoice_or_assimilated,
    )

    books.doc("purchase_invoice", [("0.21", "400.00", "84.00", "82")], entity=books.supplier)
    lines = [("0.21", "100.00", "21.00", "82")]
    original = books.doc("credit_note_purchase_reversal", lines, entity=books.supplier)
    copy = books.doc("credit_note_purchase_reversal", lines, entity=books.supplier)
    _scan(books.conn)
    assert get_document(books.conn, copy).duplicate_of == original
    set_not_invoice_or_assimilated(
        books.conn, original, value=True, username="tester", reason="a statement of account"
    )
    books.conn.commit()

    for _ in range(2):  # the scan keeps the mark: nothing in it tells which paper it is
        result = prepare_return(books.conn, *Q3)
        assert [b.document_id for b in result.blockers if b.code == "stale_duplicate"] == [copy]
        assert result.grids["63"] == Decimal("0")
        _scan(books.conn)

    clear_duplicate_mark(books.conn, copy, username="tester", reason="a credit note of its own")
    books.conn.commit()
    _scan(books.conn)
    assert get_document(books.conn, copy).duplicate_of is None
    result = prepare_return(books.conn, *Q3)
    assert not result.blockers
    assert result.grids["63"] == Decimal("21.00")


def test_a_purchase_whose_original_is_excluded_warns(books):
    """Left out, a purchase invoice is a deduction not taken: a warning, no blocker."""
    from komptine.documents import set_not_invoice_or_assimilated

    lines = [("0.21", "100.00", "21.00", "82")]
    original = books.doc("purchase_invoice", lines, entity=books.supplier)
    copy = books.doc("purchase_invoice", lines, entity=books.supplier)
    _scan(books.conn)
    set_not_invoice_or_assimilated(
        books.conn, original, value=True, username="tester", reason="a quote"
    )
    books.conn.commit()

    result = prepare_return(books.conn, *Q3)
    assert "stale_duplicate" not in {b.code for b in result.blockers}
    assert [w.document_id for w in result.warnings if w.code == "stale_duplicate"] == [copy]


@pytest.mark.parametrize("closed, effective", [(False, "2026-01-01"), (True, None)])
def test_exemption_keeps_prior_invoice_quarters_without_a_filing(db_conn, closed, effective):
    from komptine.company import set_company
    from komptine.year_close import close_year, integrity_check

    b = Books(db_conn)
    set_company(
        db_conn,
        {"name": "Exemple SRL", "vat_number": "BE0123456749", "vat_regime": "quarterly"},
        username="tester",
    )
    enable_vat_filing(db_conn, start="2025-Q4", basis="test company", username="tester")
    b.doc("purchase_invoice", [("0.21", "100", "21", "82")], entity=b.supplier, on="2025-11-21")
    db_conn.commit()
    if closed:
        close_year(db_conn, 2025)

    changed = set_company(
        db_conn, {"vat_regime": "exempt"}, username="tester", effective_from=effective
    )
    # Deleting the start would switch the old quarter to payments and lose this unpaid bill.
    assert compute_vat_return(db_conn, 2025, 4).grids["59"] == Decimal("21.00")
    assert changed["vat_filing_end"] == (None, "2026-Q1")
    assert filing_mode(db_conn).end == (2026, 1)
    if closed:
        assert integrity_check(db_conn, 2025)["is_clean"]


def test_exemption_does_not_extend_an_earlier_filing_end(books):
    from komptine.company import set_company
    from komptine.vat_filing import end_vat_filing

    set_company(
        books.conn,
        {"name": "Exemple SRL", "vat_number": "BE0123456749", "vat_regime": "quarterly"},
        username="tester",
    )
    mode = end_vat_filing(
        books.conn, from_quarter="2026-Q4", basis="accountant takes over", username="tester"
    )
    set_company(
        books.conn, {"vat_regime": "exempt"}, username="tester", effective_from="2027-01-01"
    )
    assert filing_mode(books.conn) == mode


def test_cannot_disable_invoice_mode_for_a_closed_unfiled_year(books):
    from komptine.vat_filing import disable_vat_filing
    from komptine.year_close import close_year

    close_year(books.conn, 2026)
    with pytest.raises(ValidationError, match="closed"):
        disable_vat_filing(books.conn, basis="mistake", username="tester")
    assert filing_mode(books.conn).start == Q3


def grids(conn, year=2026, quarter=3) -> dict[str, str]:
    """The non-zero grids, as strings, for compact assertions."""
    result = prepare_return(conn, year, quarter)
    return {g: str(v) for g, v in result.grids.items() if v}


# ---------------------------------------------------------------------------
# Placement, one document type at a time
# ---------------------------------------------------------------------------


def test_mixed_credit_keeps_the_legacy_snapshot_without_losing_the_current_return(books):
    from tests.test_implied_vat_closed_year import _close

    books.doc("purchase_invoice", [("0.21", "200", "42", "81")], entity=books.supplier)
    books.doc(
        "credit_note_purchase_reversal",
        [("0", "150", "0", "OTHER"), ("0.21", "-100", "-21", "81")],
        entity=books.supplier,
    )
    assert compute_vat_return(books.conn, *Q3).grids["59"] == Decimal("63.00")
    _close(books.conn, 2026)
    # Before mixed notes were supported the snapshot included only the regular purchase.
    assert compute_vat_return(books.conn, *Q3).grids["59"] == Decimal("42.00")
    assert prepare_return(books.conn, *Q3).grids["59"] == Decimal("63.00")


def test_sale_invoice_and_credit_note(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")], entity=books.customer)
    books.doc("credit_note_sale_reversal", [("0.21", "100.00", "21.00", "03")])
    # n° 98: a credit note issued is not deducted from 01-03; base in 49, VAT in 64.
    assert grids(books.conn) == {
        "03": "1000.00",
        "54": "210.00",
        "49": "100.00",
        "64": "21.00",
        "71": "189.00",
    }


def test_zero_rate_sales_keep_their_grid(books):
    books.doc("sale_invoice", [("0", "500.00", "0", "44")])
    books.doc("sale_invoice", [("0", "300.00", "0", "47")])
    books.doc("sale_invoice", [("0", "200.00", "0", "46")])
    books.doc("credit_note_sale_reversal", [("0", "50.00", "0", "44")])
    # n° 141: credit notes on 44/46 go to 48, on 00/01-03/45/47 to 49.
    assert grids(books.conn) == {"44": "500.00", "47": "300.00", "46": "200.00", "48": "50.00"}


def test_domestic_purchases_by_nature_with_non_deductible_vat(books):
    books.doc("purchase_invoice", [("0.21", "200.00", "42.00", "82")], entity=books.supplier)
    # Restaurant (6130): its VAT is not deductible, so 82 carries it (n° 161).
    books.doc("purchase_invoice", [("0.12", "100.00", "12.00", "82")], entity=books.restaurant)
    assert grids(books.conn) == {"82": "312.00", "59": "42.00", "72": "42.00"}


@pytest.mark.parametrize("paid", [False, True], ids=["counterparty-rule", "booking"])
def test_mixed_use_deduction_follows_each_invoice_date(books, paid):
    entity = books.unknown if paid else books.supplier
    lines = [("0.21", "100.00", "21.00", "82")]
    before = books.doc("purchase_invoice", lines, entity=entity, on="2026-07-31")
    after = books.doc("purchase_invoice", lines, entity=entity, on="2026-08-01")
    if paid:
        # Both settled after the change. The earlier invoice keeps its full deduction.
        _paid(books.conn, 1, "2026-08-10", "6100", "121.00", before)
        _paid(books.conn, 2, "2026-08-11", "6100", "121.00", after)
    set_vat_deductibility(
        books.conn,
        "6100",
        Decimal("0.50"),
        effective_from="2026-08-01",
        basis="Half business use from August",
        username="tester",
    )

    assert grids(books.conn) == {"82": "210.50", "59": "31.50", "72": "31.50"}
    for grid, expected in (
        ("59", {before: Decimal("21.00"), after: Decimal("10.50")}),
        ("82", {before: Decimal("100.00"), after: Decimal("110.50")}),
    ):
        items = vat_grid_detail(books.conn, *Q3, grid)
        assert {item.document_id: item.grid_contribution for item in items} == expected


def test_reverse_charge_purchase_is_also_declared_by_nature(books):
    books.doc("purchase_invoice", [("0", "1000.00", "0", "88")], entity=books.eu_supplier)
    # n° 149/162: every incoming operation is in 81-83; 88 + 55, deducted in 59.
    assert grids(books.conn) == {"82": "1000.00", "88": "1000.00", "55": "210.00", "59": "210.00"}


def test_purchase_credit_notes(books):
    books.doc("purchase_invoice", [("0.21", "400.00", "84.00", "82")], entity=books.supplier)
    books.doc("purchase_invoice", [("0", "1000.00", "0", "88")], entity=books.eu_supplier)
    books.doc(
        "credit_note_purchase_reversal",
        [("0.21", "50.00", "10.50", "82")],
        entity=books.supplier,
    )
    books.doc(
        "credit_note_purchase_reversal", [("0", "100.00", "0", "88")], entity=books.eu_supplier
    )
    result = grids(books.conn)
    # n° 163/171: deducted from 82 and also declared in 85 (84 for 88); VAT in 63.
    assert result["82"] == "1250.00"  # 400 + 1000 - 50 - 100
    assert result["88"] == "900.00"
    assert (result["85"], result["84"], result["63"]) == ("50.00", "100.00", "10.50")
    # n° 230: no VAT on a reverse-charge credit note; deduction back in 61, VAT paid in 62.
    assert (result["61"], result["62"]) == ("21.00", "21.00")


def test_credit_notes_beyond_the_quarter_purchases_leave_the_grid_at_zero(books):
    books.doc(
        "credit_note_purchase_reversal",
        [("0.21", "80.00", "16.80", "82")],
        entity=books.supplier,
    )
    result = prepare_return(books.conn, *Q3)
    assert result.grids["82"] == Decimal("0")
    assert result.grids["85"] == Decimal("80.00")
    assert result.unabsorbed == {"82": Decimal("80.00")}
    assert any(w.code == "credit_notes_exceed_purchases" for w in result.warnings)


def test_balance_in_favour_of_the_company_goes_to_72(books):
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")])
    books.doc("purchase_invoice", [("0.21", "1000.00", "210.00", "83")], entity=books.supplier)
    result = prepare_return(books.conn, *Q3)
    assert (result.grids["71"], result.grids["72"]) == (Decimal("0"), Decimal("189.00"))


def test_regularisations_go_to_61_and_62(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    reg = add_regularisation(
        books.conn,
        *Q3,
        grid="61",
        amount=Decimal("15.00"),
        basis="sale of 2026-Q2 omitted",
        username="tester",
    )
    assert grids(books.conn)["61"] == "15.00"
    assert grids(books.conn)["71"] == "225.00"
    delete_regularisation(books.conn, reg.id, reason="recorded twice", username="tester")
    assert "61" not in grids(books.conn)
    actions = [
        r["action"]
        for r in books.conn.execute(
            "SELECT action FROM audit_log WHERE entity_type = 'vat_regularisation' ORDER BY id"
        )
    ]
    assert actions == ["create", "delete"]


# ---------------------------------------------------------------------------
# What counts: the invoice basis
# ---------------------------------------------------------------------------


def test_an_unpaid_invoice_counts_and_a_paid_one_counts_once(books):
    paid = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")], entity=books.customer)
    books.doc("sale_invoice", [("0.21", "500.00", "105.00", "03")], entity=books.customer)
    entry_id = create_journal_entry(
        books.conn,
        "2026-10-05",
        "OD",
        "Paid",
        [
            JournalEntryLine("550", Decimal("1210"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("1210")),
        ],
    )
    books.conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '1210.00', '2026-10-05')",
        (entry_id, paid),
    )
    result = prepare_return(books.conn, *Q3)
    assert result.grids["03"] == Decimal("1500.00")  # both, the paid one once
    assert any(w.code == "link_vat_date" for w in result.warnings)


def test_what_is_not_counted(books):
    first = books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")])
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], duplicate_of=first)
    pending = books.doc("sale_invoice", [("0.21", "70.00", "14.70", "03")], addressee=None)
    unknown = books.doc(
        "purchase_invoice", [("0.21", "60.00", "12.60", "82")], entity=books.unknown
    )
    result = prepare_return(books.conn, *Q3)
    assert result.grids["03"] == Decimal("100.00")
    blockers = {(b.code, b.document_id) for b in result.blockers}
    assert ("pending_addressee", pending) in blockers
    assert ("no_rate", unknown) in blockers
    assert any(w.code == "duplicate" for w in result.warnings)


def test_duplicate_warning_names_differing_document_numbers(books):
    first = books.doc(
        "purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier
    )
    second = books.doc(
        "purchase_invoice",
        [("0.21", "100.00", "21.00", "82")],
        entity=books.supplier,
        duplicate_of=first,
    )
    books.conn.execute("UPDATE documents SET document_number = 'INV-100' WHERE id = ?", (first,))
    books.conn.execute("UPDATE documents SET document_number = 'INV-101' WHERE id = ?", (second,))
    result = prepare_return(books.conn, *Q3)
    dup_warnings = [w for w in result.warnings if w.code == "duplicate"]
    assert len(dup_warnings) == 1
    assert "INV-101" in dup_warnings[0].message and "INV-100" in dup_warnings[0].message


def test_a_zero_rate_sale_without_its_grid_blocks(books):
    doc = books.doc("sale_invoice", [("0", "100.00", "0", "03")])
    assert ("zero_rate_sale_grid", doc) in {
        (b.code, b.document_id) for b in prepare_return(books.conn, *Q3).blockers
    }


def test_foreign_currency_at_the_rate_of_the_document_date(books):
    books.conn.execute(
        "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source)"
        " VALUES ('USD', 'EUR', '2026-08-14', '0.9000', 'ECB')"
    )
    books.doc(
        "purchase_invoice",
        [("0", "100.00", "0", "87")],
        entity=books.eu_supplier,
        currency="USD",
    )
    stale = books.doc(
        "purchase_invoice",
        [("0", "100.00", "0", "87")],
        entity=books.eu_supplier,
        currency="USD",
        on="2026-09-30",
    )
    result = prepare_return(books.conn, *Q3)
    assert result.grids["87"] == Decimal("90.00")
    assert result.grids["56"] == Decimal("18.90")
    assert ("fx", stale) in {(b.code, b.document_id) for b in result.blockers}


def test_payroll_documents_are_left_to_the_wage_records(books):
    books.conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)",
        (str(books.supplier),),
    )
    books.doc("purchase_invoice", [("0.21", "200.00", "42.00", "82")], entity=books.supplier)
    assert grids(books.conn) == {}


def test_grid_detail_is_made_of_the_contributions(books):
    first = books.doc(
        "purchase_invoice", [("0.21", "200.00", "42.00", "82")], entity=books.supplier
    )
    books.doc("purchase_invoice", [("0", "1000.00", "0", "88")], entity=books.eu_supplier)
    items = vat_grid_detail(books.conn, 2026, 3, "82")
    assert sorted(i.grid_contribution for i in items) == [Decimal("200.00"), Decimal("1000.00")]
    assert first in {i.document_id for i in items}


# ---------------------------------------------------------------------------
# The mode
# ---------------------------------------------------------------------------


def test_quarters_before_the_start_keep_the_payment_linked_engine(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")], on="2026-05-10")
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    assert compute_vat_return(books.conn, 2026, 2).grids["03"] == Decimal("0")  # unpaid
    assert compute_vat_return(books.conn, 2026, 3).grids["03"] == Decimal("1000.00")


def test_a_company_without_the_mode_is_untouched(db_conn):
    b = Books(db_conn)
    b.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    assert filing_mode(db_conn) is None
    vat_return = compute_vat_return(db_conn, 2026, 3)
    assert vat_return.grids["03"] == Decimal("0")  # payment-linked: unpaid is absent
    assert "72" not in vat_return.grids  # the existing grid set


def test_enabling_is_audited_and_refused_over_a_closed_year(db_conn):
    Books(db_conn)
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json,"
        " trial_balance_json, vat_snapshots_json)"
        " VALUES (2026, '2027-01-02', '{}', '{}', '[]', '[]')"
    )
    with pytest.raises(ValidationError, match="2026 is closed"):
        enable_vat_filing(db_conn, start="2026-Q3", basis="test", username="tester")
    mode = enable_vat_filing(db_conn, start="2027-Q1", basis="takes over", username="tester")
    assert mode.start == (2027, 1)
    row = db_conn.execute(
        "SELECT changes FROM audit_log"
        " WHERE entity_type = 'company_info' AND entity_id = 'vat_filing'"
    ).fetchone()
    assert json.loads(row["changes"])["vat_filing_start"]["new"] == "2027-Q1"


def test_a_filed_quarter_takes_no_regularisation(books):
    books.conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data)"
        " VALUES ('quarter', 2026, 3, '2026-10-20', '{\"71\": \"10.00\"}')"
    )
    with pytest.raises(ValidationError, match="is filed"):
        add_regularisation(
            books.conn, *Q3, grid="62", amount=Decimal("5.00"), basis="x", username="tester"
        )


def test_zero_rate_sale_lines_keep_their_grid_only_in_the_mode():
    line = [{"vat_rate": "0", "base_amount": "100", "vat_amount": "0", "vat_grid_code": "47"}]
    assert (
        validate_vat_lines([dict(line[0])], document_type="sale_invoice")[0]["vat_grid_code"]
        == "46"
    )  # forced, as for every company until now
    kept = validate_vat_lines(
        [dict(line[0])], document_type="sale_invoice", keep_zero_rate_sale_grid=True
    )
    assert kept[0]["vat_grid_code"] == "47"
    with pytest.raises(ValidationError, match="names its grid"):
        validate_vat_lines(
            [{**line[0], "vat_grid_code": "03"}],
            document_type="sale_invoice",
            keep_zero_rate_sale_grid=True,
        )


def test_the_start_never_moves_over_a_closed_year_or_a_regularised_quarter(books):
    """Moving the start later is refused over a closed year or a regularised quarter."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    add_regularisation(
        books.conn, *Q3, grid="61", amount=Decimal("5.00"), basis="omitted", username="tester"
    )
    with pytest.raises(ValidationError, match="Komptine regularised 2026-Q3"):
        enable_vat_filing(books.conn, start="2026-Q4", basis="later", username="tester")
    books.conn.execute("DELETE FROM vat_regularisations")
    books.conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, balance_sheet_json, pnl_json,"
        " trial_balance_json, vat_snapshots_json)"
        " VALUES (2026, '2027-03-01', '{}', '{}', '[]', '[]')"
    )
    with pytest.raises(ValidationError, match="2026 is closed"):
        enable_vat_filing(books.conn, start="2027-Q1", basis="later", username="tester")
    assert filing_mode(books.conn).start == Q3
    assert compute_vat_return(books.conn, *Q3).grids["03"] == Decimal("1000.00")
    # The same start again changes nothing, closed year or not.
    assert enable_vat_filing(books.conn, start="2026-Q3", basis="again", username="t").start == Q3


def _filed_elsewhere(
    conn, year, period, period_type="quarter", grids='{"71": "0.00"}', filed_on="2026-01-20"
):
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data)"
        " VALUES (?, ?, ?, ?, ?)",
        (period_type, year, period, filed_on, grids),
    )


def test_the_start_comes_after_the_last_return_filed_outside_komptine(db_conn):
    """A quarter filed outside Komptine is never recomputed: the start comes after it."""
    Books(db_conn)
    _filed_elsewhere(db_conn, 2026, 3)
    # the not-filed marker (no date, no grids): no obstacle
    _filed_elsewhere(db_conn, 2026, 4, grids="{}", filed_on="")
    for start in ("2026-Q3", "2026-Q2"):
        with pytest.raises(ValidationError, match="2026-Q3 was filed outside Komptine"):
            enable_vat_filing(db_conn, start=start, basis="takes over", username="tester")
    mode = enable_vat_filing(db_conn, start="2026-Q4", basis="next", username="tester")
    assert mode.start == (2026, 4)


def test_a_monthly_filer_or_another_regime_is_refused(db_conn):
    Books(db_conn)
    _filed_elsewhere(db_conn, 2026, 2)
    _filed_elsewhere(db_conn, 2026, 7, period_type="month")
    with pytest.raises(ValidationError, match="2026-07, is monthly"):
        enable_vat_filing(db_conn, start="2026-Q4", basis="x", username="tester")
    db_conn.execute("DELETE FROM vat_submissions")
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_regime', 'mixed')")
    with pytest.raises(ValidationError, match="VAT regime is mixed"):
        enable_vat_filing(db_conn, start="2026-Q4", basis="x", username="tester")


def test_a_regularisation_goes_only_to_a_quarter_komptine_prepares(books):
    """A regularisation before the start (or without the mode) is refused: no return reads it."""
    with pytest.raises(ValidationError, match="does not prepare the return of 2026-Q2"):
        add_regularisation(
            books.conn, 2026, 2, grid="61", amount=Decimal("210.00"), basis="x", username="t"
        )
    books.conn.execute("DELETE FROM company_info WHERE key LIKE 'vat_filing%'")
    with pytest.raises(ValidationError, match="does not prepare the return of 2026-Q3"):
        add_regularisation(
            books.conn, *Q3, grid="62", amount=Decimal("50.00"), basis="x", username="t"
        )
    assert books.conn.execute("SELECT COUNT(*) FROM vat_regularisations").fetchone()[0] == 0


def test_a_zero_rate_sale_forced_to_46_before_the_mode_waits_for_its_grid(db_conn):
    """An export recorded before `vat enable-filing` is not taken as confirmed on grid 46."""
    b = Books(db_conn)
    [line] = validate_vat_lines(
        [{"vat_rate": "0", "base_amount": "5000.00", "vat_amount": "0", "vat_grid_code": "47"}],
        document_type="sale_invoice",
        keep_zero_rate_sale_grid=filing_mode(db_conn) is not None,  # as every write path
    )
    assert line["vat_grid_code"] == "46"
    export = b.doc("sale_invoice", [("0", "5000.00", "0", "46")], on="2026-07-10")
    # Switched on within the same second as the line was written: still before it.
    enable_vat_filing(db_conn, start="2026-Q3", basis="files with komptine now", username="t")
    blocked = prepare_return(db_conn, *Q3)
    [issue] = blocked.blockers
    assert (issue.code, issue.document_id) == ("zero_rate_grid_unconfirmed", export)
    assert f"PUT /documents/{export}/vat-lines" in issue.message
    assert blocked.grids["46"] == Decimal("0")
    # An hour later the human confirms: the document's VAT lines saved again, naming the
    # grid. The new line reuses the old line's id; it is written after the switch.
    db_conn.execute(
        "UPDATE audit_log SET created_at = datetime(created_at, '-1 hour') WHERE action = 'enable'"
    )
    db_conn.execute("DELETE FROM document_vat_lines WHERE document_id = ?", (export,))
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
        " vat_grid_code) VALUES (?, '0', '5000.00', '0', '47')",
        (export,),
    )
    confirmed = prepare_return(db_conn, *Q3)
    assert confirmed.blockers == [] and confirmed.grids["47"] == Decimal("5000.00")


def test_a_company_with_the_mode_from_the_start_has_no_forced_46(books):
    books.doc("sale_invoice", [("0", "200.00", "0", "46")])  # written under the mode
    assert grids(books.conn) == {"46": "200.00"}


def _account(conn, code, label, kind):
    if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
        add_account(conn, code, label, kind)


def _od(conn, day, lines, doc_id, amount):
    """An OD entry linked to its document (entry_document_links), like a purchase on credit."""
    entry = create_journal_entry(
        conn, day, "OD", "od", [JournalEntryLine(a, Decimal(d), Decimal(c)) for a, d, c in lines]
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, ?, ?)",
        (entry, doc_id, amount, day),
    )


def _paid(conn, tx, day, account, amount, doc_id):
    """A booked bank payment of ``amount`` on ``account``, allocated to the document."""
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount,"
        " counterparty_name, bank_ref, import_batch, account_code)"
        " VALUES (?, 'BE00', ?, ?, ?, 'X', ?, 'b', '550')",
        (tx, day, day, f"-{amount}", f"R{tx}"),
    )
    entry = create_journal_entry(
        conn,
        day,
        "FIN",
        "pay",
        [
            JournalEntryLine(account, Decimal(amount), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal(amount)),
        ],
        bank_transaction_id=tx,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount,"
        " journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx, doc_id, amount, entry),
    )


@pytest.fixture
def cars(books):
    """A car (2410, VAT 35 % deductible) and a machine bought in the EU (2300, grid 86)."""
    for code, label, kind in (
        ("2300", "Machines", "asset"),
        ("2410", "Voitures", "asset"),
        ("406", "Acomptes versés", "asset"),
        ("440", "Fournisseurs", "liability"),
    ):
        _account(books.conn, code, label, kind)
    books.dealer = create_entity(books.conn, "Garage SA").id
    books.maker = create_entity(books.conn, "Maschinen GmbH").id
    books.car = books.doc(
        "purchase_invoice", [("0.21", "25000.00", "5250.00", "83")], entity=books.dealer
    )
    books.machine = books.doc("purchase_invoice", [("0", "1000.00", "0", "86")], entity=books.maker)
    return books


def test_a_purchase_booked_by_od_on_class_2_takes_the_rule_or_blocks(cars):
    """OD 2410/440 takes the car's rule; OD 2300/440 puts the purchase on grid 86, not 82."""
    _od(cars.conn, "2026-08-15", [("2410", "30250.00", "0"), ("440", "0", "30250.00")],
        cars.car, "30250.00")  # fmt: skip
    _od(cars.conn, "2026-08-15", [("2300", "1000.00", "0"), ("440", "0", "1000.00")],
        cars.machine, "1000.00")  # fmt: skip
    blocked = {(b.code, b.document_id) for b in prepare_return(cars.conn, *Q3).blockers}
    assert blocked == {("no_rate", cars.car), ("no_rate", cars.machine)}
    add_rule(cars.conn, entity_id=cars.dealer, account_code="2410")
    add_rule(cars.conn, entity_id=cars.maker, account_code="2300")
    assert grids(cars.conn) == {
        "83": "29412.50",  # 25,000 + the 65 % of 5,250 not deducted, + the machine's 1,000
        "86": "1000.00",
        "55": "210.00",
        "59": "2047.50",  # 1,837.50 (35 %) + 210.00
        "72": "1837.50",
    }


def test_a_deposit_on_406_carries_no_deductibility(cars):
    """A 30 % deposit on 406 plus the balance on 2410: the balance's account sets the 35 %."""
    cars.conn.execute("DELETE FROM document_vat_lines WHERE document_id = ?", (cars.machine,))
    cars.conn.execute("DELETE FROM documents WHERE id = ?", (cars.machine,))
    _paid(cars.conn, 1, "2026-07-01", "406", "9075.00", cars.car)
    _paid(cars.conn, 2, "2026-08-20", "2410", "21175.00", cars.car)
    result = prepare_return(cars.conn, *Q3)
    assert result.grids["59"] == Decimal("1837.50")  # 35 %, the balance's account
    assert result.grids["83"] == Decimal("28412.50")


def test_a_purchase_settled_on_440_only_takes_its_rule(books):
    _account(books.conn, "440", "Fournisseurs", "liability")
    meal = books.doc(
        "purchase_invoice", [("0.12", "100.00", "12.00", "82")], entity=books.restaurant
    )
    _paid(books.conn, 1, "2026-08-20", "440", "112.00", meal)
    assert grids(books.conn) == {"82": "112.00"}  # the rule's 6130: no deduction


def test_every_reverse_charge_names_its_21_percent_assumption(books):
    """Co-contracting work at 6 % is computed at 21 % (56 = 59 = 210.00), with a warning."""
    work = books.doc("purchase_invoice", [("0", "1000.00", "0", "87")], entity=books.supplier)
    result = prepare_return(books.conn, *Q3)
    assert result.grids["56"] == Decimal("210.00")
    [warning] = [w for w in result.warnings if w.code == "reverse_charge_rate"]
    assert warning.document_id == work and "6 % or 12 %" in warning.message


# ---------------------------------------------------------------------------
# CLI and API
# ---------------------------------------------------------------------------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    import sqlite3

    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    b = Books(seed)
    b.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    b.doc("purchase_invoice", [("0.21", "60.00", "12.60", "82")], entity=b.unknown)
    seed.commit()
    seed.close()
    # komptine.db last: a module first imported by monkeypatch while komptine.db is already
    # patched would bind the fake at import, and "restore" the fake after the test.
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.cli.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    return _connect


def _stored(conn, **values):
    """Quarters as a version that did not check them stored them (or PUT /company-info)."""
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_filing', 'quarter')"
    )
    for key, value in values.items():
        conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))
    conn.commit()


@pytest.mark.parametrize("stored", ["1900-Q4", "9999-Q2", "Q3 2026"])
def test_a_stored_quarter_that_no_longer_reads_is_repaired(db_conn, stored):
    """Stored before the writers checked the year, or as given by the company-info route:
    every writer read the mode first and refused, so none could correct it. The repair
    checks the new quarters on their own, and is audited with the value it replaces."""
    from komptine.vat_filing import disable_vat_filing, end_vat_filing, repair_vat_filing

    _stored(db_conn, vat_filing_start=stored)
    for write in (
        lambda: enable_vat_filing(db_conn, start="2026-Q1", basis="fix", username="t"),
        lambda: end_vat_filing(db_conn, from_quarter="2027-Q1", basis="fix", username="t"),
        lambda: disable_vat_filing(db_conn, basis="fix", username="t"),
    ):
        with pytest.raises(ValidationError, match="komptine vat repair-filing"):
            write()

    with pytest.raises(ValidationError, match="a VAT year from"):
        repair_vat_filing(db_conn, start="1900-Q4", end=None, basis="fix", username="t")
    mode = repair_vat_filing(
        db_conn, start="2026-Q1", end=None, basis="we file from 2026", username="t"
    )
    db_conn.commit()
    assert filing_mode(db_conn) == mode and mode.start == (2026, 1)
    changes = json.loads(
        db_conn.execute(
            "SELECT changes FROM audit_log WHERE action = 'repair' AND entity_id = 'vat_filing'"
        ).fetchone()["changes"]
    )
    assert changes["vat_filing_start"] == {"old": stored, "new": "2026-Q1"}
    with pytest.raises(ValidationError, match="nothing to repair"):
        repair_vat_filing(db_conn, start="2026-Q2", end=None, basis="fix", username="t")


def test_the_repair_never_moves_a_closed_year_or_a_quarter_komptine_prepared(db_conn):
    """1900-Q4 covered every quarter: a closed 2024 keeps its figures, and a quarter
    komptine regularised stays its own. A start that leaves both as they were is taken."""
    from komptine.vat_filing import repair_vat_filing
    from komptine.year_close import close_year

    books = Books(db_conn)
    enable_vat_filing(db_conn, start="2024-Q1", basis="test company", username="t")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2024-05-10")
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="t", force_warnings=True)
    reg = add_regularisation(
        db_conn, 2025, 3, grid="61", amount=Decimal("10.00"), basis="a correction", username="t"
    )
    db_conn.commit()
    _stored(db_conn, vat_filing_start="1900-Q4")

    with pytest.raises(ValidationError, match="would change closed year 2024"):
        repair_vat_filing(db_conn, start="2025-Q1", end=None, basis="fix", username="t")
    db_conn.rollback()
    with pytest.raises(ValidationError, match="regularised 2025-Q3"):
        repair_vat_filing(db_conn, start="2024-Q1", end="2025-Q3", basis="fix", username="t")
    repair_vat_filing(db_conn, start="2024-Q1", end=None, basis="fix", username="t")
    db_conn.commit()
    assert filing_mode(db_conn).start == (2024, 1)
    assert reg.id


def test_the_repair_never_moves_a_year_closed_under_the_value_it_replaces(db_conn):
    """2024 filed on the invoice basis from 2024-Q1, closed and deposited; its start then
    overwritten with a value that does not read. Repaired to 2025-Q1, the unpaid May sale
    left 2024-Q2 (54 from 21.00 to 0): the repair is judged against every closed year's
    snapshot and undone; repaired to 2024-Q1, 2024 reads as frozen and it goes through."""
    from komptine.vat_filing import repair_vat_filing
    from komptine.year_close import close_year, integrity_check, mark_bnb_filed

    books = Books(db_conn)
    enable_vat_filing(db_conn, start="2024-Q1", basis="test company", username="t")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2024-05-10")
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="t", force_warnings=True)
    mark_bnb_filed(db_conn, 2024, "t")
    _stored(db_conn, vat_filing_start="Q1 2024")

    with pytest.raises(ValidationError, match="BNB-filed year 2024"):
        repair_vat_filing(db_conn, start="2025-Q1", end=None, basis="fix", username="t")
    db_conn.rollback()
    stored = db_conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_filing_start'"
    ).fetchone()["value"]
    assert stored == "Q1 2024"

    repair_vat_filing(db_conn, start="2024-Q1", end=None, basis="fix", username="t")
    db_conn.commit()
    assert compute_vat_return(db_conn, 2024, 2).grids["54"] == Decimal("21.00")
    assert integrity_check(db_conn, 2024)["is_clean"]


def test_the_repair_never_moves_a_deposited_year_that_has_no_snapshot(db_conn):
    """2023 and 2024 are one exercise, deposited with 2024's snapshot alone. Repaired to
    2024-Q1, the May 2023 sale left its quarter (54 from 21.00 to 0) with 2024 clean: 2023
    has nothing that shows what it was filed with, so the repair is refused. The way out:
    the deposit withdrawn, the repair made, 2023 closed and the exercise filed again."""
    from komptine.vat_filing import repair_vat_filing
    from komptine.year_close import (
        close_year,
        integrity_check,
        mark_bnb_filed,
        withdraw_bnb_filing,
    )

    books = Books(db_conn)
    db_conn.execute(
        "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2023, 2024]]')"
    )
    enable_vat_filing(db_conn, start="2023-Q1", basis="test company", username="t")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2023-05-10")
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="t", force_warnings=True)
    mark_bnb_filed(db_conn, 2024, "t")
    _stored(db_conn, vat_filing_start="Q1 2023")

    with pytest.raises(ValidationError, match="BNB-filed year 2023 has no snapshot"):
        repair_vat_filing(db_conn, start="2024-Q1", end=None, basis="fix", username="t")
    db_conn.rollback()
    stored = db_conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_filing_start'"
    ).fetchone()["value"]
    assert stored == "Q1 2023"

    withdraw_bnb_filing(db_conn, 2024, "t")
    db_conn.commit()
    repair_vat_filing(db_conn, start="2023-Q1", end=None, basis="fix", username="t")
    db_conn.commit()
    close_year(db_conn, 2023, closed_by="t", force_warnings=True)
    mark_bnb_filed(db_conn, 2024, "t")
    db_conn.commit()
    assert compute_vat_return(db_conn, 2023, 2).grids["54"] == Decimal("21.00")
    assert integrity_check(db_conn, 2023)["is_clean"] and integrity_check(db_conn, 2024)["is_clean"]


def test_a_repair_whose_audit_fails_leaves_nothing_behind(connect, monkeypatch):
    """The setting, its check against the closed years and its audit row are one write: an
    audit row that cannot be written leaves the stored value as it was, even through the
    CLI, whose connection is closed without a commit."""
    import komptine.vat_filing as vat_filing

    conn = connect()
    _stored(conn, vat_filing_start="1900-Q4")
    conn.close()

    def failing(*args, **kwargs):
        raise RuntimeError("the audit log is full")

    monkeypatch.setattr(vat_filing, "log_audit", failing)
    result = CliRunner().invoke(
        main,
        ["vat", "repair-filing", "--start", "2026-Q1", "--basis", "fix", "--username", "t"],
    )
    assert result.exit_code != 0

    conn = connect()
    stored = conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_filing_start'"
    ).fetchone()["value"]
    repairs = conn.execute("SELECT COUNT(*) FROM audit_log WHERE action = 'repair'").fetchone()[0]
    conn.close()
    assert (stored, repairs) == ("1900-Q4", 0)


def test_a_monthly_company_removes_a_mode_that_does_not_read(db_conn):
    """A monthly company with « vat_filing = quarter » stored as given: disabling read the
    mode first and failed, the repair asks for quarterly returns. The mode under which
    nothing was recorded is removed, audited; once a quarter is recorded it is repaired."""
    from komptine.vat_filing import disable_vat_filing, repair_vat_filing

    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_regime', 'monthly')")
    _stored(db_conn, vat_filing_start="Q1 2026")
    with pytest.raises(ValidationError, match="repair-filing --disable"):
        disable_vat_filing(db_conn, basis="fix", username="t")
    with pytest.raises(ValidationError, match="takes no quarter"):
        repair_vat_filing(
            db_conn, start="2026-Q1", end=None, basis="fix", username="t", disable=True
        )

    assert (
        repair_vat_filing(
            db_conn, start=None, end=None, basis="monthly returns", username="t", disable=True
        )
        is None
    )
    db_conn.commit()
    assert filing_mode(db_conn) is None
    changes = json.loads(
        db_conn.execute("SELECT changes FROM audit_log WHERE action = 'repair'").fetchone()[0]
    )
    assert changes["vat_filing"] == {"old": "quarter", "new": None}
    assert changes["vat_filing_start"] == {"old": "Q1 2026", "new": None}


def test_a_recorded_quarter_keeps_the_mode_it_was_recorded_under(db_conn):
    from komptine.vat_filing import repair_vat_filing

    enable_vat_filing(db_conn, start="2025-Q1", basis="test company", username="t")
    add_regularisation(
        db_conn, 2025, 3, grid="61", amount=Decimal("10.00"), basis="a correction", username="t"
    )
    db_conn.commit()
    _stored(db_conn, vat_filing_start="Q1 2025")
    with pytest.raises(ValidationError, match="regularised 2025-Q3: those returns stay"):
        repair_vat_filing(db_conn, start=None, end=None, basis="fix", username="t", disable=True)


def test_a_filing_that_ends_before_it_starts_is_repaired(db_conn):
    """Start 2026-Q3 and end 2026-Q1, both stored as given: each reads, the mode did, and no
    writer could correct it. The mode now says it does not read, and the repair takes it."""
    from komptine.vat_filing import repair_vat_filing

    _stored(db_conn, vat_filing_start="2026-Q3", vat_filing_end="2026-Q1")
    with pytest.raises(ValidationError, match="does not come after vat_filing_start 2026-Q3"):
        filing_mode(db_conn)
    repair_vat_filing(db_conn, start="2026-Q1", end="2026-Q3", basis="fix", username="t")
    db_conn.commit()
    assert filing_mode(db_conn).end == (2026, 3)


@pytest.mark.parametrize(
    "stored, accepted",
    [("1900-Q4", True), ("Q1 2024", False)],
    ids=["read-as-stored", "unreadable"],
)
def test_a_difference_already_there_holds_no_repair_up(db_conn, stored, accepted):
    """A deposited 2024 differs from its snapshot already (50.00 on the balance sheet). A
    start written like a quarter is read as stored before the repair: the difference was
    there, the repair passes, and one that moves 2024 is still refused. A start that does
    not read at all gives nothing to compare: the snapshot itself is the judge."""
    from komptine.vat_filing import repair_vat_filing
    from komptine.year_close import close_year, mark_bnb_filed

    books = Books(db_conn)
    enable_vat_filing(db_conn, start="2024-Q1", basis="test company", username="t")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2024-05-10")
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="t", force_warnings=True)
    mark_bnb_filed(db_conn, 2024, "t")
    sheet = json.loads(
        db_conn.execute(
            "SELECT balance_sheet_json FROM year_snapshots WHERE year = 2024"
        ).fetchone()[0]
    )
    sheet["total_assets"] = str(Decimal(str(sheet["total_assets"])) + Decimal("50.00"))
    db_conn.execute(
        "UPDATE year_snapshots SET balance_sheet_json = ? WHERE year = 2024", (json.dumps(sheet),)
    )
    _stored(db_conn, vat_filing_start=stored)

    with pytest.raises(ValidationError, match="would change BNB-filed year 2024"):
        repair_vat_filing(db_conn, start="2025-Q1", end=None, basis="fix", username="t")
    db_conn.rollback()
    if accepted:
        repair_vat_filing(db_conn, start="2024-Q1", end=None, basis="fix", username="t")
        db_conn.commit()
        assert filing_mode(db_conn).start == (2024, 1)
    else:
        with pytest.raises(ValidationError, match="balance sheet total_assets"):
            repair_vat_filing(db_conn, start="2024-Q1", end=None, basis="fix", username="t")


@pytest.mark.parametrize("stored", ["1900-Q4", "Q3 2023"], ids=["read-as-stored", "unreadable"])
def test_a_quarter_holding_days_of_a_deposited_year_keeps_its_engine(db_conn, stored):
    """A company closing on 31 May: April and May 2024 are in the deposited exercise 2024,
    and 2024-Q2, which holds them, in exercise 2025, not closed. Repaired to 2024-Q3, or the
    mode removed, the unpaid May sale left 2024-Q2 (54 from 21.00 to 0) with 2024's snapshot
    clean. The quarter keeps its engine, as the other writers keep it; a start that does not
    read says nothing of it, so the repair waits while it holds the deposited year's days."""
    from komptine.company import set_company
    from komptine.vat_filing import repair_vat_filing
    from komptine.year_close import close_year, mark_bnb_filed

    set_company(db_conn, {"financial_year_end": "05-31"}, username="t", basis="statutes")
    books = Books(db_conn)
    enable_vat_filing(db_conn, start="2023-Q3", basis="test company", username="t")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2024-05-10")
    db_conn.commit()
    close_year(db_conn, 2024, closed_by="t", force_warnings=True)
    mark_bnb_filed(db_conn, 2024, "t")
    _stored(db_conn, vat_filing_start=stored)

    for start, disable in (("2024-Q3", False), (None, True)):
        with pytest.raises(ValidationError, match="2024-Q2 holds days of BNB-filed year 2024"):
            repair_vat_filing(
                db_conn, start=start, end=None, basis="fix", username="t", disable=disable
            )
        db_conn.rollback()
    if stored == "1900-Q4":
        repair_vat_filing(db_conn, start="2023-Q3", end=None, basis="fix", username="t")
        db_conn.commit()
        assert compute_vat_return(db_conn, 2024, 2).grids["54"] == Decimal("21.00")
    else:
        with pytest.raises(ValidationError, match="Withdraw the BNB filing first"):
            repair_vat_filing(db_conn, start="2023-Q3", end=None, basis="fix", username="t")


def test_the_cli_removes_a_mode_that_does_not_read(connect):
    conn = connect()
    _stored(conn, vat_filing_start="Q1 2026")
    conn.close()
    result = CliRunner().invoke(
        main, ["vat", "repair-filing", "--disable", "--basis", "monthly", "--username", "t"]
    )
    assert result.exit_code == 0, result.output
    assert "is removed" in result.output


def test_the_cli_repairs_the_filing(connect):
    conn = connect()
    _stored(conn, vat_filing_start="1900-Q4")
    conn.close()
    result = CliRunner().invoke(
        main,
        [
            "vat",
            "repair-filing",
            "--start",
            "2026-Q1",
            "--basis",
            "we file from 2026",
            "--username",
            "t",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "from 2026-Q1" in result.output


@pytest.mark.parametrize("quarter", ["0000-Q1", "1900-Q4", "9999-Q2"])
def test_a_quarter_outside_the_vat_years_is_refused(db_conn, quarter):
    """Well formed but no VAT year: refused as such, never a crash (HTTP 500)."""
    from komptine.vat_filing import end_vat_filing

    with pytest.raises(ValidationError, match="a VAT year from"):
        enable_vat_filing(db_conn, start=quarter, basis="test", username="t")
    enable_vat_filing(db_conn, start="2026-Q1", basis="test", username="t")
    with pytest.raises(ValidationError, match="a VAT year from"):
        end_vat_filing(db_conn, from_quarter=quarter, basis="test", username="t")


def test_the_api_answers_400_for_such_a_quarter(connect):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as client:
        answer = client.post("/vat/filing-mode", json={"start": "0000-Q1", "basis": "new"})
    assert answer.status_code == 400, answer.text
    assert "a VAT year from" in answer.json()["detail"]


def test_cli(connect):
    runner = CliRunner()
    assert "filed outside Komptine" in runner.invoke(main, ["vat", "filing-mode"]).output
    enabled = runner.invoke(
        main,
        ["vat", "enable-filing", "--start", "2026-Q3", "--basis", "new", "--username", "t"],
    )
    assert enabled.exit_code == 0, enabled.output
    shown = runner.invoke(main, ["vat", "return", "--period", "2026-Q3"])
    assert "Grid 03:      1000.00" in shown.output
    assert "! no_rate:" in shown.output
    reg = runner.invoke(
        main,
        [
            "vat", "regularise", "--period", "2026-Q3", "--grid", "62", "--amount", "12.60",
            "--basis", "deduction of an invoice of 2026-Q2", "--username", "t",
        ],
    )  # fmt: skip
    assert reg.exit_code == 0, reg.output
    assert (
        "Grid 62:        12.60"
        in runner.invoke(main, ["vat", "return", "--period", "2026-Q3"]).output
    )
    stop = ["vat", "disable-filing", "--basis", "the accountant files", "--username", "t"]
    refused = runner.invoke(main, stop)
    assert refused.exit_code != 0 and "keeps doing so" in refused.output  # a regularisation
    runner.invoke(main, ["vat", "drop-regularisation", "1", "--reason", "x", "--username", "t"])
    stopped = runner.invoke(main, stop)
    assert stopped.exit_code == 0, stopped.output
    assert "no longer prepares the VAT returns (it did from 2026-Q3)" in stopped.output
    assert "filed outside Komptine" in runner.invoke(main, ["vat", "filing-mode"]).output


def test_api(connect):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as client:
        off = {"enabled": False, "start": None, "end": None}
        assert client.get("/vat/filing-mode").json() == off
        assert client.get("/vat/prepare?year=2026&quarter=3").status_code == 409
        enabled = client.post("/vat/filing-mode", json={"start": "2026-Q3", "basis": "new"})
        assert enabled.json() == {"enabled": True, "start": "2026-Q3", "end": None}
        prepared = client.get("/vat/prepare?year=2026&quarter=3").json()
        assert prepared["grids"]["03"] == "1000.00"
        assert [b["code"] for b in prepared["blockers"]] == ["no_rate"]
        reg = client.post(
            "/vat/regularisations",
            json={"period": "2026-Q3", "grid": "61", "amount": "5.00", "basis": "omitted sale"},
        )
        assert reg.status_code == 201, reg.text
        assert client.get("/vat/return?year=2026&period=3").json()["grids"]["61"] == "5.00"
        gone = client.request(
            "DELETE", f"/vat/regularisations/{reg.json()['id']}", json={"reason": "duplicate"}
        )
        assert gone.status_code == 200
        stopped = client.request("DELETE", "/vat/filing-mode", json={"basis": "accountant"})
        assert stopped.json() == off | {"ended": "2026-Q3"}
        assert client.get("/vat/filing-mode").json() == off
        no_basis = client.request("DELETE", "/vat/filing-mode", json={"basis": " "})
        assert no_basis.status_code == 400


# ---------------------------------------------------------------------------
# A period is checked before any loop over quarters: the reads
# a lecteur token reaches expand the quarters from the start, or from year_from
# to year_to, one item and one query per quarter.
# ---------------------------------------------------------------------------


def _no_quarter_loop(monkeypatch):
    """Make both quarter loops fail the test if a call reaches them."""
    import komptine.vat
    import komptine.vat_filing

    def reached(*_args, **_kwargs):
        raise AssertionError("a quarter loop ran over an unchecked period")

    monkeypatch.setattr(komptine.vat, "_iter_quarters", reached)
    monkeypatch.setattr(komptine.vat_filing, "_covered_quarters", reached)


def test_check_vat_period_bounds():
    import datetime

    from komptine.vat import check_vat_period

    today = datetime.date(2026, 11, 21)
    for year, period, period_type in (
        (1971, 1, "quarter"),
        (2031, 4, "quarter"),
        (2026, 12, "month"),
    ):
        check_vat_period(year, period, period_type, today=today)
    for year, period, period_type in (
        (1970, 4, "quarter"),  # before Belgian VAT
        (2032, 1, "quarter"),  # more than five years ahead
        (999999, 1, "quarter"),
        (2026, 0, "quarter"),
        (2026, 5, "quarter"),
        (2026, 13, "month"),
        (2026, 1, "year"),
    ):
        with pytest.raises(ValidationError):
            check_vat_period(year, period, period_type, today=today)


@pytest.mark.parametrize("year", [999999, 1000, -5])
def test_an_out_of_range_year_is_refused_before_the_quarters_are_expanded(books, monkeypatch, year):
    from komptine.vat import reconcile, reconciliation_summary
    from komptine.vat_filing import record_filing

    _no_quarter_loop(monkeypatch)
    calls = (
        lambda: prepare_return(books.conn, year, 1),
        lambda: compute_vat_return(books.conn, year, 1),
        lambda: reconcile(books.conn, year, 1),
        lambda: reconciliation_summary(books.conn, year_to=year),
        lambda: reconciliation_summary(books.conn, year_from=year),
        lambda: record_filing(
            books.conn,
            year,
            1,
            filed_on="2026-10-20",
            xml_sha256="0" * 64,
            reference=None,
            username="tester",
            today=datetime.date(2026, 10, 20),
        ),
    )
    for call in calls:
        with pytest.raises(ValidationError, match="year"):
            call()


def test_the_loops_check_their_own_bound():
    from komptine.vat import _iter_quarters
    from komptine.vat_filing import FilingMode, _covered_quarters

    with pytest.raises(ValidationError):
        _iter_quarters(2025, 1, 999999, 4)
    with pytest.raises(ValidationError):
        _covered_quarters(FilingMode(start=(2026, 3), end=None), 999999, 1)
    assert _iter_quarters(2025, 4, 2026, 1) == [(2025, 4), (2026, 1)]


# --- a link's VAT date under the invoice basis ------------------------------------------


def test_a_link_under_the_invoice_basis_takes_the_invoices_own_date(linked_world):
    """The return deducts an invoice at its date; the books read its link on that date too.

    With 6120 deductible at 50 % from 2026-07-01, a June invoice linked to a July entry with a
    July VAT date put 10.50 on 411 while the return of 2026-Q2 deducted 21.00.
    """
    from komptine.accounts import set_vat_deductibility
    from komptine.journal import expand_entry_vat, get_journal_entry
    from tests.test_closed_year_never_moves import document, entry

    conn, client = linked_world
    document(conn, "p1", "2026-06-20", "121.00")
    july = entry(conn, "2026-07-05", [("6120", "121.00", "0"), ("550", "0", "121.00")])
    # No filing mode yet: the link's date is free, as for any company whose accountant files.
    free = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert free.status_code == 201, free.text
    client.request(
        "DELETE", f"/journal/entries/{july}/link-document/p1", json={"reason": "relinked"}
    )

    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    own = conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'other')")
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('own_entity_id', ?)",
        (str(own.lastrowid),),
    )
    conn.execute("UPDATE documents SET addressee_entity_id = ?", (own.lastrowid,))
    set_vat_deductibility(
        conn, "6120", Decimal("0.5"), effective_from="2026-07-01", basis="mixed use", username="t"
    )
    conn.commit()

    refused = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert refused.status_code == 400, refused.text
    assert "vat_date 2026-06-20" in refused.json()["detail"]
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-06-20"},
    )
    assert linked.status_code == 201, linked.text
    conn.commit()

    expanded = expand_entry_vat(conn, get_journal_entry(conn, july))
    on_411 = sum(
        (ln.debit - ln.credit for ln in expanded.lines if ln.account_code.startswith("411")),
        Decimal("0"),
    )
    assert on_411 == prepare_return(conn, 2026, 2).grids["59"] == Decimal("21.00")


def _a_july_rule_and_a_purchase(conn, day):
    """6120 deductible at 50 % from 2026-07-01; a purchase of 100.00 + 21.00 dated ``day``."""
    from komptine.accounts import set_vat_deductibility
    from tests.test_closed_year_never_moves import document, entry

    own = conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'other')")
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('own_entity_id', ?)",
        (str(own.lastrowid),),
    )
    set_vat_deductibility(
        conn, "6120", Decimal("0.5"), effective_from="2026-07-01", basis="mixed use", username="t"
    )
    document(conn, "p1", day, "121.00")
    conn.execute("UPDATE documents SET addressee_entity_id = ?", (own.lastrowid,))
    conn.commit()
    return entry(conn, "2026-07-05", [("6120", "121.00", "0"), ("550", "0", "121.00")])


def _blocked_by_the_rate(conn, quarter) -> bool:
    return "link_vat_rate" in {b.code for b in prepare_return(conn, 2026, quarter).blockers}


def test_an_invoice_redated_after_its_link_blocks_the_return(linked_world):
    """Linked with its own date, then dated otherwise: the books and the return part."""
    conn, client = linked_world
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    july = _a_july_rule_and_a_purchase(conn, "2026-07-05")
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert linked.status_code == 201, linked.text
    assert not _blocked_by_the_rate(conn, 3)

    moved = client.patch("/documents/p1", json={"document_date": "2026-06-20"})
    assert moved.status_code == 200, moved.text
    conn.commit()
    assert _blocked_by_the_rate(conn, 2)


def test_a_link_made_before_the_filing_mode_blocks_the_return(linked_world):
    """Free before komptine files, the VAT date must then agree with the return's rate."""
    conn, client = linked_world
    july = _a_july_rule_and_a_purchase(conn, "2026-06-20")
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert linked.status_code == 201, linked.text
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    conn.commit()

    result = prepare_return(conn, 2026, 2)
    (blocker,) = [b for b in result.blockers if b.code == "link_vat_rate"]
    assert blocker.document_id == "p1" and "2026-06-20" in str(blocker.message)


def _file_quarter(conn, quarter, filed_on, refund=None):
    """Export 2026-Q``quarter``, then record its filing from that very file."""
    import hashlib

    from komptine.vat_filing import export_return, record_filing
    from tests.synthetic import valid_vat

    for key, value in (
        ("name", "Exemple SRL"),
        ("vat_number", valid_vat(1)),
        ("address_street", "Rue de l'Exemple 1"),
        ("address_postal", "1000"),
        ("address_city", "Bruxelles"),
        ("address_country", "BE"),
        ("contact_email", "compta@example.org"),
        ("contact_phone", "+32 2 000 00 00"),
    ):
        conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))
    xml, _ = export_return(
        conn,
        2026,
        quarter,
        refund=refund,
        client_listing_nihil=None,
        username="t",
        today=datetime.date.fromisoformat(filed_on),
    )
    digest = hashlib.sha256(xml).hexdigest()
    conn.execute("UPDATE vat_exports SET exported_at = ?", (f"{filed_on} 08:00:00",))
    record_filing(
        conn,
        2026,
        quarter,
        xml_sha256=digest,
        filed_on=filed_on,
        reference=None,
        username="t",
        today=datetime.date.fromisoformat(filed_on),
    )
    conn.commit()


def test_a_late_invoice_redated_after_its_link_blocks_the_next_return(linked_world):
    """Q2 filed; linked on 5 July at 50 %, then dated 20 June (100 %): Q3 declares it late,
    at its own date's rate, while the books deduct half."""
    conn, client = linked_world
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    july = _a_july_rule_and_a_purchase(conn, "2026-07-05")
    _file_quarter(conn, 1, "2026-04-20")
    _file_quarter(conn, 2, "2026-07-20")
    q2 = dict(prepare_return(conn, 2026, 2).grids)
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert linked.status_code == 201, linked.text
    moved = client.patch("/documents/p1", json={"document_date": "2026-06-20"})
    assert moved.status_code == 200, moved.text
    conn.commit()

    result = prepare_return(conn, 2026, 3)
    assert result.late_documents == ["p1"]
    (blocker,) = [b for b in result.blockers if b.code == "link_vat_rate"]
    assert blocker.document_id == "p1" and "2026-06-20" in str(blocker.message)
    assert prepare_return(conn, 2026, 2).grids == q2  # the filed quarter keeps its figures


def test_a_correction_of_a_purchase_linked_at_another_rate_blocks_the_next_return(linked_world):
    """Declared in the filed Q2 at its own date; its link now reads 5 July (50 %) and its VAT
    was corrected: the grid 62 correction would deduct at 100 %, the books at half."""
    conn, client = linked_world
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    july = _a_july_rule_and_a_purchase(conn, "2026-06-20")
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-06-20"},
    )
    assert linked.status_code == 201, linked.text
    _file_quarter(conn, 1, "2026-04-20")
    _file_quarter(conn, 2, "2026-07-20", refund=False)
    # A link the check did not see when Q2 was filed (written by an older version).
    conn.execute("UPDATE entry_document_links SET vat_date = '2026-07-05'")
    conn.execute(
        "UPDATE document_vat_lines SET base_amount = '200.00', vat_amount = '42.00'"
        " WHERE document_id = 'p1'"
    )
    conn.execute("UPDATE documents SET amount_incl_vat = '242.00' WHERE id = 'p1'")
    conn.commit()

    result = prepare_return(conn, 2026, 3)
    assert "p1" in result.corrections
    (blocker,) = [b for b in result.blockers if b.code == "link_vat_rate"]
    assert blocker.document_id == "p1"


def test_a_filed_invoice_redated_before_the_first_prepared_quarter_blocks(linked_world):
    """komptine prepares from Q3: filed there at 50 % (July), then dated 20 June (100 %),
    before its first quarter. Q4 reverses the 10.50 while the books keep it on 411."""
    conn, client = linked_world
    enable_vat_filing(conn, start="2026-Q3", basis="komptine files", username="t")
    july = _a_july_rule_and_a_purchase(conn, "2026-07-05")
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert linked.status_code == 201, linked.text
    _file_quarter(conn, 3, "2026-10-20", refund=False)
    moved = client.patch("/documents/p1", json={"document_date": "2026-06-20"})
    assert moved.status_code == 200, moved.text
    conn.commit()

    result = prepare_return(conn, 2026, 4)
    assert "p1" in result.corrections
    (blocker,) = [b for b in result.blockers if b.code == "link_vat_rate"]
    assert blocker.document_id == "p1" and "2026-06-20" in str(blocker.message)


@pytest.mark.parametrize(
    "grid, blocks", [("OTHER", False), ("87", True)], ids=["vat-neutral", "reverse-charge"]
)
def test_a_vat_neutral_purchase_never_blocks_on_its_link_rate(linked_world, grid, blocks):
    """Only lines outside the return at 0 VAT: no rate can move it. A reverse charge (0 %
    stored, the VAT due derived) is not neutral and is still checked."""
    conn, client = linked_world
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    july = _a_july_rule_and_a_purchase(conn, "2026-07-05")
    conn.execute(
        "UPDATE document_vat_lines SET vat_rate = '0', base_amount = '121.00', vat_amount = '0',"
        " vat_grid_code = ? WHERE document_id = 'p1'",
        (grid,),
    )
    conn.commit()
    linked = client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    assert linked.status_code == 201, linked.text
    moved = client.patch("/documents/p1", json={"document_date": "2026-06-20"})
    assert moved.status_code == 200, moved.text
    conn.commit()

    assert _blocked_by_the_rate(conn, 2) is blocks


def test_a_link_at_another_date_with_the_same_rate_only_warns(linked_world):
    conn, client = linked_world
    july = _a_july_rule_and_a_purchase(conn, "2026-07-02")
    client.post(
        f"/journal/entries/{july}/link-document",
        json={"document_id": "p1", "vat_date": "2026-07-05"},
    )
    enable_vat_filing(conn, start="2026-Q1", basis="komptine files", username="t")
    conn.commit()
    assert not _blocked_by_the_rate(conn, 3)


@pytest.fixture
def linked_world(tmp_path, monkeypatch):
    """The books of the closed-year tests, in a file database reached by the API."""
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.accounts import add_account
    from komptine.api import create_app
    from komptine.db import init_db
    from tests.synthetic import fake_iban

    db_file = tmp_path / "linked.db"

    def connect():
        c = sqlite3.connect(str(db_file))
        c.row_factory = sqlite3.Row
        return c

    conn = connect()
    init_db(conn)
    for code, label, kind in (("550", "Bank", "asset"), ("6120", "Supplies", "expense")):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            add_account(conn, code, label, kind)
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (fake_iban(1),),
    )
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'supplier')")
    conn.commit()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for module in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{module}.get_connection", connect)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield conn, client
    conn.close()
