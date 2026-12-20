"""Documents dated in the future, before 1990 or unparseably are flagged."""

from __future__ import annotations

from komptine.audit import _check_document_dates_plausible


def _doc(conn, doc_id, date, *, void=0, excluded=0):
    conn.execute(
        "INSERT INTO documents (id, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, composite_hash, "
        "source_file, is_void, not_invoice_or_assimilated) VALUES (?, 'purchase_invoice', "
        "'Acme', ?, ?, '100', '21', '121', ?, 'f.pdf', ?, ?)",
        (doc_id, f"INV-{doc_id}", date, f"h{doc_id}", void, excluded),
    )


def test_plausible_dates_pass(db_conn):
    _doc(db_conn, "a", "2025-03-01")
    _doc(db_conn, "b", "1995-12-31")
    assert _check_document_dates_plausible(db_conn).passed


def test_future_ancient_and_garbled_dates_are_named(db_conn):
    _doc(db_conn, "future", "2999-01-01")
    _doc(db_conn, "ancient", "0025-01-31")
    _doc(db_conn, "garbled", "31/01/2025")
    _doc(db_conn, "fine", "2025-01-31")
    check = _check_document_dates_plausible(db_conn)
    assert check.passed is False
    assert check.severity == "warning"
    assert "3 document(s)" in check.details
    assert "2999-01-01" in check.details and "31/01/2025" in check.details
    assert check.years == ["0025", "2999", "?"]


def test_void_and_excluded_documents_are_ignored(db_conn):
    _doc(db_conn, "v", "2999-01-01", void=1)
    _doc(db_conn, "x", "2999-01-01", excluded=1)
    assert _check_document_dates_plausible(db_conn).passed
