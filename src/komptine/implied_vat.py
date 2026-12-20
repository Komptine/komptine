"""Implied VAT: link undocumented bank transactions to documented ones for VAT inheritance.

An implied VAT link means a bank transaction inherits VAT treatment from
a source transaction's document, without needing its own document uploaded.
Used for recurring subscription payments where the VAT breakdown is identical.
It feeds the payment-linked VAT engine only: a return komptine prepares never
counts it (``vat_filing``), since a deduction needs the invoice (art. 3 §1, 1°
AR n°3).
"""

from __future__ import annotations

from decimal import Decimal

from komptine.db import Connection
from komptine.exceptions import KomptineError, ValidationError


def set_implied_vat(
    conn: Connection,
    bank_tx_id: int,
    source_bank_tx_id: int,
) -> None:
    """Link a bank transaction to a source for implied VAT.

    Validates: same entity, exact amount match, same sign, source has
    allocation, target has no allocation, target has no offsets.

    An offset target is rejected because the two explanations double-count:
    the offset declares the target cancelled by another bank transaction,
    while the implied link would still inject the source document's VAT
    (and grid bases) into the target's period at read time.
    """
    if bank_tx_id == source_bank_tx_id:
        raise ValidationError("Cannot link a transaction to itself")

    target = conn.execute(
        "SELECT id, entity_id, amount, tx_date FROM bank_transactions WHERE id = ?",
        (bank_tx_id,),
    ).fetchone()
    if target is None:
        raise KomptineError(f"Bank transaction {bank_tx_id} not found")

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, target["tx_date"])

    source = conn.execute(
        "SELECT id, entity_id, amount FROM bank_transactions WHERE id = ?",
        (source_bank_tx_id,),
    ).fetchone()
    if source is None:
        raise KomptineError(f"Source bank transaction {source_bank_tx_id} not found")

    if target["entity_id"] is None:
        raise ValidationError(f"Target transaction {bank_tx_id} has no entity assigned")
    if source["entity_id"] is None:
        raise ValidationError(f"Source transaction {source_bank_tx_id} has no entity assigned")
    if target["entity_id"] != source["entity_id"]:
        raise ValidationError(
            f"Entity mismatch: target has entity {target['entity_id']}, "
            f"source has entity {source['entity_id']}"
        )

    target_amt = Decimal(str(target["amount"]))
    source_amt = Decimal(str(source["amount"]))
    target_abs = abs(target_amt)
    source_abs = abs(source_amt)
    if target_abs != source_abs:
        raise ValidationError(f"Amount mismatch: target is {target_abs}, source is {source_abs}")
    if (target_amt > 0) != (source_amt > 0):
        raise ValidationError(
            f"Sign mismatch: target is {target_amt}, source is {source_amt}. "
            "A tx can only inherit VAT from a same-direction payment — a refund "
            "cannot inherit a purchase document's VAT."
        )

    offset_row = conn.execute(
        "SELECT 1 FROM bank_transaction_offsets "
        "WHERE bank_transaction_id = ? OR offset_transaction_id = ?",
        (bank_tx_id, bank_tx_id),
    ).fetchone()
    if offset_row is not None:
        raise ValidationError(
            f"Target transaction {bank_tx_id} has offsets; an offset tx cannot "
            "carry implied VAT (the source document's VAT would be counted again "
            "for a cancelled payment). Remove the offset first if the implied "
            "link is the correct explanation."
        )

    source_alloc = conn.execute(
        "SELECT 1 FROM allocations WHERE bank_transaction_id = ?",
        (source_bank_tx_id,),
    ).fetchone()
    if source_alloc is None:
        raise ValidationError(f"Source transaction {source_bank_tx_id} has no allocated document")

    target_alloc = conn.execute(
        "SELECT 1 FROM allocations WHERE bank_transaction_id = ?",
        (bank_tx_id,),
    ).fetchone()
    if target_alloc is not None:
        raise ValidationError(
            f"Target transaction {bank_tx_id} already has an allocated document; "
            "use the allocation instead of implied VAT"
        )

    conn.execute(
        "INSERT OR REPLACE INTO bank_transaction_implied_vat "
        "(bank_transaction_id, source_bank_transaction_id) VALUES (?, ?)",
        (bank_tx_id, source_bank_tx_id),
    )


def clear_implied_vat(conn: Connection, bank_tx_id: int) -> None:
    """Remove the implied VAT link from a bank transaction."""
    tx_row = conn.execute(
        "SELECT tx_date FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    if tx_row:
        from komptine.year_close import check_year_closed_for_date

        check_year_closed_for_date(conn, tx_row["tx_date"])

    result = conn.execute(
        "DELETE FROM bank_transaction_implied_vat WHERE bank_transaction_id = ?",
        (bank_tx_id,),
    )
    if result.rowcount == 0:
        raise KomptineError(f"No implied VAT link found for transaction {bank_tx_id}")


def get_implied_vat(conn: Connection, bank_tx_id: int) -> int | None:
    """Return the source_bank_transaction_id for implied VAT, or None."""
    row = conn.execute(
        "SELECT source_bank_transaction_id FROM bank_transaction_implied_vat "
        "WHERE bank_transaction_id = ?",
        (bank_tx_id,),
    ).fetchone()
    return row["source_bank_transaction_id"] if row else None


def get_eligible_sources(conn: Connection, bank_tx_id: int) -> list[dict]:
    """Find bank transactions eligible as implied VAT sources for a target tx.

    Eligible means: same entity, same amount (incl. sign), has at least one
    allocation. Returns nothing for a target that has offsets — such a target
    would be rejected by :func:`set_implied_vat`.
    """
    target = conn.execute(
        "SELECT entity_id, amount FROM bank_transactions WHERE id = ?",
        (bank_tx_id,),
    ).fetchone()
    if target is None or target["entity_id"] is None:
        return []

    offset_row = conn.execute(
        "SELECT 1 FROM bank_transaction_offsets "
        "WHERE bank_transaction_id = ? OR offset_transaction_id = ?",
        (bank_tx_id, bank_tx_id),
    ).fetchone()
    if offset_row is not None:
        return []

    target_amt = Decimal(str(target["amount"]))
    target_abs = abs(target_amt)

    rows = conn.execute(
        "SELECT bt.id, bt.tx_date, bt.counterparty_name, bt.structured_comm, "
        "bt.amount "
        "FROM bank_transactions bt "
        "WHERE bt.entity_id = ? AND bt.id != ? "
        "AND EXISTS (SELECT 1 FROM allocations a WHERE a.bank_transaction_id = bt.id) "
        "ORDER BY bt.tx_date DESC",
        (target["entity_id"], bank_tx_id),
    ).fetchall()

    eligible = []
    for r in rows:
        amt = Decimal(str(r["amount"]))
        if abs(amt) == target_abs and (amt > 0) == (target_amt > 0):
            eligible.append(
                {
                    "id": r["id"],
                    "tx_date": r["tx_date"],
                    "counterparty_name": r["counterparty_name"],
                    "structured_comm": r["structured_comm"],
                    "amount": str(r["amount"]),
                }
            )
    return eligible
