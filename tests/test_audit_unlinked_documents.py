"""A supplier's year with far more unused documents than bank transactions is flagged
(a readiness check)."""

from __future__ import annotations

from komptine.audit import _check_unlinked_documents_outnumber_bank_txs, run_audit
from komptine.doctor import _AUDIT_STEP

_CHECK = _check_unlinked_documents_outnumber_bank_txs


def _entity(conn, name):
    return conn.execute("INSERT INTO entities (name) VALUES (?)", (name,)).lastrowid


def _doc(
    conn,
    doc_id,
    entity_id,
    date,
    *,
    doc_type="purchase_invoice",
    void=0,
    excluded=0,
    duplicate_of=None,
):
    conn.execute(
        "INSERT INTO documents (id, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, composite_hash, "
        "source_file, is_void, not_invoice_or_assimilated, duplicate_of, entity_id) "
        "VALUES (?, ?, 'Alpha NV', ?, ?, '100', '21', '121', ?, 'f.pdf', ?, ?, ?, ?)",
        (
            doc_id,
            doc_type,
            f"INV-{doc_id}",
            date,
            f"h{doc_id}",
            void,
            excluded,
            duplicate_of,
            entity_id,
        ),
    )


def _docs(conn, entity_id, year, count, prefix="d"):
    for i in range(count):
        _doc(conn, f"{prefix}{year}-{i}", entity_id, f"{year}-0{1 + i % 9}-15")


def _tx(conn, tx_id, entity_id, date):
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "import_batch, bank_ref, entity_id) VALUES (?, 'BE00TEST', ?, ?, '-121', 'b', ?, ?)",
        (tx_id, date, date, f"ref{tx_id}", entity_id),
    )


def _statements(conn, *years):
    """One bank transaction with nobody in each year: the statements cover it."""
    for year in years:
        _tx(conn, 900 + year % 100, None, f"{year}-07-01")


def test_a_supplier_year_without_payments_is_named(db_conn):
    _statements(db_conn, 2025)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2025, 5)
    check = _CHECK(db_conn)
    assert check.passed is False
    assert check.severity == "warning"
    assert "2025 Alpha NV: 5 unlinked document(s), 0 bank transaction(s)" in check.details
    assert check.years == ["2025"]


def test_the_threshold_is_five_documents_and_three_times_the_transactions(db_conn):
    _statements(db_conn, 2025)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2025, 4)
    assert _CHECK(db_conn).passed  # four documents are not enough

    beta = _entity(db_conn, "Beta BV")
    _docs(db_conn, beta, 2025, 5, prefix="b")
    _tx(db_conn, 1, beta, "2025-02-01")
    _tx(db_conn, 2, beta, "2025-03-01")
    assert _CHECK(db_conn).passed  # five documents, two payments: 5 < 3 x 2

    _doc(db_conn, "beta-6", beta, "2025-04-15")
    check = _CHECK(db_conn)  # six documents, two payments: 6 >= 3 x 2
    assert check.passed is False
    assert "2025 Beta BV: 6 unlinked document(s), 2 bank transaction(s)" in check.details


def test_documents_a_payment_or_an_entry_uses_are_left_out(db_conn):
    """Several invoices settled by one transfer are not a finding."""
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2025, 6)
    _tx(db_conn, 1, alpha, "2025-06-30")
    assert _CHECK(db_conn).passed is False  # six unused documents, one payment

    for i in range(3):
        db_conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (1, ?, '121')",
            (f"d2025-{i}",),
        )
    db_conn.execute(
        "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
        "VALUES (1, '2025-12-31', 'OD', 'Paid by the director')"
    )
    for i in (3, 4):
        db_conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, "
            "vat_date) VALUES (1, ?, '121', '2025-12-31')",
            (f"d2025-{i}",),
        )
    assert _CHECK(db_conn).passed  # one unused document left


def test_void_excluded_duplicate_and_other_documents_are_ignored(db_conn):
    _statements(db_conn, 2025)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2025, 4)
    _doc(db_conn, "void", alpha, "2025-05-01", void=1)
    _doc(db_conn, "excluded", alpha, "2025-05-02", excluded=1)
    _doc(db_conn, "copy", alpha, "2025-05-03", duplicate_of="d2025-0")
    _doc(db_conn, "sale", alpha, "2025-05-04", doc_type="sale_invoice")
    _doc(db_conn, "tax", alpha, "2025-05-05", doc_type="tax_govt")
    assert _CHECK(db_conn).passed

    _doc(db_conn, "note", alpha, "2025-05-06", doc_type="credit_note_purchase_reversal")
    assert _CHECK(db_conn).passed is False  # purchase credit notes and receipts count


def test_documents_and_payments_are_compared_within_the_same_year(db_conn):
    _statements(db_conn, 2024)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2024, 5)
    _tx(db_conn, 1, alpha, "2025-01-10")
    _tx(db_conn, 2, alpha, "2025-02-10")
    assert _CHECK(db_conn).years == ["2024"]  # the 2025 payments do not count for 2024
    assert _CHECK(db_conn, 2024).passed is False
    assert _CHECK(db_conn, 2025).passed


def test_a_year_without_any_bank_transaction_is_not_compared(db_conn):
    """Documents dated before the first statement have nothing to be set against."""
    _statements(db_conn, 2024)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2023, 7)
    assert _CHECK(db_conn).passed

    _statements(db_conn, 2023)
    assert _CHECK(db_conn).years == ["2023"]


def test_run_audit_runs_it_and_doctor_places_it_at_step_04(db_conn):
    _statements(db_conn, 2025)
    alpha = _entity(db_conn, "Alpha NV")
    _docs(db_conn, alpha, 2025, 5)
    check = next(
        c for c in run_audit(db_conn, year=2025).checks if c.key == "docs_outnumber_bank_txs"
    )
    assert check.passed is False
    assert check.scope == "annual"
    assert _AUDIT_STEP["docs_outnumber_bank_txs"] == "04"
