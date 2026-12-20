"""Tests for the document addressee (beneficiary) attribute.

The addressee is the entity whose cost or benefit a document represents. It is
nullable on purpose: NULL = "not yet processed", surfaced in the pending-addressee
review queue. See design/documents-and-files.md.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.documents import (
    get_document,
    list_documents_pending_addressee,
    validate_entity_id,
)
from komptine.exceptions import ValidationError


def _insert_entity(conn, entity_id: int, name: str) -> None:
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (?, ?, 'supplier')",
        (entity_id, name),
    )


def _insert_document(
    conn,
    doc_id: str,
    *,
    is_void: int = 0,
    not_invoice_or_assimilated: int = 0,
    addressee_entity_id: int | None = None,
) -> None:
    """Insert a minimal valid purchase document. Money as strings (no floats)."""
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, "
        "is_void, not_invoice_or_assimilated, addressee_entity_id) "
        "VALUES (?, ?, 'purchase_invoice', ?, ?, '2024-03-15', "
        "'1000.00', '210.00', '1210.00', ?, ?, ?, ?)",
        (
            doc_id,
            f"hash-{doc_id}",
            f"Supplier {doc_id}",
            f"DOC-{doc_id}",
            f"{doc_id}.pdf",
            is_void,
            not_invoice_or_assimilated,
            addressee_entity_id,
        ),
    )
    conn.commit()


def test_document_addressee_defaults_to_null(db_conn):
    """A freshly inserted document has no addressee assigned (pending)."""
    _insert_document(db_conn, "a1")
    doc = get_document(db_conn, "a1")
    assert doc is not None
    assert doc.addressee_entity_id is None


def test_set_addressee_via_update_reflected_by_get_document(db_conn):
    """Setting addressee_entity_id through the documents UPDATE path persists."""
    _insert_entity(db_conn, 73, "Own Company NV")
    _insert_document(db_conn, "a2")

    db_conn.execute(
        "UPDATE documents SET addressee_entity_id = ? WHERE id = ?",
        (73, "a2"),
    )
    db_conn.commit()

    doc = get_document(db_conn, "a2")
    assert doc is not None
    assert doc.addressee_entity_id == 73
    # Headline amounts remain Decimal-safe.
    assert doc.amount_incl_vat == Decimal("1210.00")


def test_pending_addressee_lists_only_null_non_void_non_not_invoice(db_conn):
    """The queue returns exactly the documents awaiting an addressee."""
    _insert_entity(db_conn, 73, "Own Company NV")

    # Awaiting: NULL addressee, non-void, real invoice.
    _insert_document(db_conn, "pending1")
    _insert_document(db_conn, "pending2")
    # Already attributed -> not in queue.
    _insert_document(db_conn, "assigned", addressee_entity_id=73)
    # Void -> not in queue (even though NULL).
    _insert_document(db_conn, "voided", is_void=1)
    # Not an invoice / assimilated -> not in queue (even though NULL).
    _insert_document(db_conn, "notinvoice", not_invoice_or_assimilated=1)

    pending = list_documents_pending_addressee(db_conn)
    pending_ids = {d.id for d in pending}
    assert pending_ids == {"pending1", "pending2"}
    assert all(d.addressee_entity_id is None for d in pending)


def test_validate_addressee_rejects_unknown_entity(db_conn):
    """The PATCH-layer validation (validate_entity_id) rejects an invalid id."""
    _insert_document(db_conn, "a3")
    # No entity with id 999 exists.
    with pytest.raises(ValidationError):
        validate_entity_id(db_conn, 999)


def test_validate_addressee_accepts_existing_entity_and_none(db_conn):
    """A real entity id and None both pass validation (None = clear/pending)."""
    _insert_entity(db_conn, 42, "Related Sub SRL")
    # Neither call raises.
    validate_entity_id(db_conn, 42)
    validate_entity_id(db_conn, None)
