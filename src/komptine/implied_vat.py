"""Implied VAT: link undocumented bank transactions to documented ones for VAT inheritance.

An implied VAT link means a bank transaction inherits VAT treatment from
a source transaction's document, without needing its own document uploaded.
Used for recurring subscription payments where the VAT breakdown is identical.
It feeds the payment-linked VAT engine only: a return komptine prepares never
counts it (``vat_filing``), since a deduction needs the invoice (art. 3 §1, 1°
AR n°3).

The VAT is recognised at the reader's date, so the documents of the source reach
the year of every movement that reads them. While such a year is closed or
BNB-filed, the source's documents are held: a writer that would unlink one
(:func:`check_source_free`), match another, or replace the reader's own link by
a match (:func:`check_match_free`), void one or change its VAT lines
(:func:`check_document_free`) asks first, and is refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from komptine.db import Connection
from komptine.exceptions import KomptineError, ValidationError
from komptine.locked_years import holds, years_read_through


@dataclass(frozen=True)
class HeldSource:
    """A movement of a closed or BNB-filed year that reads its VAT from a documented one."""

    source_bank_tx_id: int
    bank_tx_id: int
    day: str
    year: int
    lock: str

    def refusal(self, action: str) -> str:
        """The sentence a writer refuses with; ``action`` is what it was about to do."""
        from komptine.year_close import lock_way_out

        return (
            f"Bank transaction {self.source_bank_tx_id} is the source of the implied VAT of"
            f" bank transaction {self.bank_tx_id} ({self.day}), in {self.lock} year"
            f" {self.year}: {action} would change that year's VAT."
            f" {lock_way_out(self.lock, self.year)}"
        )


#: A link's reader with the date its VAT is recognised at: its entry's, or the
#: movement's own while it is not booked.
_READERS = (
    "SELECT iv.bank_transaction_id AS id, iv.source_bank_transaction_id AS source, "
    "COALESCE(je.entry_date, bt.tx_date) AS day "
    "FROM bank_transaction_implied_vat iv "
    "JOIN bank_transactions bt ON bt.id = iv.bank_transaction_id "
    "LEFT JOIN journal_entries je ON je.bank_transaction_id = bt.id "
)


def _first_held(conn: Connection, readers) -> HeldSource | None:
    """The first of ``readers`` (rows of :data:`_READERS`) in a closed or BNB-filed year."""
    from komptine.exercise import load_closing
    from komptine.year_close import year_lock

    closing = load_closing(conn)
    locks: dict[int, str | None] = {}
    for reader in readers:
        year = closing.year_of(reader["day"])
        if year not in locks:
            locks[year] = year_lock(conn, year)
        if locks[year]:
            return HeldSource(reader["source"], reader["id"], reader["day"], year, locks[year])
    return None


def held_by_dependants(conn: Connection, source_bank_tx_id: int) -> HeldSource | None:
    """The first movement of a closed or BNB-filed year that reads its VAT from
    ``source_bank_tx_id``, or None."""
    readers = conn.execute(
        _READERS + "WHERE iv.source_bank_transaction_id = ? ORDER BY day, id",
        (source_bank_tx_id,),
    ).fetchall()
    return _first_held(conn, readers)


def document_refusal(conn: Connection, document_id: str, action: str) -> str | None:
    """Why ``action`` on ``document_id`` is refused — a closed or BNB-filed year reads
    the VAT of a payment it is matched to — or None.

    For a void (the cascade unlinks its payments) and for a change to the
    document's VAT lines or figure fields.
    """
    readers = conn.execute(
        _READERS + "WHERE iv.source_bank_transaction_id IN "
        "(SELECT bank_transaction_id FROM allocations WHERE document_id = ?) "
        "ORDER BY day, id",
        (document_id,),
    ).fetchall()
    held = _first_held(conn, readers)
    return held.refusal(action) if held else None


def check_document_free(conn: Connection, document_id: str, action: str) -> None:
    """Raise the :func:`document_refusal` of ``action``, if any.

    Raises:
        ValidationError: with the reader, its year and the way out.
    """
    refusal = document_refusal(conn, document_id, action)
    if refusal:
        raise ValidationError(refusal)


def check_source_free(conn: Connection, source_bank_tx_id: int, action: str) -> None:
    """Refuse ``action`` — unlinking a document from ``source_bank_tx_id`` — while a
    closed or BNB-filed year reads that movement's VAT.

    Raises:
        ValidationError: with the reader, its year and the way out.
    """
    held = held_by_dependants(conn, source_bank_tx_id)
    if held is not None:
        raise ValidationError(held.refusal(action))


def check_match_free(conn: Connection, bank_tx_id: int, action: str) -> bool:
    """Refuse ``action`` — matching a document to ``bank_tx_id`` — where it would move
    the VAT of a closed or BNB-filed year, and say whether the movement reads a link.

    Two cases, one query. The movement is a source that such a year reads: the
    reader would read the new document too. Or it reads a link itself in such a
    year: a real match supersedes the link, whatever the document carries, and
    the year would lose the VAT it read. Returns True when the movement reads a
    link the caller now supersedes (an open year).

    Raises:
        ValidationError: with the movements, the year and the way out.
    """
    from komptine.year_close import lock_way_out

    links = conn.execute(
        _READERS + "WHERE iv.source_bank_transaction_id = ? OR iv.bank_transaction_id = ? "
        "ORDER BY day, id",
        (bank_tx_id, bank_tx_id),
    ).fetchall()
    held = _first_held(conn, [link for link in links if link["source"] == bank_tx_id])
    if held is not None:
        raise ValidationError(held.refusal(action))
    own = _first_held(conn, [link for link in links if link["id"] == bank_tx_id])
    if own is not None:
        raise ValidationError(
            f"Bank transaction {bank_tx_id} reads its VAT from bank transaction"
            f" {own.source_bank_tx_id} (implied VAT), in {own.lock} year {own.year}:"
            f" {action} would replace that link and withdraw the VAT."
            f" {lock_way_out(own.lock, own.year)}"
        )
    return any(link["id"] == bank_tx_id for link in links)


def _check_reading_entry_open(conn: Connection, bank_tx_id: int) -> None:
    """Refuse an implied link whose reading entry is dated in a closed year.

    The link's VAT is recognised at the date of the movement's entry, which a hand
    entry can date in another year than the movement itself.
    """
    from komptine.year_close import check_year_closed_for_date

    row = conn.execute(
        "SELECT entry_date FROM journal_entries WHERE bank_transaction_id = ?", (bank_tx_id,)
    ).fetchone()
    if row is not None:
        check_year_closed_for_date(conn, row["entry_date"])


def _years_reading_the_movement(
    conn: Connection, bank_tx_id: int, *args, **kwargs
) -> frozenset[int]:
    """The years that read the movement's entry, where the implied VAT is recognised."""
    return years_read_through(conn, bank_tx_ids=[bank_tx_id])


@holds("Taking this movement's VAT from another", years=_years_reading_the_movement)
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
    _check_reading_entry_open(conn, bank_tx_id)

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


@holds("Removing this movement's implied VAT", years=_years_reading_the_movement)
def clear_implied_vat(conn: Connection, bank_tx_id: int) -> None:
    """Remove the implied VAT link from a bank transaction."""
    tx_row = conn.execute(
        "SELECT tx_date FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    if tx_row:
        from komptine.year_close import check_year_closed_for_date

        check_year_closed_for_date(conn, tx_row["tx_date"])
        _check_reading_entry_open(conn, bank_tx_id)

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
