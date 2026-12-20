"""Three rules of the payment-linked VAT computation.

- Two identical VAT lines on one document count twice: the de-duplication key has a
  line id.
- A sale line on a non-VAT grid (TAX, OTHER, WRITEOFF) stays out of the return: it
  does not fall back to its 0 % rate and land in grid 46.
- Once a payroll entity is set, the VAT of a documented payment with no entity stays in
  the trial balance (``bt.entity_id != ?`` is NULL there), as it does in the return.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import JournalEntryLine, create_journal_entry, vat_expansion_adjustments
from komptine.vat import compute_vat_accrual_comparison, compute_vat_return, vat_grid_detail


@pytest.fixture
def books(db_conn):
    for code, label, kind in (
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(db_conn, code, label, kind)
    return db_conn


def _paid_document(conn, tx_id: int, doc_type: str, lines, *, entity_id=None) -> None:
    """A document with its VAT lines, paid by one booked bank transaction in Q1 2025."""
    doc_id = f"doc{tx_id}"
    total = sum((Decimal(base) + Decimal(vat) for _rate, base, vat, _grid in lines), Decimal(0))
    sale = doc_type == "sale_invoice"
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) VALUES (?, ?, ?, 'Alpha NV', ?, '2025-02-01', '0', '0', ?, "
        "'x.pdf', ?)",
        (doc_id, f"ch{tx_id}", doc_type, f"N-{tx_id}", str(total), entity_id),
    )
    for rate, base, vat, grid in lines:
        conn.execute(
            "INSERT INTO document_vat_lines "
            "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
            "VALUES (?, ?, ?, ?, ?)",
            (doc_id, rate, base, vat, grid),
        )
    amount = total if sale else -total
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) "
        "VALUES (?, 'BE', '2025-02-10', '2025-02-10', ?, 'Alpha NV', ?, 'b', '550', ?)",
        (tx_id, str(amount), f"R{tx_id}", entity_id),
    )
    target = "700" if sale else "6110"
    bank_side = (total, Decimal(0)) if sale else (Decimal(0), total)
    entry = create_journal_entry(
        conn,
        "2025-02-10",
        "VEN" if sale else "ACH",
        "Exemple",
        [
            JournalEntryLine("550", *bank_side),
            JournalEntryLine(target, bank_side[1], bank_side[0]),
        ],
        bank_transaction_id=tx_id,
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount, "
        "journal_entry_id) VALUES (?, ?, ?, ?)",
        (tx_id, doc_id, str(total), entry),
    )
    conn.commit()


def test_two_identical_vat_lines_count_twice(books):
    line = ("0.21", "100.00", "21.00", "82")
    _paid_document(books, 1, "purchase_invoice", [line, line])

    grids = compute_vat_return(books, 2025, 1).grids
    assert (grids["82"], grids["59"]) == (Decimal("200.00"), Decimal("42.00"))
    detail = vat_grid_detail(books, 2025, 1, "59")
    assert sum((i.grid_contribution for i in detail), Decimal(0)) == Decimal("42.00")
    (quarter,) = compute_vat_accrual_comparison(books).quarters
    assert quarter.accrual_71 == Decimal("-42.00")  # the two lines' VAT, deducted


def test_non_vat_sale_lines_stay_out_of_grid_46(books):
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

    grids = compute_vat_return(books, 2025, 1).grids
    assert (grids["03"], grids["54"], grids["46"]) == (
        Decimal("100.00"),
        Decimal("21.00"),
        Decimal("0"),
    )
    assert vat_grid_detail(books, 2025, 1, "46") == []
    (quarter,) = compute_vat_accrual_comparison(books).quarters
    assert quarter.accrual_71 == Decimal("21.00")  # 54 only: no base reaches 46 or 71


def test_a_payment_with_no_entity_keeps_its_vat_once_a_payroll_entity_is_set(books):
    books.execute("INSERT INTO entities (id, name, entity_type) VALUES (9, 'Paie', 'supplier')")
    books.execute("INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', '9')")
    line = ("0.21", "100.00", "21.00", "82")
    _paid_document(books, 3, "purchase_invoice", [line])  # no entity: kept
    _paid_document(books, 4, "purchase_invoice", [line], entity_id=9)  # the payroll: excluded

    assert compute_vat_return(books, 2025, 1).grids["59"] == Decimal("21.00")
    _adj, d411, _c411, *_ = vat_expansion_adjustments(
        books, from_date="2025-01-01", to_date="2025-03-31", exclude_ouv=True
    )
    assert d411 == Decimal("21.00")
