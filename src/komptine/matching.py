"""Bank↔document matching engine and auto-booking."""

from __future__ import annotations

import contextlib
import logging
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from komptine.db import (
    Connection,
    IntegrityError,
    OperationalError,
    Row,
    sql_cents,
    sql_money_sum,
)
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import (
    Closing,
    exercise_end,
    exercise_of,
    exercise_start,
    load_closing,
)
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    delete_journal_entry,
    detect_journal_code,
    payment_document_hold,
)
from komptine.locked_years import hold, holds, years_read_through
from komptine.utils import StructuredComm
from komptine.year_close import (
    bnb_filed_calendar_years,
    check_year_closed_for_date,
    lock_way_out,
    reopen_year,
    year_lock,
)

logger = logging.getLogger("komptine.matching")

_REPORTING_CURRENCY = "EUR"

_CROSS_CURRENCY_RATIO_LO = Decimal("0.60")
_CROSS_CURRENCY_RATIO_HI = Decimal("1.40")


def _amount_key(amount: Decimal) -> str:
    """Scale-normalized string key for amount bucketing.

    Document and bank amounts are stored as TEXT with inconsistent decimal
    scale (the bank importer may write "25000" while the document parser writes
    "25000.00"). Both stringify differently under ``str(Decimal(...))``, so
    numerically-equal amounts would land in different buckets and never match.
    Quantizing to 2 decimal places (money precision) normalizes them.
    """
    return str(amount.quantize(Decimal("0.01")))


def _payroll_entity_id(conn: Connection) -> int | None:
    row = conn.execute("SELECT value FROM company_info WHERE KEY = 'payroll_entity_id'").fetchone()
    return int(row["value"]) if row else None


# Document types that require a specific bank transaction sign.
# Positive bank amount = money in; negative = money out.
_OUTGOING_DOC_TYPES = frozenset({"purchase_invoice", "credit_note_sale_reversal"})
_INCOMING_DOC_TYPES = frozenset({"sale_invoice", "credit_note_purchase_reversal"})


def _sign_compatible(bank_amount: Decimal, document_type: str) -> bool:
    """Check that the bank transaction sign is consistent with the document type."""
    if document_type in _OUTGOING_DOC_TYPES:
        return bank_amount < 0
    if document_type in _INCOMING_DOC_TYPES:
        return bank_amount > 0
    return True


@dataclass(frozen=True)
class MatchCandidate:
    """A proposed match between a bank transaction and a document."""

    bank_tx_id: int
    document_id: str
    amount: Decimal
    strategy: str
    entity_merge: tuple[int, int] | None = None
    match_type: str = "full"  # "full" | "complement" | "replacement"


@dataclass(frozen=True)
class AmbiguousMatch:
    """A bank tx that matched multiple documents by entity+amount."""

    bank_tx_id: int
    document_ids: list[str]
    amount: Decimal


@dataclass(frozen=True)
class AmbiguousMatchReverse:
    """A document that matched multiple bank transactions by entity+amount."""

    document_id: str
    bank_tx_ids: list[int]
    amount: Decimal


@dataclass(frozen=True)
class CounterpartyRule:
    """A counterparty-to-account mapping rule.

    Either entity_id or category must be set (not both).
    Entity rules target a single entity; category rules target all entities with that category.
    """

    id: int
    entity_id: int | None
    entity_name: str | None
    default_account_code: str
    description: str | None
    category: str | None = None
    account_code_incoming: str | None = None
    account_code_outgoing: str | None = None

    def resolve(self, tx_amount: Decimal) -> str:
        """Return account_code for the given transaction amount sign."""
        if tx_amount > 0 and self.account_code_incoming:
            return self.account_code_incoming
        if tx_amount < 0 and self.account_code_outgoing:
            return self.account_code_outgoing
        return self.default_account_code


@dataclass(frozen=True)
class MatchStats:
    """Summary statistics for the match report."""

    bank_booked: int
    bank_unmatched: int
    bank_unmatched_amount: Decimal
    doc_matched: int
    doc_unmatched: int
    doc_unmatched_amount: Decimal


@dataclass
class MatchContext:
    """Pre-fetched data shared across all matching strategies.

    Built once per find_match_candidates() call to avoid repeated DB
    round-trips and redundant parsing (structured comms, dates, amounts).
    """

    # Raw row data
    txs: list[Row]
    docs: list[Row]

    # Indexed lookups
    tx_by_id: dict[int, Row]
    doc_by_id: dict[str, Row]

    # Pre-parsed structured comms (None = absent or unparseable)
    tx_comms: dict[int, StructuredComm | None]
    doc_comms: dict[str, StructuredComm | None]

    # Pre-parsed dates
    tx_dates: dict[int, date]
    doc_dates: dict[str, date]

    # Pre-computed absolute amounts
    tx_abs: dict[int, Decimal]
    doc_abs: dict[str, Decimal]

    # Allocation/offset totals (pre-computed)
    tx_alloc_totals: dict[int, Decimal]
    doc_alloc_totals: dict[str, Decimal]
    offset_sums: dict[int, Decimal]
    edl_totals: dict[str, Decimal]

    # Sets tracking consumed items
    allocated_txs: set[int]
    allocated_docs: set[str]
    seen: set[tuple[int, str]]

    # FX rate cache: (from_ccy, to_ccy, year) -> rate
    fx_rates: dict[tuple[str, str, int], Decimal]

    # Docs indexed by entity for strategies 2/3/4
    docs_by_entity: dict[int, list[Row]]

    # Docs indexed by rounded abs amount for strategies 4/5
    docs_by_amount: dict[str, list[Row]]

    # Entities flagged is_intermediary = 1 (payment processors etc.) — the
    # only ones for which a cross-entity amount+date match is allowed
    intermediary_entities: set[int]

    # Read once per run: years closed / BNB-filed, VAT periods filed
    closed_years: set[int]
    filed_years: set[int]
    #: The company's closing date: the two sets above name exercises.
    closing: Closing
    submitted_vat_periods: set[tuple[str, int, int]]

    def remaining_bank(self, tx_id: int) -> Decimal:
        """Fast remaining bank amount using pre-computed totals."""
        bank_abs = self.tx_abs.get(tx_id, Decimal("0"))
        return bank_abs - self.tx_alloc_totals[tx_id] - self.offset_sums[tx_id]

    def remaining_doc(self, doc_id: str) -> Decimal:
        """Fast remaining doc amount using pre-computed totals.

        FX docs are 1:1 only — any allocation means fully consumed.
        """
        if self.doc_alloc_totals[doc_id] > 0:
            doc_row = self.doc_by_id.get(doc_id)
            if doc_row and (doc_row["currency"] or _REPORTING_CURRENCY) != _REPORTING_CURRENCY:
                return Decimal("0")
        doc_abs = self.doc_abs.get(doc_id, Decimal("0"))
        return doc_abs - self.doc_alloc_totals[doc_id] - self.edl_totals[doc_id]

    def cross_currency_amount_ok(
        self,
        tx_amount: Decimal,
        tx_currency: str,
        doc_amount: Decimal,
        doc_currency: str,
        fiscal_year: int,
    ) -> bool:
        """Amount compatibility check using cached FX rates."""
        if tx_currency == doc_currency:
            return abs(tx_amount - doc_amount) < Decimal("0.01")

        if tx_currency != _REPORTING_CURRENCY and doc_currency != _REPORTING_CURRENCY:
            return False

        try:
            tx_eur = self._to_eur(tx_amount, tx_currency, fiscal_year)
            doc_eur = self._to_eur(doc_amount, doc_currency, fiscal_year)
        except KeyError:
            return False

        if doc_eur == 0:
            return False

        ratio = tx_eur / doc_eur
        return _CROSS_CURRENCY_RATIO_LO <= ratio <= _CROSS_CURRENCY_RATIO_HI

    def _to_eur(self, amount: Decimal, currency: str, year: int) -> Decimal:
        if currency == _REPORTING_CURRENCY:
            return amount
        rate = self.fx_rates[(currency, _REPORTING_CURRENCY, year)]
        return (amount * rate).quantize(Decimal("0.01"))

    @staticmethod
    def comms_conflict(tx_sc: StructuredComm | None, doc_sc: StructuredComm | None) -> bool:
        if tx_sc is None or doc_sc is None:
            return False
        return tx_sc != doc_sc


def _build_match_context(
    conn: Connection,
    *,
    year: int | None = None,
) -> MatchContext:
    """Fetch all data needed for matching in a few bulk queries."""
    # ── Bank transactions ──
    tx_sql = (
        "SELECT id, amount, currency, entity_id, tx_date, structured_comm, "
        "free_comm, counterparty_name, account_code, bank_account "
        "FROM bank_transactions "
        "WHERE (account_code IS NULL OR account_code NOT LIKE '580%') "
    )
    tx_params: list = []
    if year is not None:
        tx_sql += "AND tx_date >= ? AND tx_date <= ? "
        tx_params.extend([exercise_start(conn, year), exercise_end(conn, year)])
    txs = conn.execute(tx_sql, tx_params).fetchall()

    # ── Documents ──
    doc_sql = (
        "SELECT id, composite_hash, amount_incl_vat, currency, entity_id, "
        "structured_comm, document_type, document_date, document_number, "
        "payment_reference, supplier_or_customer "
        "FROM documents "
        "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 AND duplicate_of IS NULL"
    )
    docs = conn.execute(doc_sql).fetchall()

    # ── Pre-parse and index ──
    tx_by_id: dict[int, Row] = {r["id"]: r for r in txs}
    doc_by_id: dict[str, Row] = {r["id"]: r for r in docs}

    tx_comms: dict[int, StructuredComm | None] = {}
    for r in txs:
        tx_comms[r["id"]] = StructuredComm.parse(r["structured_comm"])

    doc_comms: dict[str, StructuredComm | None] = {}
    for r in docs:
        doc_comms[r["id"]] = StructuredComm.parse(r["structured_comm"])

    tx_dates_map: dict[int, date] = {}
    for r in txs:
        tx_dates_map[r["id"]] = date.fromisoformat(r["tx_date"])

    doc_dates_map: dict[str, date] = {}
    for r in docs:
        if r["document_date"]:
            doc_dates_map[r["id"]] = date.fromisoformat(r["document_date"])

    tx_abs: dict[int, Decimal] = {r["id"]: abs(Decimal(r["amount"])) for r in txs}
    doc_abs: dict[str, Decimal] = {r["id"]: abs(Decimal(r["amount_incl_vat"])) for r in docs}

    # ── Allocations (bulk) ──
    alloc_rows = conn.execute(
        "SELECT a.bank_transaction_id, a.document_id, a.allocated_amount, "
        "d.currency AS doc_currency "
        "FROM allocations a "
        "LEFT JOIN documents d ON d.id = a.document_id"
    ).fetchall()
    seen: set[tuple[int, str]] = {(r["bank_transaction_id"], r["document_id"]) for r in alloc_rows}

    tx_alloc_totals: dict[int, Decimal] = defaultdict(Decimal)
    doc_alloc_totals: dict[str, Decimal] = defaultdict(Decimal)
    for r in alloc_rows:
        stored_amount = Decimal(r["allocated_amount"] or "0")
        doc_ccy = r["doc_currency"] or _REPORTING_CURRENCY
        if doc_ccy != _REPORTING_CURRENCY:
            # FX allocation: consumes full bank EUR amount
            effective = tx_abs.get(r["bank_transaction_id"], stored_amount)
        else:
            effective = stored_amount
        tx_alloc_totals[r["bank_transaction_id"]] += effective
        doc_alloc_totals[r["document_id"]] += stored_amount
    # A movement that settles an open item is spent, whole: its entry sits on a trade
    # account, and a document matched to what is left of it would reach no result line.
    for settled_tx, settled_amount in _settlement_totals(conn).items():
        tx_alloc_totals[settled_tx] = max(
            tx_alloc_totals[settled_tx] + settled_amount, tx_abs.get(settled_tx, Decimal("0"))
        )

    # ── Entry document links (for doc remaining) ──
    edl_rows = conn.execute(
        "SELECT document_id, allocated_amount FROM entry_document_links"
    ).fetchall()
    edl_totals: dict[str, Decimal] = defaultdict(Decimal)
    for r in edl_rows:
        edl_totals[r["document_id"]] += Decimal(r["allocated_amount"] or "0")

    # ── Offsets (bulk) ──
    offset_rows = conn.execute(
        "SELECT bank_transaction_id, offset_transaction_id, amount FROM bank_transaction_offsets"
    ).fetchall()
    offset_sums: dict[int, Decimal] = defaultdict(Decimal)
    for r in offset_rows:
        for tid in (r["bank_transaction_id"], r["offset_transaction_id"]):
            offset_sums[tid] += Decimal(r["amount"])

    # ── Compute allocated sets ──
    tx_ids_to_check = set(tx_alloc_totals.keys()) | set(offset_sums.keys())
    allocated_txs: set[int] = set()
    for tid in tx_ids_to_check:
        bank_abs_val = tx_abs.get(tid)
        if bank_abs_val is None:
            continue
        if bank_abs_val - tx_alloc_totals[tid] - offset_sums[tid] <= Decimal("0"):
            allocated_txs.add(tid)

    allocated_docs: set[str] = set()
    for did, alloc_total in doc_alloc_totals.items():
        d_abs = doc_abs.get(did)
        if d_abs is None:
            continue
        # FX docs are 1:1 only — any allocation means fully consumed
        doc_row = doc_by_id.get(did)
        if doc_row and (doc_row["currency"] or _REPORTING_CURRENCY) != _REPORTING_CURRENCY:
            allocated_docs.add(did)
            continue
        if d_abs - alloc_total - edl_totals[did] <= Decimal("0"):
            allocated_docs.add(did)

    # ── Payroll exclusion ──
    payroll_eid = _payroll_entity_id(conn)
    if payroll_eid is not None:
        for r in txs:
            if r["entity_id"] == payroll_eid:
                allocated_txs.add(r["id"])
        for r in docs:
            if r["entity_id"] == payroll_eid:
                allocated_docs.add(r["id"])

    # ── Exclude 580-booked TXs ──
    booked_580 = conn.execute(
        "SELECT DISTINCT je.bank_transaction_id "
        "FROM journal_entries je "
        "JOIN journal_entry_lines tgt ON tgt.entry_id = je.id "
        "  AND tgt.account_code NOT LIKE '55%' "
        "  AND tgt.id = ("
        "    SELECT MIN(jel2.id) FROM journal_entry_lines jel2 "
        "    WHERE jel2.entry_id = je.id AND jel2.account_code NOT LIKE '55%'"
        "  ) "
        "WHERE je.bank_transaction_id IS NOT NULL "
        "AND tgt.account_code LIKE '580%'"
    ).fetchall()
    allocated_txs.update(r["bank_transaction_id"] for r in booked_580)

    # ── FX rate cache ──
    # One row per (pair, year): the latest rate in that year (≈ year-end, the
    # same basis to_reporting_currency uses).  Aggregated server-side: the
    # unbounded whole-table fetch broke the libsql transport at the ~222k rows
    # a full ECB daily history holds (the positions incident),
    # and its last-row-wins scan keyed colliding daily rates nondeterministically.
    fx_rows = conn.execute(
        "SELECT e.from_currency, e.to_currency, e.rate_date, e.rate "
        "FROM exchange_rates e "
        "JOIN (SELECT from_currency f, to_currency t, MAX(rate_date) d "
        "      FROM exchange_rates "
        "      GROUP BY from_currency, to_currency, SUBSTR(rate_date, 1, 4)) latest "
        "ON e.from_currency = latest.f AND e.to_currency = latest.t "
        "AND e.rate_date = latest.d"
    ).fetchall()
    fx_rates: dict[tuple[str, str, int], Decimal] = {}
    for r in fx_rows:
        yr = int(r["rate_date"][:4])
        fx_rates[(r["from_currency"], r["to_currency"], yr)] = Decimal(r["rate"])

    # ── Index docs by entity and by amount ──
    docs_by_entity: dict[int, list[Row]] = defaultdict(list)
    docs_by_amount: dict[str, list[Row]] = defaultdict(list)
    for d in docs:
        if d["entity_id"] is not None:
            docs_by_entity[d["entity_id"]].append(d)
        amt_key = _amount_key(abs(Decimal(d["amount_incl_vat"])))
        docs_by_amount[amt_key].append(d)

    intermediary_rows = conn.execute("SELECT id FROM entities WHERE is_intermediary = 1").fetchall()
    intermediary_entities = {r["id"] for r in intermediary_rows}

    return MatchContext(
        txs=txs,
        docs=docs,
        tx_by_id=tx_by_id,
        doc_by_id=doc_by_id,
        tx_comms=tx_comms,
        doc_comms=doc_comms,
        tx_dates=tx_dates_map,
        doc_dates=doc_dates_map,
        tx_abs=tx_abs,
        doc_abs=doc_abs,
        tx_alloc_totals=tx_alloc_totals,
        doc_alloc_totals=doc_alloc_totals,
        offset_sums=offset_sums,
        edl_totals=edl_totals,
        allocated_txs=allocated_txs,
        allocated_docs=allocated_docs,
        seen=seen,
        fx_rates=fx_rates,
        docs_by_entity=docs_by_entity,
        docs_by_amount=docs_by_amount,
        intermediary_entities=intermediary_entities,
        closing=load_closing(conn),
        closed_years={
            r["year"]
            for r in conn.execute(
                "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
            ).fetchall()
        },
        # Every year of a deposited exercise, as check_document_year_not_filed reads it:
        # what is proposed is what applying it accepts.
        filed_years=set(bnb_filed_calendar_years(conn)),
        submitted_vat_periods=_submitted_vat_period_keys(conn),
    )


def _offset_total_for_tx(conn: Connection, tx_id: int) -> Decimal:
    """Sum of offset amounts where this TX appears on either side."""
    rows = conn.execute(
        "SELECT amount FROM bank_transaction_offsets "
        "WHERE bank_transaction_id = ? OR offset_transaction_id = ?",
        (tx_id, tx_id),
    ).fetchall()
    return sum((Decimal(r["amount"]) for r in rows), Decimal("0"))


def _remaining_bank_amount(conn: Connection, bank_tx_id: int, bank_abs: Decimal) -> Decimal:
    """Return the unallocated portion of a bank transaction's amount.

    Accounts for allocated amounts and offsets. A movement that settles an open item
    has nothing left for a document, whatever it settles: its entry sits on a trade
    account (``_create_allocation`` refuses it for the same reason).
    """
    rows = conn.execute(
        "SELECT a.allocated_amount FROM allocations a WHERE a.bank_transaction_id = ?",
        (bank_tx_id,),
    ).fetchall()
    alloc_total = sum((Decimal(r["allocated_amount"] or "0") for r in rows), Decimal("0"))
    off_total = _offset_total_for_tx(conn, bank_tx_id)
    if _settlement_totals(conn, bank_tx_id):
        return Decimal("0")
    return bank_abs - alloc_total - off_total


def _check_not_settling(conn: Connection, bank_tx_id: int, document_id: str) -> None:
    """Refuse a document on a movement that settles an invoice booked unpaid."""
    if _settlement_totals(conn, bank_tx_id):
        # Its entry sits on a trade account: a document matched to it would be income
        # or a cost with no line on the result, and its VAT read from nothing.
        raise ValidationError(
            f"Bank transaction {bank_tx_id} settles an open item (an invoice booked unpaid):"
            " a movement either settles open items or pays documents on the result, not"
            " both. If it also pays this document, book the document on the trade account"
            " (an entry linked to it), then settle it: komptine year-end settle"
            f" {bank_tx_id} {document_id}"
        )


def _settlement_totals(conn: Connection, bank_tx_id: int | None = None) -> dict[int, Decimal]:
    """What each bank movement gave to open items (``open_item_settlements``).

    A movement that settles an invoice booked unpaid at a closing date is spent as
    much as one matched to a document: no later match may take it. Empty when the
    table is absent, so a hand-built test schema behaves like books with no open item.
    """
    sql = (
        "SELECT bank_transaction_id, amount FROM open_item_settlements "
        "WHERE bank_transaction_id IS NOT NULL"
    )
    params: tuple = ()
    if bank_tx_id is not None:
        sql += " AND bank_transaction_id = ?"
        params = (bank_tx_id,)
    try:
        rows = conn.execute(sql, params).fetchall()
    except OperationalError:
        return {}
    totals: dict[int, Decimal] = defaultdict(Decimal)
    for r in rows:
        totals[r["bank_transaction_id"]] += Decimal(r["amount"])
    return totals


def _remaining_doc_amount(conn: Connection, document_id: str, doc_abs: Decimal) -> Decimal:
    """Return the unallocated portion of a document's gross amount.

    Accounts for bank TX allocations and entry_document_links.
    """
    rows = conn.execute(
        "SELECT allocated_amount FROM allocations WHERE document_id = ?",
        (document_id,),
    ).fetchall()
    alloc_total = sum((Decimal(r["allocated_amount"] or "0") for r in rows), Decimal("0"))
    edl_rows = conn.execute(
        "SELECT allocated_amount FROM entry_document_links WHERE document_id = ?",
        (document_id,),
    ).fetchall()
    edl_total = sum((Decimal(r["allocated_amount"] or "0") for r in edl_rows), Decimal("0"))
    return doc_abs - alloc_total - edl_total


def recalculate_document_allocations(conn: Connection, document_id: str) -> int:
    """Recalculate allocated_amount on all allocations for a document.

    Called after a document's amount_incl_vat changes so that
    allocated amounts stay consistent.  For each allocation,
    sets allocated_amount = min(remaining_bank, remaining_doc),
    processing allocations sequentially so earlier ones are
    accounted for when computing remaining amounts.

    Returns the number of allocations updated.
    """
    doc_row = conn.execute(
        "SELECT amount_incl_vat, currency FROM documents WHERE id = ?",
        (document_id,),
    ).fetchone()
    if doc_row is None:
        return 0

    fx_doc = (doc_row["currency"] or "EUR") != "EUR"
    doc_abs = abs(Decimal(doc_row["amount_incl_vat"]))

    allocs = conn.execute(
        "SELECT a.id, a.bank_transaction_id, a.allocated_amount "
        "FROM allocations a WHERE a.document_id = ? "
        "ORDER BY a.id",
        (document_id,),
    ).fetchall()

    updated = 0
    for alloc in allocs:
        old_amount = Decimal(alloc["allocated_amount"] or "0")
        tx_row = conn.execute(
            "SELECT amount FROM bank_transactions WHERE id = ?",
            (alloc["bank_transaction_id"],),
        ).fetchone()
        bank_abs = abs(Decimal(tx_row["amount"]))
        remaining_bank = _remaining_bank_amount(conn, alloc["bank_transaction_id"], bank_abs)
        # Add back this allocation's effective share (bank_abs for FX, stored for EUR)
        remaining_bank += bank_abs if fx_doc else old_amount

        if fx_doc:
            new_amount = remaining_bank
        else:
            remaining_doc = _remaining_doc_amount(conn, document_id, doc_abs)
            remaining_doc += old_amount  # add back this allocation's current share
            new_amount = min(remaining_bank, remaining_doc)

        new_amount = max(new_amount, Decimal("0"))
        if new_amount != old_amount:
            conn.execute(
                "UPDATE allocations SET allocated_amount = ? WHERE id = ?",
                (str(new_amount), alloc["id"]),
            )
            updated += 1
            logger.info(
                "recalculate_document_allocations: alloc %s updated %s -> %s",
                alloc["id"],
                old_amount,
                new_amount,
            )

    return updated


def check_document_year_not_filed(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    doc_date: str | None,
    tx_date: str,
    *,
    allow_filed_year: bool = False,
) -> None:
    """Block cross-year allocations of a document dated in a BNB-filed year.

    Accrual-basis VAT recognises a directly-allocated document's VAT (and the
    matching P&L net-of-VAT split) at the document's own date, so allocating a
    document dated in a BNB-filed year to a transaction in another (open) year
    retroactively changes the filed year's figures at read time.  Documents
    without a parseable date are not blocked (there is nothing to recognise
    retroactively against).  ``allow_filed_year=True`` skips the check for
    deliberate, documented corrections. A year of a long first exercise is filed
    with it, though the deposit is recorded under its last year: the document's VAT
    return period reads the payment all the same.
    """
    if allow_filed_year:
        return
    closing = load_closing(conn)
    doc_year = closing.year_of(doc_date) if doc_date and doc_date[:4].isdigit() else None
    if doc_year is None:
        return
    tx_year = closing.year_of(tx_date)
    if doc_year != tx_year and doc_year in bnb_filed_calendar_years(conn):
        raise ValidationError(
            f"Document {document_id} is dated {doc_date}, in BNB-filed year "
            f"{doc_year}, while bank transaction {bank_tx_id} is dated {tx_date}: "
            f"allocating would retroactively change year {doc_year}'s filed "
            f"figures (accrual-basis VAT is recognised at the document date). "
            f"Use the allow_filed_year override only for a deliberate correction."
        )


def check_document_year_not_closed(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    doc_date: str | None,
    tx_date: str,
) -> None:
    """Block cross-year allocations of a document dated in a closed (unfiled) year.

    The same hazard as :func:`check_document_year_not_filed`, one step earlier:
    the document's VAT is recognised at its own date, so linking it from a
    payment in another year changes the closed year's figures and its snapshot
    no longer matches. The year is reopened first — by a superuser, with a reason
    (``reopen_closed_year`` on a manual match, or ``reopen_year``) — which a
    BNB-filed year, or one before a filed year, cannot be. A filed document year
    is left to the filed-year check and its override.
    """
    closing = load_closing(conn)
    doc_year = closing.year_of(doc_date) if doc_date and doc_date[:4].isdigit() else None
    if doc_year is None or doc_year == closing.year_of(tx_date):
        return
    if year_lock(conn, doc_year) == "closed":
        raise ValidationError(
            f"Document {document_id} is dated {doc_date}, in closed year {doc_year}, "
            f"while bank transaction {bank_tx_id} is dated {tx_date}: allocating would "
            f"change year {doc_year}'s closed figures (accrual-basis VAT is recognised "
            f"at the document date). A superuser reopens year {doc_year} first "
            f"(reopen_closed_year with a reason)."
        )


def _check_attachment_moves_nothing(
    conn: Connection, bank_tx_id: int, document_id: str, amount: Decimal, tx_date: str
) -> None:
    """Refuse a closed-year attachment that would move the VAT of a document beside it.

    A VAT-neutral document adds nothing of its own. But on a payment booked on
    several accounts the split of the documents is read from their amounts, and a
    newcomer equal to a line takes that line: the invoice already there moves to
    the other accounts, deductible at their rates
    (``journal.attachment_moves_shares``). Nothing is asked in an open year.

    Raises:
        ValidationError: with the year and the way out.
    """
    year = exercise_of(conn, tx_date)
    lock = year_lock(conn, year)
    if not lock:
        return
    from komptine.journal import attachment_moves_shares

    if attachment_moves_shares(conn, bank_tx_id, document_id, amount):
        raise ValidationError(
            f"Bank transaction {bank_tx_id} is booked on several accounts and already "
            f"carries a document: attaching document {document_id} for {amount} would "
            f"change how that document's VAT is spread over those accounts, in {lock} "
            f"year {year}. {lock_way_out(lock, year)}"
        )


def _years_a_match_reaches(
    conn: Connection, bank_tx_id: int, document_id: str, *args, **kwargs
) -> frozenset[int]:
    """The years a match reaches: the document's own, and those that read the payment's entry.

    The document's VAT lands in its own year, and a new document on the entry can
    move the share of the others.
    """
    return years_read_through(conn, bank_tx_ids=[bank_tx_id], document_ids=[document_id])


def _year_the_override_answers_for(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    *args,
    allow_filed_year: bool = False,
    **kwargs,
) -> frozenset[int]:
    """The document's own year, under the filed-year override: the superuser's decision.

    That year alone is not watched. The years after it carry its balances, and a
    locked one among them still refuses the match.
    """
    if not allow_filed_year:
        return frozenset()
    row = conn.execute(
        "SELECT document_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    return frozenset() if row is None else frozenset({exercise_of(conn, row["document_date"])})


def _years_an_unlink_reaches(
    conn: Connection, allocation_id: int, *args, **kwargs
) -> frozenset[int]:
    row = conn.execute(
        "SELECT bank_transaction_id FROM allocations WHERE id = ?", (allocation_id,)
    ).fetchone()
    if row is None:
        return frozenset()
    return years_read_through(conn, bank_tx_ids=[row["bank_transaction_id"]])


@holds(
    "Matching this document to the payment",
    years=_years_a_match_reaches,
    exempt=_year_the_override_answers_for,
)
def _create_allocation(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    amount: Decimal,
    journal_entry_id: int | None = None,
    *,
    allow_filed_year: bool = False,
    allow_closed_year: bool = False,
) -> str | None:
    """Create an allocation linking a bank transaction to a document.

    Supports many-to-many: a bank TX may have multiple documents and
    a document may span multiple bank TXs.  Ceiling checks ensure
    neither side is over-allocated.  Cross-year allocations of documents
    dated in a BNB-filed year are blocked unless ``allow_filed_year``
    (see :func:`check_document_year_not_filed`), and those of documents dated
    in a closed year until it is reopened
    (see :func:`check_document_year_not_closed`).

    ``allow_closed_year`` skips the closed-year block for the bank TX date.
    Callers (``manual_match``) must have verified the document is VAT-neutral
    first (`vat.document_is_vat_neutral`) — a neutral supporting document adds
    no figure of its own. It is still refused where it would move another
    document's (:func:`_check_attachment_moves_nothing`), so the closed
    snapshot stays intact.

    Returns a warning string for cross-currency allocations, or None.
    """
    _fx_warning: str | None = None
    tx_row = conn.execute(
        "SELECT account_code, amount, currency, entity_id, tx_date "
        "FROM bank_transactions WHERE id = ?",
        (bank_tx_id,),
    ).fetchone()

    if tx_row and not allow_closed_year:
        check_year_closed_for_date(conn, tx_row["tx_date"])
    elif tx_row:
        _check_attachment_moves_nothing(conn, bank_tx_id, document_id, amount, tx_row["tx_date"])

    _check_not_settling(conn, bank_tx_id, document_id)

    if tx_row and tx_row["account_code"] and tx_row["account_code"].startswith("580"):
        raise ValidationError(
            f"Bank transaction {bank_tx_id} uses account 580 (internal transfer); "
            "documents cannot be linked to internal transfers"
        )

    if tx_row:
        doc_entity_row = conn.execute(
            "SELECT entity_id, document_date FROM documents WHERE id = ?",
            (document_id,),
        ).fetchone()
        doc_date = doc_entity_row["document_date"] if doc_entity_row else None
        check_document_year_not_filed(
            conn,
            bank_tx_id,
            document_id,
            doc_date,
            tx_row["tx_date"],
            allow_filed_year=allow_filed_year,
        )
        if not allow_closed_year:  # a VAT-neutral attachment moves no figure in any year
            check_document_year_not_closed(
                conn, bank_tx_id, document_id, doc_date, tx_row["tx_date"]
            )
        doc_entity = doc_entity_row["entity_id"] if doc_entity_row else None
        tx_entity = tx_row["entity_id"]
        if doc_entity is None:
            raise ValidationError(
                f"Document {document_id} has no entity; assign an entity before matching"
            )
        if tx_entity is None:
            raise ValidationError(
                f"Bank transaction {bank_tx_id} has no entity; assign an entity before matching"
            )
        if doc_entity != tx_entity:
            either_intermediary = conn.execute(
                "SELECT 1 FROM entities WHERE id IN (?, ?) AND is_intermediary = 1",
                (tx_entity, doc_entity),
            ).fetchone()
            if not either_intermediary:
                raise ValidationError(
                    f"Entity mismatch: bank transaction {bank_tx_id} belongs to "
                    f"entity {tx_entity} but document {document_id} belongs to "
                    f"entity {doc_entity}"
                )

    # Ceiling checks: neither bank TX nor document may be over-allocated.
    doc_row = conn.execute(
        "SELECT amount_incl_vat, currency FROM documents WHERE id = ?",
        (document_id,),
    ).fetchone()
    fx_doc = doc_row and (doc_row["currency"] or _REPORTING_CURRENCY) != _REPORTING_CURRENCY

    if tx_row:
        bank_abs = abs(Decimal(tx_row["amount"]))
        remaining_bank = _remaining_bank_amount(conn, bank_tx_id, bank_abs)
        # FX docs: allocated_amount is the full bank EUR amount — but never more
        # than the TX still has to give. A partial refund offset (e.g. a charge
        # partly refunded) leaves only the net toward the
        # invoice; overriding to the gross made the ceiling check refuse its own
        # amount and no FX document could be matched to an offset TX at all.
        if fx_doc:
            amount = min(bank_abs, remaining_bank)
        tolerance = Decimal("0.01")
        if amount > remaining_bank + tolerance:
            raise ValidationError(
                f"Bank transaction {bank_tx_id} has only {remaining_bank} "
                f"unallocated (of {bank_abs}); cannot allocate {amount}"
            )

    if doc_row and fx_doc:
        # FX documents: 1:1 only — reject if any allocation already exists
        existing = conn.execute(
            "SELECT COUNT(*) AS cnt FROM allocations WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        if existing["cnt"] > 0:
            raise ValidationError(
                f"Foreign-currency document {document_id} already has an allocation; "
                "only 1:1 matching is supported for non-reporting-currency documents"
            )
    elif doc_row:
        doc_abs = abs(Decimal(doc_row["amount_incl_vat"]))
        remaining_doc = _remaining_doc_amount(conn, document_id, doc_abs)
        if amount > remaining_doc + tolerance:
            raise ValidationError(
                f"Document {document_id} has only {remaining_doc} "
                f"unallocated (of {doc_abs}); cannot allocate {amount}"
            )

    # Cross-currency warning
    if tx_row and doc_row:
        tx_currency = tx_row["currency"] or "EUR"
        doc_currency = doc_row["currency"] or "EUR"
        if tx_currency != doc_currency:
            _fx_warning = (
                f"Cross-currency allocation: bank TX {bank_tx_id} "
                f"({tx_currency} {abs(Decimal(tx_row['amount']))}) ↔ document "
                f"{document_id} ({doc_currency} {abs(Decimal(doc_row['amount_incl_vat']))})"
            )

    # Real allocation supersedes implied VAT — clear the link if present. Refused
    # where a closed or BNB-filed year would move: this movement's own (the link it
    # reads there), or the year of a movement that reads this one's documents.
    from komptine.implied_vat import check_match_free

    if check_match_free(conn, bank_tx_id, f"matching document {document_id} to it"):
        conn.execute(
            "DELETE FROM bank_transaction_implied_vat WHERE bank_transaction_id = ?",
            (bank_tx_id,),
        )

    try:
        conn.execute(
            "INSERT INTO allocations "
            "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
            "VALUES (?, ?, ?, ?)",
            (
                bank_tx_id,
                document_id,
                str(amount),
                journal_entry_id,
            ),
        )
    except IntegrityError as e:
        err = str(e).lower()
        if "bank_transaction_id" in err and "document_id" in err:
            msg = (
                f"Allocation already exists for this exact pair: tx={bank_tx_id}, doc={document_id}"
            )
        elif "document_id" in err:
            msg = (
                f"Document {document_id} already has an allocation — "
                "a stale unique-per-document index may be blocking multi-allocation. "
                "Run 'komptine db init' to apply pending migrations."
            )
        else:
            msg = f"Integrity error creating allocation: {e}"
        raise ValidationError(msg) from e

    return _fx_warning


def _match_by_structured_comm(
    ctx: MatchContext,
) -> tuple[list[MatchCandidate], list[AmbiguousMatch], list[dict]]:
    """Strategy 1: Match bank transactions to documents by structured communication.

    Pass 1: exact structured_comm field match (JOIN-style via pre-indexed dicts).
    Pass 2: structured comm digits found as substring in free_comm.

    A structured comm identifies a *pièce* only when it belongs to one document.
    Tax, syndic, telecom and insurance references are permanent payer
    references reprinted on every statement — the SPF VAT OGM built from a
    company's enterprise number sits on every one of its VAT account statements — so a
    reference shared by several live documents is evidence of a correspondence,
    not of which pièce a payment settles.  Such a reference therefore yields an
    :class:`AmbiguousMatch` (never an arbitrary pick), never feeds the
    free-text pass, and warns once per transaction instead of once per pairing.
    """
    matches: list[MatchCandidate] = []
    ambiguous: list[AmbiguousMatch] = []
    warnings: list[dict] = []

    # ── Pass 1: exact structured_comm match ──
    # Index docs by their parsed structured comm digits
    doc_by_comm: dict[str, list[Row]] = defaultdict(list)
    for d in ctx.docs:
        sc = ctx.doc_comms[d["id"]]
        if sc is not None:
            doc_by_comm[sc.digits].append(d)

    for tx in ctx.txs:
        if tx["id"] in ctx.allocated_txs:
            continue
        tx_sc = ctx.tx_comms[tx["id"]]
        if tx_sc is None:
            continue
        doc_rows = doc_by_comm.get(tx_sc.digits, [])
        if not doc_rows:
            continue

        tx_amount = ctx.tx_abs[tx["id"]]
        exact = [d for d in doc_rows if ctx.doc_abs[d["id"]] == tx_amount]
        if len(exact) == 1:
            matches.append(
                MatchCandidate(
                    bank_tx_id=tx["id"],
                    document_id=exact[0]["id"],
                    amount=tx_amount,
                    strategy="structured_comm",
                )
            )
        elif exact:
            ambiguous.append(
                AmbiguousMatch(
                    bank_tx_id=tx["id"],
                    document_ids=[d["id"] for d in exact],
                    amount=tx_amount,
                )
            )
        elif len(doc_rows) == 1:
            doc_row = doc_rows[0]
            warnings.append(
                {
                    "text": (
                        f"Structured comm {tx_sc.formatted}: bank TX {tx['id']} amount "
                        f"{tx_amount} ≠ document {doc_row['id']} amount "
                        f"{ctx.doc_abs[doc_row['id']]} — skipped"
                    ),
                    "bank_tx_id": tx["id"],
                    "document_id": doc_row["id"],
                }
            )
        else:
            warnings.append(
                {
                    "text": (
                        f"Structured comm {tx_sc.formatted} is a recurring reference "
                        f"carried by {len(doc_rows)} open documents (a permanent payer "
                        f"reference, not a pièce number): none matches bank TX "
                        f"{tx['id']} amount {tx_amount} — skipped"
                    ),
                    "bank_tx_id": tx["id"],
                }
            )

    # ── Pass 2: structured comm embedded in free_comm ──
    matched_doc_ids = {m.document_id for m in matches}
    matched_tx_ids = ctx.allocated_txs | {m.bank_tx_id for m in matches}
    ambiguous_tx_ids = {a.bank_tx_id for a in ambiguous}

    remaining_docs = [
        d
        for d in ctx.docs
        if ctx.doc_comms[d["id"]] is not None
        and d["id"] not in matched_doc_ids
        # A reference shared by several documents says nothing about which
        # pièce free text is pointing at.
        and len(doc_by_comm[ctx.doc_comms[d["id"]].digits]) == 1
    ]
    remaining_txs = [
        t
        for t in ctx.txs
        if ctx.tx_comms[t["id"]] is None
        and t["free_comm"]
        and t["id"] not in matched_tx_ids
        and t["id"] not in ambiguous_tx_ids
    ]

    if remaining_docs and remaining_txs:
        for doc in remaining_docs:
            sc = ctx.doc_comms[doc["id"]]
            bare_digits = sc.digits
            slashed = f"{bare_digits[:3]}/{bare_digits[3:7]}/{bare_digits[7:12]}"

            for tx in remaining_txs:
                free = tx["free_comm"]
                if bare_digits not in free and slashed not in free:
                    continue
                tx_amount = ctx.tx_abs[tx["id"]]
                doc_amount = ctx.doc_abs[doc["id"]]
                if tx_amount != doc_amount:
                    warnings.append(
                        {
                            "text": (
                                f"Structured comm {sc.formatted} (in free_comm): "
                                f"bank TX {tx['id']} amount {tx_amount} "
                                f"≠ document {doc['id']} amount {doc_amount} — skipped"
                            ),
                            "bank_tx_id": tx["id"],
                            "document_id": doc["id"],
                        }
                    )
                    continue
                matches.append(
                    MatchCandidate(
                        bank_tx_id=tx["id"],
                        document_id=doc["id"],
                        amount=tx_amount,
                        strategy="structured_comm",
                    )
                )
                matched_tx_ids.add(tx["id"])
                matched_doc_ids.add(doc["id"])
                remaining_txs.remove(tx)
                break

    return matches, ambiguous, warnings


def _match_by_payment_reference(ctx: MatchContext) -> list[MatchCandidate]:
    """Strategy 2: Match documents to bank transactions by payment reference in free comm.

    For each entity, finds unmatched documents that have a payment_reference and
    undocumented bank entries of the same entity whose free_comm contains that reference.
    """
    matches: list[MatchCandidate] = []

    # Index TXs by entity (only those with free_comm, not yet allocated)
    tx_by_entity: dict[int, list[Row]] = defaultdict(list)
    for tx in ctx.txs:
        if tx["id"] not in ctx.allocated_txs and tx["entity_id"] is not None and tx["free_comm"]:
            tx_by_entity[tx["entity_id"]].append(tx)

    for doc in ctx.docs:
        if doc["id"] in ctx.allocated_docs:
            continue
        entity_id = doc["entity_id"]
        if entity_id is None:
            continue
        pay_ref = doc["payment_reference"]
        if not pay_ref or not pay_ref.strip():
            continue
        pay_ref = pay_ref.strip()
        pay_ref_lower = pay_ref.lower()

        candidates = tx_by_entity.get(entity_id, [])
        doc_sc = ctx.doc_comms[doc["id"]]
        ref_matches = [
            tx
            for tx in candidates
            if pay_ref_lower in tx["free_comm"].lower()
            and not MatchContext.comms_conflict(ctx.tx_comms[tx["id"]], doc_sc)
        ]
        if len(ref_matches) == 1:
            tx = ref_matches[0]
            matches.append(
                MatchCandidate(
                    bank_tx_id=tx["id"],
                    document_id=doc["id"],
                    amount=ctx.tx_abs[tx["id"]],
                    strategy="payment_reference",
                )
            )
            ctx.allocated_docs.add(doc["id"])
            ctx.allocated_txs.add(tx["id"])
            candidates.remove(tx)

    return matches


def _match_by_document_number(ctx: MatchContext) -> list[MatchCandidate]:
    """Strategy 3: Match documents to bank transactions by document_number in free comm.

    For each entity, finds unmatched documents whose document_number appears as a
    substring in the free_comm of an unmatched bank transaction with the same entity.
    Only matches when exactly one bank transaction matches per document.
    """
    matches: list[MatchCandidate] = []

    # Index TXs by entity (only those with free_comm, not yet allocated)
    tx_by_entity: dict[int, list[Row]] = defaultdict(list)
    for tx in ctx.txs:
        if tx["id"] not in ctx.allocated_txs and tx["entity_id"] is not None and tx["free_comm"]:
            tx_by_entity[tx["entity_id"]].append(tx)

    for doc in ctx.docs:
        if doc["id"] in ctx.allocated_docs:
            continue
        entity_id = doc["entity_id"]
        if entity_id is None:
            continue
        doc_num = doc["document_number"]
        if not doc_num or not doc_num.strip():
            continue
        doc_num = doc_num.strip()
        doc_num_lower = doc_num.lower()

        doc_amount = ctx.doc_abs[doc["id"]]
        doc_currency = doc["currency"]
        doc_sc = ctx.doc_comms[doc["id"]]

        candidates = tx_by_entity.get(entity_id, [])
        num_matches = [
            tx
            for tx in candidates
            if doc_num_lower in tx["free_comm"].lower()
            and ctx.cross_currency_amount_ok(
                ctx.tx_abs[tx["id"]],
                tx["currency"],
                doc_amount,
                doc_currency,
                ctx.tx_dates[tx["id"]].year,
            )
            and not MatchContext.comms_conflict(ctx.tx_comms[tx["id"]], doc_sc)
        ]
        if len(num_matches) == 1:
            tx = num_matches[0]
            matches.append(
                MatchCandidate(
                    bank_tx_id=tx["id"],
                    document_id=doc["id"],
                    amount=ctx.tx_abs[tx["id"]],
                    strategy="document_number",
                )
            )
            ctx.allocated_docs.add(doc["id"])
            ctx.allocated_txs.add(tx["id"])
            candidates.remove(tx)

    return matches


# Strategy 4 only pairs a bank TX with a document dated within this window.
# Without it, dense multi-year document pools (recurring subscriptions, Uber
# receipts, hotel folios) make cross-year coincidences pass the
# single-candidate test.
ENTITY_AMOUNT_WINDOW_DAYS = 365


def _within_entity_amount_window(ctx: MatchContext, tx_id: int, doc_id: str) -> bool:
    """Strategy-4 date gate: |tx_date − document_date| ≤ ENTITY_AMOUNT_WINDOW_DAYS.

    A document without a parseable date cannot be verified and is excluded.
    """
    doc_date = ctx.doc_dates.get(doc_id)
    if doc_date is None:
        return False
    return abs((ctx.tx_dates[tx_id] - doc_date).days) <= ENTITY_AMOUNT_WINDOW_DAYS


# A bank TX whose free_comm explicitly names an invoice
# number is referencing a *specific* document.  If strategies 1–3 (structured
# comm / payment reference / document number) failed to resolve it, and the
# amount-only candidate document carries a *different* invoice reference, the
# named reference is stronger negative evidence than the amount coincidence is
# positive — so strategy 4 declines the pair rather than guessing.
#
# Keyword-anchored on purpose (invoice/facture/factuur/rechnung/fak/inv), with
# at most a few letters between the keyword and a ≥4-digit run, so ordinary
# bank references and recurring-subscription memos don't trip it.  The decline
# only fires on a *positive contradiction* (the candidate doc has a reference
# and none of the TX's named numbers appear in it): a doc with no parsed
# reference is still matchable, keeping the gate conservative (recall is
# favoured: a ±365-day window rather than ±62 days).
_INVOICE_REF_RE = re.compile(
    r"(?:invoice|facture|factuur|rechnung|fakt|fak|inv)"
    r"[\s:#.\-/n°r]*([a-z]{0,4}\d{4,}[a-z\d]*)",
    re.IGNORECASE,
)


def _digit_runs(text: str | None) -> set[str]:
    """Digit runs of at least four digits found anywhere in ``text``."""
    if not text:
        return set()
    return {run for run in re.findall(r"\d+", text) if len(run) >= 4}


def _tx_invoice_ref_digits(free_comm: str | None) -> set[str]:
    """Digit runs of invoice-number references explicitly named in a TX free_comm."""
    refs: set[str] = set()
    for token in _INVOICE_REF_RE.findall(free_comm or ""):
        refs |= _digit_runs(token)
    return refs


def _doc_reference_digits(doc: Row) -> set[str]:
    """Digit runs carried by a document's reference fields."""
    combined = " ".join(
        str(doc[key] or "") for key in ("document_number", "structured_comm", "payment_reference")
    )
    return _digit_runs(combined)


def _tx_reference_contradicts_doc(tx_ref_digits: set[str], doc: Row) -> bool:
    """True when a TX names an invoice number the candidate doc does not carry.

    Only a positive contradiction declines the pair: the TX must name at least
    one invoice number, the document must carry at least one reference number,
    and none of the TX's numbers may appear in (or contain) any of the doc's —
    i.e. they name different documents.
    """
    if not tx_ref_digits:
        return False
    doc_digits = _doc_reference_digits(doc)
    if not doc_digits:
        return False
    for a in tx_ref_digits:
        for b in doc_digits:
            if a in b or b in a:
                return False
    return True


# Accrual-basis VAT recognises a directly-allocated
# document at its ``document_date``.  Allocating a document whose date falls in
# a VAT period that has already been *submitted* (and that differs from the bank
# TX's own quarter) silently shifts input/output VAT into a filed return.  The
# BNB filed-year guard doesn't cover this — VAT quarters are submitted long
# before the year is BNB-filed — so a *warning* is surfaced (never a block: the
# user may still want the match and re-file a corrective return).
def _submitted_vat_period_keys(conn: Connection) -> set[tuple[str, int, int]]:
    """Return {(period_type, year, period)} for every filed VAT submission.

    Filed-ness is ``vat.submission_is_filed``: the explicitly-not-filed marker
    row (no submission date, no grids) is a period that was never submitted;
    a dated nil return was filed.
    """
    from komptine.vat import submission_is_filed

    rows = conn.execute(
        "SELECT period_type, year, period, submission_date, grid_data FROM vat_submissions"
    ).fetchall()
    return {
        (r["period_type"], r["year"], r["period"])
        for r in rows
        if submission_is_filed(r["grid_data"], submission_date=r["submission_date"])
    }


def _quarter_of(d: date) -> int:
    return (d.month - 1) // 3 + 1


def _date_period_submitted(d: date, submitted: set[tuple[str, int, int]]) -> bool:
    """True when the quarter or month containing ``d`` has a VAT submission."""
    return ("quarter", d.year, _quarter_of(d)) in submitted or (
        "month",
        d.year,
        d.month,
    ) in submitted


def _match_by_entity_amount(
    ctx: MatchContext,
) -> tuple[list[MatchCandidate], list[AmbiguousMatch], list[AmbiguousMatchReverse]]:
    """Strategy 4: Match by exact entity + amount (within 0.01), dated within
    ±ENTITY_AMOUNT_WINDOW_DAYS.

    Uses amount-bucketed docs per entity to avoid O(N×M) scanning.
    Bidirectional matching detects ambiguity in both directions.
    A candidate is declined when the TX free_comm names an invoice number the
    document does not carry (``_tx_reference_contradicts_doc``).
    """
    matches: list[MatchCandidate] = []
    ambiguous: list[AmbiguousMatch] = []
    ambiguous_reverse: list[AmbiguousMatchReverse] = []

    # Index unallocated docs by (entity_id, amount_key) for O(1) lookup
    entity_amt_docs: dict[tuple[int, str], list[Row]] = defaultdict(list)
    for d in ctx.docs:
        if d["id"] in ctx.allocated_docs or d["entity_id"] is None:
            continue
        amt_key = _amount_key(ctx.doc_abs[d["id"]])
        entity_amt_docs[(d["entity_id"], amt_key)].append(d)

    tx_to_docs: dict[int, list[Row]] = defaultdict(list)
    doc_to_txs: dict[str, list[Row]] = defaultdict(list)

    for tx in ctx.txs:
        if tx["id"] in ctx.allocated_txs or tx["entity_id"] is None:
            continue
        tx_amount = ctx.tx_abs[tx["id"]]
        tx_sc = ctx.tx_comms[tx["id"]]
        tx_refs = _tx_invoice_ref_digits(tx["free_comm"])
        fiscal_year = ctx.tx_dates[tx["id"]].year
        tx_signed = Decimal(tx["amount"])

        # Same-currency: direct bucket lookup
        amt_key = _amount_key(tx_amount)
        same_ccy_docs = entity_amt_docs.get((tx["entity_id"], amt_key), [])
        for d in same_ccy_docs:
            if (
                d["id"] not in ctx.allocated_docs
                and d["currency"] == tx["currency"]
                and not MatchContext.comms_conflict(tx_sc, ctx.doc_comms[d["id"]])
                and not _tx_reference_contradicts_doc(tx_refs, d)
                and _sign_compatible(tx_signed, d["document_type"])
                and _within_entity_amount_window(ctx, tx["id"], d["id"])
            ):
                tx_to_docs[tx["id"]].append(d)
                doc_to_txs[d["id"]].append(tx)

        # Cross-currency: scan entity docs (rare path, few items)
        if tx["currency"] != _REPORTING_CURRENCY or any(
            d["currency"] != _REPORTING_CURRENCY
            for d in ctx.docs_by_entity.get(tx["entity_id"], [])
        ):
            for d in ctx.docs_by_entity.get(tx["entity_id"], []):
                if d["id"] in ctx.allocated_docs or d["currency"] == tx["currency"]:
                    continue
                if not ctx.cross_currency_amount_ok(
                    tx_amount,
                    tx["currency"],
                    ctx.doc_abs[d["id"]],
                    d["currency"],
                    fiscal_year,
                ):
                    continue
                if MatchContext.comms_conflict(tx_sc, ctx.doc_comms[d["id"]]):
                    continue
                if _tx_reference_contradicts_doc(tx_refs, d):
                    continue
                if not _sign_compatible(tx_signed, d["document_type"]):
                    continue
                if not _within_entity_amount_window(ctx, tx["id"], d["id"]):
                    continue
                tx_to_docs[tx["id"]].append(d)
                doc_to_txs[d["id"]].append(tx)

    # Deduplicate by composite_hash
    def _dedup_docs(docs_list: list) -> list:
        seen_hashes: set[str] = set()
        result = []
        for d in docs_list:
            h = d["composite_hash"]
            if h not in seen_hashes:
                seen_hashes.add(h)
                result.append(d)
        return result

    for tx_id in list(tx_to_docs.keys()):
        tx_to_docs[tx_id] = _dedup_docs(tx_to_docs[tx_id])

    doc_to_txs.clear()
    for tx_id, docs_list in tx_to_docs.items():
        for d in docs_list:
            doc_to_txs[d["id"]].append(ctx.tx_by_id[tx_id])

    for tx_id, matching_docs in tx_to_docs.items():
        if len(matching_docs) == 1:
            doc = matching_docs[0]
            if len(doc_to_txs[doc["id"]]) == 1:
                tx_row = ctx.tx_by_id[tx_id]
                cross_ccy = doc["currency"] != tx_row["currency"]
                amount = ctx.tx_abs[tx_id] if cross_ccy else ctx.doc_abs[doc["id"]]
                matches.append(
                    MatchCandidate(
                        bank_tx_id=tx_id,
                        document_id=doc["id"],
                        amount=amount,
                        strategy="entity_amount",
                    )
                )
                ctx.allocated_docs.add(doc["id"])
                ctx.allocated_txs.add(tx_id)

    for tx_id, matching_docs in tx_to_docs.items():
        if len(matching_docs) > 1:
            tx_row = ctx.tx_by_id[tx_id]
            any_cross_ccy = any(d["currency"] != tx_row["currency"] for d in matching_docs)
            ambiguous.append(
                AmbiguousMatch(
                    bank_tx_id=tx_id,
                    document_ids=[d["id"] for d in matching_docs],
                    amount=ctx.tx_abs[tx_id]
                    if any_cross_ccy
                    else ctx.doc_abs[matching_docs[0]["id"]],
                )
            )

    seen_reverse_docs: set[str] = set()
    for doc_id, matching_txs in doc_to_txs.items():
        if len(matching_txs) > 1 and doc_id not in seen_reverse_docs:
            seen_reverse_docs.add(doc_id)
            ambiguous_reverse.append(
                AmbiguousMatchReverse(
                    document_id=doc_id,
                    bank_tx_ids=[tx["id"] for tx in matching_txs],
                    amount=abs(Decimal(matching_txs[0]["amount"])),
                )
            )

    # ── Complement pass: match partially-allocated TXs by remaining amount ──
    matched_tx_ids = {m.bank_tx_id for m in matches}
    for tx in ctx.txs:
        if tx["id"] in ctx.allocated_txs or tx["id"] in matched_tx_ids:
            continue
        if tx["entity_id"] is None:
            continue
        tx_amount = ctx.tx_abs[tx["id"]]
        rem_bank = ctx.remaining_bank(tx["id"])
        if rem_bank <= Decimal("0") or rem_bank >= tx_amount:
            continue
        tx_sc = ctx.tx_comms[tx["id"]]
        tx_refs = _tx_invoice_ref_digits(tx["free_comm"])
        tx_signed = Decimal(tx["amount"])
        rem_key = _amount_key(rem_bank)
        complement_docs = entity_amt_docs.get((tx["entity_id"], rem_key), [])
        eligible = [
            d
            for d in complement_docs
            if d["id"] not in ctx.allocated_docs
            and d["currency"] == tx["currency"]
            and not MatchContext.comms_conflict(tx_sc, ctx.doc_comms[d["id"]])
            and not _tx_reference_contradicts_doc(tx_refs, d)
            and _sign_compatible(tx_signed, d["document_type"])
            and _within_entity_amount_window(ctx, tx["id"], d["id"])
        ]
        if len(eligible) == 1:
            doc = eligible[0]
            matches.append(
                MatchCandidate(
                    bank_tx_id=tx["id"],
                    document_id=doc["id"],
                    amount=rem_bank,
                    strategy="entity_amount",
                    match_type="complement",
                )
            )
            ctx.allocated_docs.add(doc["id"])
            ctx.allocated_txs.add(tx["id"])

    return matches, ambiguous, ambiguous_reverse


def _match_by_amount_date(
    ctx: MatchContext,
) -> tuple[list[MatchCandidate], list[AmbiguousMatch], list[AmbiguousMatchReverse], list[dict]]:
    """Strategy 5: Match by amount (within 0.01) and date (±2 months), entity-agnostic.

    Same-currency only — cross-currency requires the stronger entity signal
    provided by strategy 4 (entity_amount).
    Uses amount-bucketed docs for O(1) lookup instead of O(N×M) scan.

    A pair whose bank TX and document belong to two DIFFERENT known entities
    is never proposed as a candidate — an amount+date coincidence between
    unrelated counterparties is far more likely than a genuine cross-entity
    payment, and applying such a match would merge the two entities
    (poisoning aliases for all future imports). Instead the pair is surfaced
    as a warning for manual review. The one exception: either entity is
    flagged ``is_intermediary`` (payment processor) — then the match is
    proposed cross-entity without any merge, mirroring ``manual_match``.

    Like strategy 4, a pair is declined when the TX free_comm names an invoice
    number the document does not carry (``_tx_reference_contradicts_doc``).
    """
    matches: list[MatchCandidate] = []
    ambiguous: list[AmbiguousMatch] = []
    ambiguous_reverse: list[AmbiguousMatchReverse] = []
    warnings: list[dict] = []

    def _cross_entity_blocked(tx_entity: int | None, doc_entity: int | None) -> bool:
        return (
            tx_entity is not None
            and doc_entity is not None
            and tx_entity != doc_entity
            and tx_entity not in ctx.intermediary_entities
            and doc_entity not in ctx.intermediary_entities
        )

    def _cross_entity_warning(tx_id: int, doc_id: str) -> dict:
        tx_entity = ctx.tx_by_id[tx_id]["entity_id"]
        doc_entity = ctx.doc_by_id[doc_id]["entity_id"]
        return {
            "text": (
                f"Skipped amount+date candidate: bank TX {tx_id} (entity "
                f"{tx_entity}) and document {doc_id} (entity {doc_entity}) "
                f"share amount and date but belong to different entities — "
                f"likely a coincidence. If they are genuinely the same "
                f"purchase, fix the wrong entity (or merge the duplicate "
                f"entities) and re-run, or match manually."
            ),
            "bank_tx_id": tx_id,
            "document_id": doc_id,
        }

    tx_to_docs: dict[int, list[Row]] = defaultdict(list)
    doc_to_txs: dict[str, list[Row]] = defaultdict(list)

    for tx in ctx.txs:
        if tx["id"] in ctx.allocated_txs:
            continue
        tx_amount = ctx.tx_abs[tx["id"]]
        tx_date = ctx.tx_dates[tx["id"]]
        tx_sc = ctx.tx_comms[tx["id"]]
        tx_refs = _tx_invoice_ref_digits(tx["free_comm"])
        tx_signed = Decimal(tx["amount"])

        # Same-currency only: bucket lookup by normalized amount key
        amt_key = _amount_key(tx_amount)
        for d in ctx.docs_by_amount.get(amt_key, []):
            if d["id"] in ctx.allocated_docs:
                continue
            if d["currency"] != tx["currency"]:
                continue
            doc_date = ctx.doc_dates.get(d["id"])
            if doc_date is None or abs((tx_date - doc_date).days) > 62:
                continue
            if MatchContext.comms_conflict(tx_sc, ctx.doc_comms[d["id"]]):
                continue
            if _tx_reference_contradicts_doc(tx_refs, d):
                continue
            if not _sign_compatible(tx_signed, d["document_type"]):
                continue
            if tx["entity_id"] is None and d["entity_id"] is None:
                continue
            tx_to_docs[tx["id"]].append(d)
            doc_to_txs[d["id"]].append(tx)

    for tx_id, matching_docs in tx_to_docs.items():
        if len(matching_docs) == 1:
            doc = matching_docs[0]
            if len(doc_to_txs[doc["id"]]) == 1:
                tx_row = ctx.tx_by_id[tx_id]
                if _cross_entity_blocked(tx_row["entity_id"], doc["entity_id"]):
                    warnings.append(_cross_entity_warning(tx_id, doc["id"]))
                    continue

                matches.append(
                    MatchCandidate(
                        bank_tx_id=tx_id,
                        document_id=doc["id"],
                        amount=ctx.doc_abs[doc["id"]],
                        strategy="amount_date",
                    )
                )
                ctx.allocated_docs.add(doc["id"])
                ctx.allocated_txs.add(tx_id)

    for tx_id, matching_docs in tx_to_docs.items():
        if len(matching_docs) > 1:
            ambiguous.append(
                AmbiguousMatch(
                    bank_tx_id=tx_id,
                    document_ids=[d["id"] for d in matching_docs],
                    amount=ctx.doc_abs[matching_docs[0]["id"]],
                )
            )

    seen_reverse_docs: set[str] = set()
    for doc_id, matching_txs in doc_to_txs.items():
        if len(matching_txs) > 1 and doc_id not in seen_reverse_docs:
            seen_reverse_docs.add(doc_id)
            ambiguous_reverse.append(
                AmbiguousMatchReverse(
                    document_id=doc_id,
                    bank_tx_ids=[tx["id"] for tx in matching_txs],
                    amount=abs(Decimal(matching_txs[0]["amount"])),
                )
            )

    # ── Complement pass: match partially-allocated TXs by remaining amount ──
    matched_tx_ids = {m.bank_tx_id for m in matches}
    for tx in ctx.txs:
        if tx["id"] in ctx.allocated_txs or tx["id"] in matched_tx_ids:
            continue
        tx_amount = ctx.tx_abs[tx["id"]]
        rem_bank = ctx.remaining_bank(tx["id"])
        if rem_bank <= Decimal("0") or rem_bank >= tx_amount:
            continue
        tx_date = ctx.tx_dates[tx["id"]]
        tx_sc = ctx.tx_comms[tx["id"]]
        tx_refs = _tx_invoice_ref_digits(tx["free_comm"])
        tx_signed = Decimal(tx["amount"])
        rem_key = _amount_key(rem_bank)
        complement_candidates = []
        for d in ctx.docs_by_amount.get(rem_key, []):
            if d["id"] in ctx.allocated_docs:
                continue
            if d["currency"] != tx["currency"]:
                continue
            doc_date = ctx.doc_dates.get(d["id"])
            if doc_date is None or abs((tx_date - doc_date).days) > 62:
                continue
            if MatchContext.comms_conflict(tx_sc, ctx.doc_comms[d["id"]]):
                continue
            if _tx_reference_contradicts_doc(tx_refs, d):
                continue
            if not _sign_compatible(tx_signed, d["document_type"]):
                continue
            if tx["entity_id"] is None and d["entity_id"] is None:
                continue
            complement_candidates.append(d)
        if len(complement_candidates) == 1:
            doc = complement_candidates[0]
            if _cross_entity_blocked(tx["entity_id"], doc["entity_id"]):
                warnings.append(_cross_entity_warning(tx["id"], doc["id"]))
                continue
            matches.append(
                MatchCandidate(
                    bank_tx_id=tx["id"],
                    document_id=doc["id"],
                    amount=rem_bank,
                    strategy="amount_date",
                    match_type="complement",
                )
            )
            ctx.allocated_docs.add(doc["id"])
            ctx.allocated_txs.add(tx["id"])

    return matches, ambiguous, ambiguous_reverse, warnings


@dataclass
class StrategyResult:
    """Result of a single matching strategy, yielded progressively."""

    strategy: str
    candidates: list[MatchCandidate]
    ambiguous: list[AmbiguousMatch]
    ambiguous_reverse: list[AmbiguousMatchReverse]
    warnings: list[dict]
    ambiguity_update: bool = False


def filter_blocked_year_results(
    ctx: MatchContext,
    results: list[StrategyResult],
) -> None:
    """Drop candidates and ambiguous matches touching a closed/BNB-filed year.

    Mutates each :class:`StrategyResult` in ``results`` in place and appends
    an explanatory skip-warning to the owning result. The progressive engine
    applies this to each strategy before it reaches any caller.

    Rules:
    - Closed year (a current ``year_snapshots`` row): a candidate whose bank TX
      falls in it is dropped (``check_year_closed_for_date`` blocks the apply).
    - BNB-filed year: a candidate whose document is dated in it AND whose bank TX
      is in a *different* year is dropped (cross-year accrual-VAT hazard, see
      ``check_document_year_not_filed``). Same-year pairs are already caught by
      the closed rule — filing a year implies it was closed first.
    - Closed (unfiled) year: a candidate whose document is dated in it AND whose
      bank TX is in a different year is dropped too (``check_document_year_not_closed``):
      a superuser reopens the year first, through a manual match.
    - Ambiguous entries (either direction) are dropped when their anchor tx/doc
      falls in a blocked (closed OR filed) year; blocked-year options are also
      stripped from the alternatives list.
    """
    closed_years = ctx.closed_years
    filed_years = ctx.filed_years
    blocked_years = closed_years | filed_years
    if not blocked_years:
        return

    def _tx_blocked(tx_id: int) -> bool:
        d = ctx.tx_dates.get(tx_id)
        return d is not None and ctx.closing.year_of(d.isoformat()) in blocked_years

    def _doc_blocked(doc_id: str) -> bool:
        d = ctx.doc_dates.get(doc_id)
        return d is not None and ctx.closing.year_of(d.isoformat()) in blocked_years

    for sr in results:
        kept: list[MatchCandidate] = []
        for c in sr.candidates:
            tx_date = ctx.tx_dates[c.bank_tx_id]
            doc_date = ctx.doc_dates.get(c.document_id)
            tx_year = ctx.closing.year_of(tx_date.isoformat())
            doc_year = ctx.closing.year_of(doc_date.isoformat()) if doc_date is not None else None
            if tx_year in blocked_years:  # a year of a deposited exercise has no snapshot
                sr.warnings.append(
                    {
                        "text": (
                            f"Skipped candidate: bank TX {c.bank_tx_id} dated "
                            f"{tx_date.isoformat()} falls in closed fiscal year "
                            f"{tx_year} — allocating is blocked; reopen the "
                            f"year for a deliberate correction"
                        ),
                        "bank_tx_id": c.bank_tx_id,
                        "document_id": c.document_id,
                    }
                )
                continue
            if doc_date is not None and doc_year != tx_year and doc_year in filed_years:
                sr.warnings.append(
                    {
                        "text": (
                            f"Skipped candidate: document {c.document_id} dated "
                            f"{doc_date.isoformat()} falls in BNB-filed year "
                            f"{doc_year} (bank TX {c.bank_tx_id} is "
                            f"{tx_date.isoformat()}) — allocating would change "
                            f"filed-year figures; use a manual match with the "
                            f"allow_filed_year override for a deliberate correction"
                        ),
                        "bank_tx_id": c.bank_tx_id,
                        "document_id": c.document_id,
                    }
                )
                continue
            if doc_date is not None and doc_year != tx_year and doc_year in closed_years:
                sr.warnings.append(
                    {
                        "text": (
                            f"Skipped candidate: document {c.document_id} dated "
                            f"{doc_date.isoformat()} falls in closed year "
                            f"{doc_year} (bank TX {c.bank_tx_id} is "
                            f"{tx_date.isoformat()}) — allocating would change the "
                            f"closed year's figures; a superuser reopens it first "
                            f"(manual match with reopen_closed_year and a reason)"
                        ),
                        "bank_tx_id": c.bank_tx_id,
                        "document_id": c.document_id,
                    }
                )
                continue
            kept.append(c)
        sr.candidates = kept

        kept_amb: list[AmbiguousMatch] = []
        for a in sr.ambiguous:
            if _tx_blocked(a.bank_tx_id):
                continue
            open_docs = [d for d in a.document_ids if not _doc_blocked(d)]
            if not open_docs:
                continue
            kept_amb.append(
                a
                if len(open_docs) == len(a.document_ids)
                else AmbiguousMatch(
                    bank_tx_id=a.bank_tx_id, document_ids=open_docs, amount=a.amount
                )
            )
        sr.ambiguous = kept_amb

        kept_rev: list[AmbiguousMatchReverse] = []
        for ar in sr.ambiguous_reverse:
            if _doc_blocked(ar.document_id):
                continue
            open_txs = [t for t in ar.bank_tx_ids if not _tx_blocked(t)]
            if not open_txs:
                continue
            kept_rev.append(
                ar
                if len(open_txs) == len(ar.bank_tx_ids)
                else AmbiguousMatchReverse(
                    document_id=ar.document_id, bank_tx_ids=open_txs, amount=ar.amount
                )
            )
        sr.ambiguous_reverse = kept_rev


def _deduplicate_candidates(
    ctx: MatchContext, candidates: list[MatchCandidate]
) -> list[MatchCandidate]:
    """Retain the first proposal for each bank/document pair."""
    result = []
    for candidate in candidates:
        key = (candidate.bank_tx_id, candidate.document_id)
        if key not in ctx.seen:
            ctx.seen.add(key)
            result.append(candidate)
    return result


def _finalize_strategy(ctx: MatchContext, sr: StrategyResult) -> None:
    """Apply warnings and capacity/year filters before publishing a strategy."""
    # ── Post-processing: sign check + capacity filter ──
    all_candidates = sr.candidates

    # Sign-incompatible warnings
    sign_warnings: list[dict] = []
    for c in all_candidates:
        tx_row = ctx.tx_by_id[c.bank_tx_id]
        bank_amt = Decimal(tx_row["amount"])
        doc_row = ctx.doc_by_id[c.document_id]
        if not _sign_compatible(bank_amt, doc_row["document_type"]):
            sign = "positive" if bank_amt > 0 else "negative"
            sign_warnings.append(
                {
                    "text": (
                        f"Sign mismatch: {sign} bank TX {c.bank_tx_id} matched "
                        f"to {doc_row['document_type']} {c.document_id} — "
                        f"document_type likely wrong"
                    ),
                    "bank_tx_id": c.bank_tx_id,
                    "document_id": c.document_id,
                }
            )
    if sign_warnings:
        sr.warnings.extend(sign_warnings)

    # VAT-period bleed warnings: a proposed document dated
    # in an already-submitted VAT period, different from the bank TX's quarter,
    # would shift accrual VAT into a filed return.  Warn, never block.
    submitted_periods = ctx.submitted_vat_periods
    if submitted_periods:
        vat_warnings: list[dict] = []
        for c in all_candidates:
            doc_date = ctx.doc_dates.get(c.document_id)
            tx_date = ctx.tx_dates.get(c.bank_tx_id)
            if doc_date is None or tx_date is None:
                continue
            if (doc_date.year, _quarter_of(doc_date)) == (tx_date.year, _quarter_of(tx_date)):
                continue
            if not _date_period_submitted(doc_date, submitted_periods):
                continue
            vat_warnings.append(
                {
                    "text": (
                        f"VAT-period bleed: document {c.document_id} dated "
                        f"{doc_date.isoformat()} falls in filed VAT period "
                        f"{doc_date.year}-Q{_quarter_of(doc_date)}, but bank TX "
                        f"{c.bank_tx_id} is in {tx_date.year}-Q{_quarter_of(tx_date)} — "
                        f"allocating shifts accrual VAT into a submitted return"
                    ),
                    "bank_tx_id": c.bank_tx_id,
                    "document_id": c.document_id,
                }
            )
        if vat_warnings:
            sr.warnings.extend(vat_warnings)

    # Capacity filter using pre-computed totals (no DB queries)
    valid = []
    for c in sr.candidates:
        rem_bank = ctx.remaining_bank(c.bank_tx_id)
        rem_doc = ctx.remaining_doc(c.document_id)
        if rem_bank <= Decimal("0") or rem_doc <= Decimal("0"):
            continue
        if c.amount > rem_bank + Decimal("0.01") or c.amount > rem_doc + Decimal("0.01"):
            adjusted = min(rem_bank, rem_doc)
            if adjusted < c.amount * Decimal("0.10"):
                # Bank TX is nearly fully consumed but the full-amount
                # match is strong — propose as replacement if the doc
                # has enough capacity for the full TX amount.
                if rem_doc >= c.amount - Decimal("0.01"):
                    c = MatchCandidate(
                        bank_tx_id=c.bank_tx_id,
                        document_id=c.document_id,
                        amount=c.amount,
                        strategy=c.strategy,
                        entity_merge=c.entity_merge,
                        match_type="replacement",
                    )
                else:
                    continue
            else:
                c = MatchCandidate(
                    bank_tx_id=c.bank_tx_id,
                    document_id=c.document_id,
                    amount=adjusted,
                    strategy=c.strategy,
                    entity_merge=c.entity_merge,
                )
        valid.append(c)
    sr.candidates = valid

    # Exclude candidates and ambiguous matches touching a closed or
    # BNB-filed year (see filter_blocked_year_results).
    filter_blocked_year_results(ctx, [sr])


def find_match_candidates_progressive(
    conn: Connection,
    *,
    year: int | None = None,
    ctx: MatchContext | None = None,
) -> Iterator[StrategyResult]:
    """Yield five finalized strategies, then an updated strategy-4 ambiguity view.

    The last event has ``ambiguity_update`` set and replaces only the earlier
    entity-amount ambiguities. A caller may supply the context for enrichment.
    """
    if ctx is None:
        ctx = _build_match_context(conn, year=year)

    matches, comm_ambiguous, warnings = _match_by_structured_comm(ctx)
    candidates = _deduplicate_candidates(ctx, matches)
    for candidate in candidates:
        ctx.allocated_txs.add(candidate.bank_tx_id)
        ctx.allocated_docs.add(candidate.document_id)
    s1_ambiguous_tx_ids = {a.bank_tx_id for a in comm_ambiguous}
    s1 = StrategyResult("structured_comm", candidates, comm_ambiguous, [], warnings)
    _finalize_strategy(ctx, s1)
    yield s1

    for name, strategy in (
        ("payment_reference", _match_by_payment_reference),
        ("document_number", _match_by_document_number),
    ):
        sr = StrategyResult(name, _deduplicate_candidates(ctx, strategy(ctx)), [], [], [])
        _finalize_strategy(ctx, sr)
        yield sr

    matches, ambiguous, reverse = _match_by_entity_amount(ctx)
    s4 = StrategyResult(
        "entity_amount",
        _deduplicate_candidates(ctx, matches),
        [a for a in ambiguous if a.bank_tx_id not in s1_ambiguous_tx_ids],
        reverse,
        [],
    )
    raw_ambiguous = list(s4.ambiguous)
    raw_reverse = list(s4.ambiguous_reverse)
    _finalize_strategy(ctx, s4)
    # Consumers may filter their copy for display while the generator is paused.
    s4_final = replace(s4)
    yield s4

    matches, ambiguous, reverse, warnings = _match_by_amount_date(ctx)
    resolved_tx_ids = {c.bank_tx_id for c in matches}
    resolved_doc_ids = {c.document_id for c in matches}
    unresolved = [a for a in raw_ambiguous if a.bank_tx_id not in resolved_tx_ids]
    unresolved_reverse = [a for a in raw_reverse if a.document_id not in resolved_doc_ids]
    amb_tx_ids = {a.bank_tx_id for a in unresolved} | s1_ambiguous_tx_ids
    amb_doc_ids = {a.document_id for a in unresolved_reverse}
    # Filter the final ambiguity view without recomputing candidate warnings.
    update_view = StrategyResult("entity_amount", [], unresolved, unresolved_reverse, [])
    filter_blocked_year_results(ctx, [update_view])
    s4_update = replace(
        s4_final,
        ambiguity_update=True,
        ambiguous=update_view.ambiguous,
        ambiguous_reverse=update_view.ambiguous_reverse,
    )
    s5 = StrategyResult(
        "amount_date",
        _deduplicate_candidates(ctx, matches),
        [a for a in ambiguous if a.bank_tx_id not in amb_tx_ids],
        [a for a in reverse if a.document_id not in amb_doc_ids],
        warnings,
    )
    _finalize_strategy(ctx, s5)
    yield s5
    yield s4_update


def final_strategy_results(conn: Connection, ctx: MatchContext) -> list[StrategyResult]:
    """Return the five strategies, strategy 4 carrying its final ambiguity view."""
    results = list(find_match_candidates_progressive(conn, ctx=ctx))
    results[3] = results.pop()
    return results


def find_match_candidates(
    conn: Connection,
    *,
    year: int | None = None,
) -> tuple[list[MatchCandidate], list[AmbiguousMatch], list[AmbiguousMatchReverse], list[dict]]:
    """Find all match candidates without persisting anything.

    Returns deduplicated candidates, ambiguous entity+amount cases (both directions),
    and warnings across all strategies in priority order.
    If *year* is given, only bank transactions from that calendar year are considered.
    """
    strategy_results = final_strategy_results(conn, _build_match_context(conn, year=year))

    candidates: list[MatchCandidate] = []
    ambiguous: list[AmbiguousMatch] = []
    ambiguous_reverse: list[AmbiguousMatchReverse] = []
    warnings: list[dict] = []
    for sr in strategy_results:
        candidates.extend(sr.candidates)
        ambiguous.extend(sr.ambiguous)
        ambiguous_reverse.extend(sr.ambiguous_reverse)
        warnings.extend(sr.warnings)

    return candidates, ambiguous, ambiguous_reverse, warnings


def apply_match_candidate(conn: Connection, candidate: MatchCandidate) -> None:
    """Persist a single match candidate as an allocation and commit.

    A booked transaction is rebooked on its match (``_rebook_on_match`` deletes
    its journal entry and books it again), and some entries must not be deleted
    (``_entry_protected_reason``: a position closure, an accrual, a wage
    redistribution or a direct document link points to them). Such a candidate is
    refused before anything is written, so ``komptine match auto`` skips it with the
    reason and goes on with the next one.

    Raises:
        ValidationError: When the transaction's journal entry is protected.
    """
    protected = _entry_protected_reason(conn, candidate.bank_tx_id)
    if protected is not None:
        raise ValidationError(
            f"Bank TX {candidate.bank_tx_id}'s journal entry is {protected}: matching "
            "would rebook a protected entry; review it manually"
        )
    _create_allocation(conn, candidate.bank_tx_id, candidate.document_id, candidate.amount)
    _rebook_on_match(conn, candidate.bank_tx_id)
    conn.commit()


def _check_unmapped_bank_counterparties(conn: Connection, *, year: int | None = None) -> None:
    """Raise if a bank transaction carries a counterparty name but no entity.

    Such a line means entity mapping has not run, or missed it: auto-book and auto-match
    wait until it has its party, rather than produce incomplete results. A line without a
    counterparty name (a bank's own fee, interest) never blocks them: no name maps it.
    Entity linking reads its communication instead (``entities._link_by_communication``),
    and auto-book skips and lists it while it has no party (``AutoBookResult.no_party``).
    """
    sql = (
        "SELECT bt.id, bt.counterparty_name "
        "FROM bank_transactions bt "
        "WHERE bt.counterparty_name IS NOT NULL AND TRIM(bt.counterparty_name) != '' "
        "AND bt.entity_id IS NULL "
        "AND (bt.account_code IS NULL OR bt.account_code NOT LIKE '580%') "
        "AND bt.id NOT IN ("
        "  SELECT je.bank_transaction_id FROM journal_entries je "
        "  JOIN journal_entry_lines tgt ON tgt.entry_id = je.id "
        "    AND tgt.account_code NOT LIKE '55%' "
        "    AND tgt.id = ("
        "      SELECT MIN(jel2.id) FROM journal_entry_lines jel2 "
        "      WHERE jel2.entry_id = je.id AND jel2.account_code NOT LIKE '55%'"
        "    ) "
        "  WHERE je.bank_transaction_id IS NOT NULL "
        "  AND tgt.account_code LIKE '580%'"
        ") "
    )
    params: list = []
    if year is not None:
        sql += f"AND {load_closing(conn).sql_year('bt.tx_date')} = ? "
        params.append(year)
    sql += "ORDER BY bt.tx_date"
    rows = conn.execute(sql, params).fetchall()
    if rows:
        samples = ", ".join(f"TX#{r['id']} ({r['counterparty_name']})" for r in rows[:5])
        raise ValidationError(
            f"{len(rows)} bank transaction(s) have unmapped counterparties. "
            "Give each one its party before auto-booking/matching: an entity with that name "
            "as its alias (`komptine entity add`, `komptine entity add-alias`, then "
            "`komptine entity backfill`), or `komptine bank set-entity <tx_id> <entity_id>`. "
            f"Examples: {samples}"
        )


def count_live_duplicate_documents(conn: Connection) -> tuple[int, int]:
    """Count pool-visible duplicate document copies that impair matching.

    Returns (extra_copies, groups). Only documents actually in the matching
    pool count (live, matchable, ``duplicate_of IS NULL``, not dated in a
    closed/BNB-filed year — marked or blocked copies are already excluded
    from matching). Groups strictly by composite_hash (supplier + number +
    date): looser keys massively over-count, because parsers often capture
    a client/policy/account number as document_number, which then repeats
    across genuinely distinct documents (social-secretariat affiliation numbers,
    insurance policy premiums, bank-statement account numbers). Two identical pool
    candidates defeat every exactly-one-candidate matching rule, so extras
    should be voided toward the authoritative copy.
    """
    blocked_years = _blocked_match_years(conn)
    year_filter = ""
    if blocked_years:
        year_list = ",".join(str(int(y)) for y in sorted(blocked_years))
        year_filter = f"AND {load_closing(conn).sql_year('document_date')} NOT IN ({year_list}) "
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM documents "
        "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 "
        "AND duplicate_of IS NULL "
        f"{year_filter}"
        "AND composite_hash IS NOT NULL "
        "GROUP BY composite_hash HAVING COUNT(*) > 1"
    ).fetchall()
    groups = len(rows)
    extras = sum(r["n"] - 1 for r in rows)
    return extras, groups


def _check_unmapped_documents(conn: Connection) -> list[dict]:
    """Return warnings for documents whose supplier_or_customer has no entity.

    Documents dated in a closed or BNB-filed year are excluded — they can no
    longer be allocated (see :func:`_blocked_match_years`), so surfacing them as
    actionable "no entity mapped" warnings on the matching page is misleading.
    """
    blocked_years = _blocked_match_years(conn)
    blocked_doc = ""
    if blocked_years:
        year_list = ",".join(str(int(y)) for y in sorted(blocked_years))
        blocked_doc = f"AND {load_closing(conn).sql_year('document_date')} NOT IN ({year_list}) "
    rows = conn.execute(
        "SELECT id, supplier_or_customer FROM documents "
        "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 AND entity_id IS NULL " + blocked_doc
    ).fetchall()
    warnings: list[dict] = []
    for row in rows:
        warnings.append(
            {
                "text": (
                    f"Document {row['id']} ({row['supplier_or_customer']}) has no entity mapped"
                ),
                "document_id": row["id"],
            }
        )
    return warnings


def _reconcile_entities_for_match(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    *,
    survivor_id: int | None = None,
    commit: bool = True,
) -> tuple[int, int] | None:
    """Merge the bank TX's and the document's entities on an explicit survivor.

    When both sides have DIFFERENT entities, a merge happens only on an
    explicit *survivor_id* (a deliberate user decision): that entity absorbs
    the other. Without a survivor nothing is merged — the subsequent
    allocation raises its entity-mismatch error unless one of the entities is
    an intermediary, so unrelated entities are never silently fused by an
    amount+date coincidence.

    A side without an entity is never filled in from the other one: the
    allocation refuses the pair until someone sets it, as ``komptine match auto``
    does: copying an entity across would be unaudited, and could give an
    invoice its payer's intermediary as counterparty.

    A merge commits, unless ``commit`` is False: then the caller commits it with
    the allocation it prepares, or rolls both back.

    Returns (target_id, source_id) if an entity merge was performed, else None.
    """
    from komptine.entities import merge_entities

    tx_row = conn.execute(
        "SELECT entity_id FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    doc_row = conn.execute(
        "SELECT entity_id FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    tx_entity = tx_row["entity_id"]
    doc_entity = doc_row["entity_id"]

    if tx_entity == doc_entity or tx_entity is None or doc_entity is None:
        # Nothing to merge. A missing entity is refused by _create_allocation.
        return None
    if survivor_id is None:
        # No implicit merges: leave both entities intact. _create_allocation
        # enforces entity identity (intermediaries excepted) and fails loud.
        return None
    if survivor_id == doc_entity:
        target, source = doc_entity, tx_entity
    elif survivor_id == tx_entity:
        target, source = tx_entity, doc_entity
    else:
        raise ValidationError(
            f"entity_survivor {survivor_id} is neither the bank TX entity "
            f"({tx_entity}) nor the document entity ({doc_entity})"
        )
    merge_entities(conn, target, source, commit=commit)
    return (target, source)


def _blocked_match_years(conn: Connection) -> set[int]:
    """Years that can no longer accept new allocations.

    A year is blocked once it is closed (a current ``year_snapshots`` row, i.e.
    ``superseded_at IS NULL``) or BNB-filed (``annual_filings.bnb_filed_at`` set).
    Documents and bank transactions dated in a blocked year must never be
    surfaced as matchable — the ``_create_allocation`` choke point refuses them
    (``check_year_closed_for_date`` / ``check_document_year_not_filed``), so
    listing them as things to match is misleading. Mirrors the candidate-engine
    filters in ``find_match_candidates_progressive``.
    """
    return {
        r["year"]
        for r in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    } | set(bnb_filed_calendar_years(conn))  # a deposit's every year, a long exercise's too


def matchable_entities(
    conn: Connection,
    *,
    year: int | None = None,
) -> list[dict]:
    """Return entities that have both unmatched bank TXs and unmatched documents.

    Bank transactions and documents dated in a closed or BNB-filed year are
    excluded (see :func:`_blocked_match_years`), so an entity whose only
    remaining unmatched items sit in such a year is not offered for matching.
    """
    year_filter_tx = ""
    year_filter_doc = ""
    params_tx: list = []
    params_doc: list = []
    if year is not None:
        year_filter_tx = "AND bt.tx_date >= ? AND bt.tx_date < ? "
        params_tx = [exercise_start(conn, year), exercise_start(conn, year + 1)]
        year_filter_doc = "AND d.document_date >= ? AND d.document_date < ? "
        params_doc = [exercise_start(conn, year), exercise_start(conn, year + 1)]

    blocked_years = _blocked_match_years(conn)
    blocked_tx = ""
    blocked_doc = ""
    if blocked_years:
        year_list = ",".join(str(int(y)) for y in sorted(blocked_years))
        blocked_tx = f"AND {load_closing(conn).sql_year('bt.tx_date')} NOT IN ({year_list}) "
        blocked_doc = f"AND {load_closing(conn).sql_year('d.document_date')} NOT IN ({year_list}) "

    tx_entity_ids = {
        r["entity_id"]
        for r in conn.execute(
            "SELECT DISTINCT bt.entity_id FROM bank_transactions bt "
            "LEFT JOIN allocations a ON a.bank_transaction_id = bt.id "
            "WHERE bt.entity_id IS NOT NULL AND a.bank_transaction_id IS NULL "
            + year_filter_tx
            + blocked_tx,
            params_tx,
        ).fetchall()
    }

    doc_entity_ids = {
        r["entity_id"]
        for r in conn.execute(
            "SELECT DISTINCT d.entity_id FROM documents d "
            "LEFT JOIN allocations a ON a.document_id = d.id "
            "WHERE d.entity_id IS NOT NULL AND d.is_void = 0 "
            "AND d.not_invoice_or_assimilated = 0 AND a.document_id IS NULL "
            + year_filter_doc
            + blocked_doc,
            params_doc,
        ).fetchall()
    }

    both = sorted(tx_entity_ids & doc_entity_ids)
    if not both:
        return []

    placeholders = ",".join("?" * len(both))
    rows = conn.execute(
        f"SELECT id, name FROM entities WHERE id IN ({placeholders}) ORDER BY name COLLATE NOCASE",
        both,
    ).fetchall()
    return [{"id": r["id"], "name": r["name"]} for r in rows]


def _filter_by_entity(
    entity_id: int,
    ctx: MatchContext,
    candidates: list[MatchCandidate],
    ambiguous: list[AmbiguousMatch],
    ambiguous_reverse: list[AmbiguousMatchReverse],
    warnings: list,
) -> tuple[list[MatchCandidate], list[AmbiguousMatch], list[AmbiguousMatchReverse], list]:
    """Post-filter match results to only those involving a specific entity."""
    # Every candidate comes from ctx, so its rows suffice (no query).
    tx_ids = {r["id"] for r in ctx.txs if r["entity_id"] == entity_id}
    doc_ids = {r["id"] for r in ctx.docs if r["entity_id"] == entity_id}

    def _involves(tx_id: int, doc_id: str) -> bool:
        return tx_id in tx_ids or doc_id in doc_ids

    return (
        [c for c in candidates if _involves(c.bank_tx_id, c.document_id)],
        [a for a in ambiguous if a.bank_tx_id in tx_ids],
        [a for a in ambiguous_reverse if a.document_id in doc_ids],
        [
            w
            for w in warnings
            if not isinstance(w, dict)
            or w.get("bank_tx_id") in tx_ids
            or w.get("document_id") in doc_ids
        ],
    )


def _entry_protected_reason(conn: Connection, bank_tx_id: int) -> str | None:
    """Why this TX's journal entry must not be deleted/rebooked (None = free).

    An entry referenced by a position closure, an accrual, a wage
    redistribution, or a direct document link is load-bearing beyond the plain
    bank booking: `_rebook_on_match`'s delete would either violate the FK
    (position_closures — e.g. an entry that closes a position) or silently
    orphan linked state. So is the entry of a payment matched to a document of a
    closed or BNB-filed year, which that year reads the document's VAT from
    (``journal.payment_document_hold``).
    Such candidates are skipped with a warning instead of matched.
    """
    entry_row = conn.execute(
        "SELECT id, entry_date FROM journal_entries WHERE bank_transaction_id = ? LIMIT 1",
        (bank_tx_id,),
    ).fetchone()
    if entry_row is None:
        return None
    entry_id = entry_row["id"]
    hold = payment_document_hold(conn, bank_tx_id, entry_row["entry_date"])
    if hold:
        return hold.read_by
    refs = [
        ("position_closures", "journal_entry_id", "referenced by a position closure"),
        ("entry_document_links", "entry_id", "directly linked to a document"),
        ("accruals", "entry_id_source", "the source entry of an accrual"),
        ("accruals", "entry_id_target", "the target entry of an accrual"),
        ("wage_redistributions", "entry_id", "referenced by a wage redistribution"),
    ]
    for table, column, reason in refs:
        row = conn.execute(
            f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (entry_id,)
        ).fetchone()
        if row is not None:
            return reason
    return None


def _rebook_on_match(conn: Connection, bank_tx_id: int) -> None:
    """If this bank TX already has a journal entry, rebook it.

    Also updates the fixed_assets register if the entry targets a class 2 account.
    """
    entry_row = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ? LIMIT 1",
        (bank_tx_id,),
    ).fetchone()
    if entry_row is None:
        return

    old_entry_id = entry_row["id"]

    # Find the target account (the non-bank, non-VAT account)
    target_line = conn.execute(
        "SELECT account_code FROM journal_entry_lines "
        "WHERE entry_id = ? AND account_code NOT LIKE '5%' "
        "AND account_code NOT IN ('411', '451') "
        "LIMIT 1",
        (old_entry_id,),
    ).fetchone()
    if target_line is None:
        return
    account_code = target_line["account_code"]

    bank_line = conn.execute(
        "SELECT account_code FROM journal_entry_lines "
        "WHERE entry_id = ? AND account_code LIKE '5%' "
        "LIMIT 1",
        (old_entry_id,),
    ).fetchone()
    bank_account_code = bank_line["account_code"] if bank_line else None

    conn.commit()
    conn.execute("BEGIN")
    delete_journal_entry(conn, old_entry_id, "Rebook after document match")

    new_entry_id = book_bank_transaction(
        conn,
        bank_tx_id,
        account_code,
        bank_account_code=bank_account_code,
    )

    # Update fixed_assets register if this TX has an entry
    _sync_fa_register_amount(conn, bank_tx_id, new_entry_id)


def _sync_fa_register_amount(conn: Connection, bank_tx_id: int, entry_id: int) -> None:
    """Update fixed_assets acquisition_cost after a rebook.

    Always uses the gross journal entry debit — net-of-VAT cost is
    computed at read time via recoverable_vat_for_transactions().
    """
    fa_row = conn.execute(
        "SELECT id, asset_account FROM fixed_assets WHERE bank_transaction_id = ? AND is_void = 0",
        (bank_tx_id,),
    ).fetchone()
    if fa_row is None:
        return

    line = conn.execute(
        "SELECT debit FROM journal_entry_lines "
        "WHERE entry_id = ? AND account_code = ? AND debit > '0'",
        (entry_id, fa_row["asset_account"]),
    ).fetchone()
    if line is None:
        return

    conn.execute(
        "UPDATE fixed_assets SET acquisition_cost = ? WHERE id = ?",
        (str(line["debit"]), fa_row["id"]),
    )


@holds("Unlinking this document from the payment", years=_years_an_unlink_reaches)
def delete_allocation(
    conn: Connection,
    allocation_id: int,
    *,
    username: str,
    reason: str,
    commit: bool = True,
) -> dict:
    """Delete a single allocation, recording who unlinked it and why.

    Only deletes the journal entry if this is the last allocation
    referencing it — other allocations on the same bank TX keep
    the entry alive.

    Unlinking un-documents a payment and withdraws that document's VAT from the
    computed return, so it is a decision in the sense of
    :func:`audit.require_audit_identity`: both ``username`` and a non-empty
    ``reason`` are mandatory, and both land in the audit entry.  The deleted row
    is snapshotted into ``changes`` on **both** sides — the bank transaction and
    the document — following :func:`delete_offset`, because either detail page
    is a place a reader asks "what happened to the link that used to be here?".

    Args:
        conn: Database connection. Committed here, unless ``commit`` is False.
        allocation_id: The allocation to remove.
        username: Who is unlinking — required for the audit trail.
        reason: Why the link is wrong or no longer wanted — required.
        commit: False when the removal is one step of a larger change that the
            caller commits, or rolls back, as a whole (a replacement on the
            matching page).

    Returns:
        Dict with ``allocation_id``, ``bank_tx_id`` and ``document_id``.

    Raises:
        ValidationError: If the allocation is unknown, the bank transaction
            falls in a closed year, the document is dated in another year that
            is closed or BNB-filed, a movement of such a year reads its VAT from
            this bank transaction (``implied_vat.check_source_free``), or
            username/reason are missing.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity("delete_allocation", username=username, reason=reason)

    row = conn.execute(
        "SELECT a.id, a.bank_transaction_id, a.document_id, a.journal_entry_id, "
        "a.allocated_amount, a.created_at, bt.tx_date "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "WHERE a.id = ?",
        (allocation_id,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"Allocation {allocation_id} not found")

    check_year_closed_for_date(conn, row["tx_date"])

    bank_tx_id = row["bank_transaction_id"]
    document_id = row["document_id"]

    # Unlinking withdraws the document's VAT from its own year as much as linking
    # recognised it: a closed or filed document year must not move either.
    doc = conn.execute(
        "SELECT document_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    doc_date = doc["document_date"] if doc else None
    closing = load_closing(conn)
    doc_year = closing.year_of(doc_date) if doc_date and doc_date[:4].isdigit() else None
    lock = (
        year_lock(conn, doc_year)
        if doc_year is not None and doc_year != closing.year_of(row["tx_date"])
        else None
    )
    if lock:
        raise ValidationError(
            f"Document {document_id} is dated {doc_date}, in {lock} year {doc_year}: "
            f"unlinking it from bank transaction {bank_tx_id} would change that "
            f"year's figures (its VAT is recognised at the document date). "
            + (
                "Withdraw the BNB filing first."
                if lock == "BNB-filed"
                else f"A superuser reopens year {doc_year} first."
            )
        )
    # Nor the year of a movement that reads this one's VAT (an implied-VAT link).
    from komptine.implied_vat import check_source_free

    check_source_free(conn, bank_tx_id, f"unlinking document {document_id}")

    conn.execute("DELETE FROM allocations WHERE id = ?", (allocation_id,))

    snapshot = {
        "allocation_id": row["id"],
        "bank_transaction_id": bank_tx_id,
        "document_id": document_id,
        "allocated_amount": row["allocated_amount"],
        "journal_entry_id": row["journal_entry_id"],
        # When it was made and the movement's date: a year closed while it stood may
        # have read it (journal._unlinked_instalments).
        "created_at": row["created_at"],
        "tx_date": row["tx_date"],
    }
    changes = {"allocation": {"old": snapshot, "new": None}, "reason": reason}
    log_audit(conn, username, "allocation_delete", "bank_transaction", bank_tx_id, changes)
    log_audit(conn, username, "allocation_delete", "document", document_id, changes)

    if commit:
        conn.commit()

    return {
        "allocation_id": allocation_id,
        "bank_tx_id": bank_tx_id,
        "document_id": document_id,
    }


def manual_match(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    *,
    allow_filed_year: bool = False,
    allow_closed_year: bool = False,
    reopen_closed_year: bool = False,
    username: str | None = None,
    reason: str | None = None,
) -> tuple[Decimal, str | None]:
    """Manually match a bank transaction to a document.

    See :func:`_match_manually` for the rules. ``reopen_closed_year=True`` first
    reopens the earliest closed year the match touches (the document's year or
    the bank TX's) and every closed year after it (``year_close.reopen_year``,
    refused when one of those years, or a later one, is BNB-filed): a decision,
    so ``username`` and ``reason`` are mandatory and audited per year. The API
    restricts the flag to superusers. If the match then fails, the reopen is
    rolled back with it.
    """
    if reopen_closed_year:
        from komptine.audit import require_audit_identity

        username, reason = require_audit_identity(
            "reopen_closed_year", username=username, reason=reason
        )
        _reopen_closed_years(conn, bank_tx_id, document_id, username=username, reason=reason)
    try:
        return _match_manually(
            conn,
            bank_tx_id,
            document_id,
            allow_filed_year=allow_filed_year,
            allow_closed_year=allow_closed_year,
            username=username,
            reason=reason,
        )
    except Exception:
        if reopen_closed_year:
            conn.rollback()  # the reopen goes with the match it was for
        raise


def _reopen_closed_years(
    conn: Connection, bank_tx_id: int, document_id: str, *, username: str, reason: str
) -> None:
    """Reopen the earliest closed year among the bank TX's and the document's (and later)."""
    tx = conn.execute(
        "SELECT tx_date FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    if tx is None:
        raise ValidationError(f"Bank transaction {bank_tx_id} not found")
    doc = conn.execute(
        "SELECT document_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    closing = load_closing(conn)
    years = {closing.year_of(tx["tx_date"])}
    if doc is not None and (doc["document_date"] or "")[:4].isdigit():
        years.add(closing.year_of(doc["document_date"]))
    closed = sorted(y for y in years if year_lock(conn, y) == "closed")
    if closed:
        reopen_year(conn, closed[0], reopened_by=username, reason=reason)


def _match_manually(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    *,
    allow_filed_year: bool,
    allow_closed_year: bool,
    username: str | None,
    reason: str | None,
) -> tuple[Decimal, str | None]:
    """Manually match a bank transaction to a document.

    The allocated amount is automatically determined as
    min(remaining_bank, remaining_doc).  Supports many-to-many:
    call multiple times to link several documents to one bank TX
    or one document to several bank TXs.

    If the bank TX already has a journal entry, the new allocation
    is linked to it without rebooking.

    A document dated in a BNB-filed year is refused when the bank TX
    falls in another year — the allocation would retroactively change
    the filed year's figures (see :func:`check_document_year_not_filed`).
    Pass ``allow_filed_year=True`` only for a deliberate correction: it is a
    decision that changes published figures, so ``username`` and ``reason`` are
    then mandatory and recorded (audit action ``filed_year_override`` on the
    bank transaction). The API restricts the flag to superusers.

    A bank TX in a CLOSED year is refused unless ``allow_closed_year=True``.
    That override is reserved for pure documentation: it requires ``username``
    (for the audit trail) and a **VAT-neutral** document
    (`vat.document_is_vat_neutral` — every line vat_amount == 0 and no
    VAT-return grid), so the closed snapshot cannot move by construction.
    Attaching supporting documents is always legitimate — pièces
    justificatives can arrive after a year is closed and filed — but never
    at the price of silently changing published figures.

    Returns (allocated_amount, sign_warning).  sign_warning is set when
    the bank TX direction conflicts with the document_type.
    """
    logger.info("manual_match: bank_tx=%d doc=%s", bank_tx_id, document_id)
    tx_row = conn.execute(
        "SELECT id, amount, tx_date FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    if tx_row is None:
        raise ValidationError(f"Bank transaction {bank_tx_id} not found")

    if allow_filed_year:
        from komptine.audit import require_audit_identity

        username, reason = require_audit_identity(
            "allow_filed_year", username=username, reason=reason
        )

    if allow_closed_year:
        from komptine.vat import document_is_vat_neutral

        if not username:
            raise ValidationError("allow_closed_year requires a username for the audit trail")
        if not document_is_vat_neutral(conn, document_id):
            raise ValidationError(
                f"Document {document_id} is not VAT-neutral (a vat_amount != 0 "
                f"or a VAT-return grid): attaching it to a closed year would "
                f"change the year's read-time figures. Re-grid the document to "
                f"OTHER/TAX/WRITEOFF with vat 0 first, or reopen the year."
            )
    else:
        check_year_closed_for_date(conn, tx_row["tx_date"])

    doc_row = conn.execute(
        "SELECT id, amount_incl_vat, currency, document_type FROM documents "
        "WHERE id = ? AND is_void = 0 AND not_invoice_or_assimilated = 0",
        (document_id,),
    ).fetchone()
    if doc_row is None:
        raise ValidationError(
            f"Document {document_id} not found, voided, or marked as not-an-invoice"
        )

    bank_amount = Decimal(tx_row["amount"])
    sign_warning: str | None = None
    if not _sign_compatible(bank_amount, doc_row["document_type"]):
        sign = "positive" if bank_amount > 0 else "negative"
        sign_warning = (
            f"Sign mismatch: {sign} bank TX {bank_tx_id} matched "
            f"to {doc_row['document_type']} {document_id} — document_type likely wrong"
        )
        logger.warning("manual_match: %s", sign_warning)

    fx_doc = (doc_row["currency"] or _REPORTING_CURRENCY) != _REPORTING_CURRENCY
    bank_abs = abs(bank_amount)
    _check_not_settling(conn, bank_tx_id, document_id)
    remaining_bank = _remaining_bank_amount(conn, bank_tx_id, bank_abs)

    if fx_doc:
        # FX: allocate full bank amount; document is fully consumed (1:1)
        amount = remaining_bank
    else:
        doc_abs = abs(Decimal(doc_row["amount_incl_vat"]))
        remaining_doc = _remaining_doc_amount(conn, document_id, doc_abs)
        amount = min(remaining_bank, remaining_doc)

    if amount <= Decimal("0"):
        doc_info = "fully consumed (FX 1:1)" if fx_doc else f"{remaining_doc} unallocated"
        raise ValidationError(
            f"No remaining amount to allocate: bank TX {bank_tx_id} has "
            f"{remaining_bank} unallocated, document {document_id} has "
            f"{doc_info}"
        )

    _create_allocation(
        conn,
        bank_tx_id,
        document_id,
        amount,
        allow_filed_year=allow_filed_year,
        allow_closed_year=allow_closed_year,
    )

    if allow_filed_year:
        from komptine.audit import log_audit
        from komptine.journal import filed_year_stamp

        # The decision stands for this filing of this exercise (journal.override_matched_documents).
        doc_day = conn.execute(
            "SELECT document_date FROM documents WHERE id = ?", (document_id,)
        ).fetchone()["document_date"]
        doc_year = (
            load_closing(conn).year_of(doc_day) if doc_day and doc_day[:4].isdigit() else None
        )
        log_audit(
            conn,
            username=username,
            action="filed_year_override",
            entity_type="bank_transaction",
            entity_id=bank_tx_id,
            changes={
                "document_id": {"old": None, "new": document_id},
                "allocated_amount": {"old": None, "new": str(amount)},
                "filed_year": {"old": None, "new": doc_year},
                "filing": {
                    "old": None,
                    "new": None if doc_year is None else filed_year_stamp(conn, doc_year),
                },
                "reason": reason,
            },
        )

    if allow_closed_year:
        from komptine.audit import log_audit
        from komptine.year_close import is_year_closed

        if is_year_closed(conn, exercise_of(conn, tx_row["tx_date"])):
            log_audit(
                conn,
                username=username,
                action="closed_year_attach",
                entity_type="bank_transaction",
                entity_id=bank_tx_id,
                changes={
                    "document_id": {"old": None, "new": document_id},
                    "allocated_amount": {"old": None, "new": str(amount)},
                },
            )

    # Link to existing journal entry without rebooking
    entry_row = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?",
        (bank_tx_id,),
    ).fetchone()
    if entry_row:
        conn.execute(
            "UPDATE allocations SET journal_entry_id = ? "
            "WHERE bank_transaction_id = ? AND document_id = ? "
            "AND journal_entry_id IS NULL",
            (entry_row["id"], bank_tx_id, document_id),
        )
        _sync_fa_register_amount(conn, bank_tx_id, entry_row["id"])

    conn.commit()
    logger.debug(
        "manual_match: allocated %s for bank_tx=%d doc=%s", amount, bank_tx_id, document_id
    )
    return amount, sign_warning


def match_report(conn: Connection) -> MatchStats:
    """Generate match statistics (excludes payroll entity)."""
    payroll_eid = _payroll_entity_id(conn)
    payroll_filter_bt = ""
    payroll_filter_doc = ""
    pf_params: list = []
    if payroll_eid is not None:
        payroll_filter_bt = "AND entity_id != ? "
        payroll_filter_doc = "AND entity_id != ? "
        pf_params = [payroll_eid]

    # Bank transactions
    bank_total = conn.execute(
        f"SELECT COUNT(*) as cnt FROM bank_transactions WHERE 1=1 {payroll_filter_bt}",
        pf_params,
    ).fetchone()["cnt"]
    bank_booked = conn.execute(
        f"SELECT COUNT(*) as cnt FROM bank_transactions "
        f"WHERE id IN ("
        f"  SELECT bank_transaction_id FROM journal_entries"
        f"  WHERE bank_transaction_id IS NOT NULL) {payroll_filter_bt}",
        pf_params,
    ).fetchone()["cnt"]
    bank_unmatched = bank_total - bank_booked

    unmatched_rows = conn.execute(
        f"SELECT amount FROM bank_transactions "
        f"WHERE id NOT IN ("
        f"  SELECT bank_transaction_id FROM journal_entries"
        f"  WHERE bank_transaction_id IS NOT NULL) {payroll_filter_bt}",
        pf_params,
    ).fetchall()
    bank_unmatched_amount = sum((abs(Decimal(r["amount"])) for r in unmatched_rows), Decimal("0"))

    # Documents
    doc_total = conn.execute(
        "SELECT COUNT(*) as cnt FROM documents "
        f"WHERE is_void = 0 AND not_invoice_or_assimilated = 0 {payroll_filter_doc}",
        pf_params,
    ).fetchone()["cnt"]
    pf_doc_qual = payroll_filter_doc.replace("entity_id", "d.entity_id")
    doc_matched = conn.execute(
        "SELECT COUNT(DISTINCT doc_id) as cnt FROM ("
        "  SELECT a.document_id AS doc_id FROM allocations a "
        "  JOIN documents d ON d.id = a.document_id "
        f"  WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 {pf_doc_qual} "
        "  UNION "
        "  SELECT edl.document_id AS doc_id FROM entry_document_links edl "
        "  JOIN documents d ON d.id = edl.document_id "
        f"  WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 {pf_doc_qual}"
        ")",
        pf_params + pf_params,
    ).fetchone()["cnt"]
    doc_unmatched = doc_total - doc_matched

    doc_unmatched_rows = conn.execute(
        f"SELECT amount_incl_vat FROM documents "
        f"WHERE is_void = 0 AND not_invoice_or_assimilated = 0 "
        f"AND id NOT IN (SELECT document_id FROM allocations) "
        f"AND id NOT IN (SELECT document_id FROM entry_document_links) "
        f"{payroll_filter_doc}",
        pf_params,
    ).fetchall()
    doc_unmatched_amount = sum(
        (abs(Decimal(r["amount_incl_vat"])) for r in doc_unmatched_rows), Decimal("0")
    )

    return MatchStats(
        bank_booked=bank_booked,
        bank_unmatched=bank_unmatched,
        bank_unmatched_amount=bank_unmatched_amount,
        doc_matched=doc_matched,
        doc_unmatched=doc_unmatched,
        doc_unmatched_amount=doc_unmatched_amount,
    )


def allocation_audit(conn: Connection) -> dict:
    """Check for over-allocated and partially-allocated bank TXs and documents."""
    payroll_eid = _payroll_entity_id(conn)

    # Bank TXs: compare total allocated vs abs(amount)
    sql = (
        "SELECT bt.id, bt.tx_date, bt.amount, bt.counterparty_name, "
        "a.allocated_amount "
        "FROM bank_transactions bt "
        "JOIN allocations a ON a.bank_transaction_id = bt.id"
    )
    params: list = []
    if payroll_eid is not None:
        sql += " WHERE bt.entity_id != ?"
        params = [payroll_eid]
    bank_rows = conn.execute(sql, params).fetchall()
    bank_allocs: dict[int, tuple[str, str, str, Decimal]] = {}
    for r in bank_rows:
        tx_id = r["id"]
        if tx_id not in bank_allocs:
            bank_allocs[tx_id] = (r["tx_date"], r["amount"], r["counterparty_name"], Decimal("0"))
        tx_date, amount, cpty, total = bank_allocs[tx_id]
        bank_allocs[tx_id] = (tx_date, amount, cpty, total + Decimal(r["allocated_amount"] or "0"))
    # Fetch offset totals for all bank TXs that have allocations in a single
    # query and aggregate in Python. A per-TX query here is O(n) remote round
    # trips (~85 ms each) and times out on companies with thousands of allocated
    # TXs. An offset amount counts for the TX on either side.
    offset_by_tx: dict[int, Decimal] = {}
    if bank_allocs:
        offset_rows = conn.execute(
            "SELECT bank_transaction_id, offset_transaction_id, amount "
            "FROM bank_transaction_offsets"
        ).fetchall()
        for r in offset_rows:
            amt = Decimal(r["amount"])
            for side in (r["bank_transaction_id"], r["offset_transaction_id"]):
                if side in bank_allocs:
                    offset_by_tx[side] = offset_by_tx.get(side, Decimal("0")) + amt

    bank_over: list[dict] = []
    bank_partial: list[dict] = []
    for tx_id, (tx_date, amount, cpty, alloc_total) in bank_allocs.items():
        bank_abs = abs(Decimal(amount))
        remaining = bank_abs - alloc_total - offset_by_tx.get(tx_id, Decimal("0"))
        entry = {
            "id": tx_id,
            "tx_date": tx_date,
            "counterparty_name": cpty,
            "amount": str(bank_abs),
            "allocated_total": str(alloc_total),
            "remaining": str(remaining),
        }
        if remaining < Decimal("-0.01"):
            bank_over.append(entry)
        elif remaining > Decimal("0.01"):
            bank_partial.append(entry)

    # Documents: compare total allocated vs abs(amount_incl_vat). FX documents
    # (allocated_amount in EUR, amount_incl_vat in native currency) are converted
    # at the year-end rate with a 20% tolerance; FX docs with no rate are skipped.
    doc_audit_sql = (
        "SELECT d.id, d.document_date, d.supplier_or_customer, "
        "d.amount_incl_vat, d.currency, a.allocated_amount "
        "FROM documents d "
        "JOIN allocations a ON a.document_id = d.id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
    )
    doc_audit_params: list = []
    if payroll_eid is not None:
        doc_audit_sql += " AND (d.entity_id IS NULL OR d.entity_id != ?)"
        doc_audit_params = [payroll_eid]
    doc_rows = conn.execute(doc_audit_sql, doc_audit_params).fetchall()
    doc_allocs: dict[str, tuple[str, str, str, str | None, Decimal]] = {}
    for r in doc_rows:
        doc_id = r["id"]
        if doc_id not in doc_allocs:
            doc_allocs[doc_id] = (
                r["document_date"],
                r["supplier_or_customer"],
                r["amount_incl_vat"],
                r["currency"],
                Decimal("0"),
            )
        ddate, sup, amt, ccy, total = doc_allocs[doc_id]
        doc_allocs[doc_id] = (ddate, sup, amt, ccy, total + Decimal(r["allocated_amount"] or "0"))
    # Include entry_document_links amounts in document allocation totals
    edl_sql = (
        "SELECT d.id, d.document_date, d.supplier_or_customer, "
        "d.amount_incl_vat, d.currency, edl.allocated_amount "
        "FROM documents d "
        "JOIN entry_document_links edl ON edl.document_id = d.id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
    )
    edl_audit_params: list = []
    if payroll_eid is not None:
        edl_sql += " AND (d.entity_id IS NULL OR d.entity_id != ?)"
        edl_audit_params = [payroll_eid]
    edl_doc_rows = conn.execute(edl_sql, edl_audit_params).fetchall()
    for r in edl_doc_rows:
        doc_id = r["id"]
        if doc_id not in doc_allocs:
            doc_allocs[doc_id] = (
                r["document_date"],
                r["supplier_or_customer"],
                r["amount_incl_vat"],
                r["currency"],
                Decimal("0"),
            )
        ddate, sup, amt, ccy, total = doc_allocs[doc_id]
        doc_allocs[doc_id] = (ddate, sup, amt, ccy, total + Decimal(r["allocated_amount"] or "0"))
    from komptine.fx import to_reporting_currency

    fx_tolerance = Decimal("0.20")
    doc_over: list[dict] = []
    doc_partial: list[dict] = []
    for doc_id, (ddate, sup, amt, ccy, alloc_total) in doc_allocs.items():
        doc_ccy = ccy or _REPORTING_CURRENCY
        doc_abs = abs(Decimal(amt))
        if doc_ccy != _REPORTING_CURRENCY:
            # Allocations are in EUR while amount_incl_vat is in the document's
            # currency. Convert at the year-end rate (20% tolerance for the
            # bank-vs-reference spread) to catch a grossly mis-sized 1:1 match.
            # Skip when no rate exists — a native comparison would falsely flag
            # every FX doc (native amounts dwarf their EUR value).
            fiscal_year = int(ddate[:4]) if ddate else None
            if fiscal_year is None:
                continue
            try:
                doc_eur = to_reporting_currency(doc_abs, doc_ccy, fiscal_year, conn)
            except Exception:
                continue
            band = doc_eur * fx_tolerance + Decimal("0.01")
            entry = {
                "id": doc_id,
                "document_date": ddate,
                "supplier_or_customer": sup,
                "amount": f"{doc_eur} (from {doc_ccy} {doc_abs})",
                "allocated_total": str(alloc_total),
                "remaining": str(doc_eur - alloc_total),
            }
            if alloc_total - doc_eur > band:
                doc_over.append(entry)
            elif doc_eur - alloc_total > band:
                doc_partial.append(entry)
            continue
        remaining = doc_abs - alloc_total
        entry = {
            "id": doc_id,
            "document_date": ddate,
            "supplier_or_customer": sup,
            "amount": str(doc_abs),
            "allocated_total": str(alloc_total),
            "remaining": str(remaining),
        }
        if remaining < Decimal("-0.01"):
            doc_over.append(entry)
        elif remaining > Decimal("0.01"):
            doc_partial.append(entry)

    # Sign mismatches: bank TX direction vs document_type
    sign_rows = conn.execute(
        "SELECT a.id AS alloc_id, bt.id AS tx_id, bt.amount AS bank_amount, "
        "bt.tx_date, bt.counterparty_name, "
        "d.id AS doc_id, d.document_type, d.supplier_or_customer, d.document_number "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id "
        "WHERE d.is_void = 0"
    ).fetchall()
    sign_mismatches: list[dict] = []
    for r in sign_rows:
        bank_amt = Decimal(str(r["bank_amount"]))
        if not _sign_compatible(bank_amt, r["document_type"]):
            sign_mismatches.append(
                {
                    "alloc_id": r["alloc_id"],
                    "tx_id": r["tx_id"],
                    "tx_date": r["tx_date"],
                    "bank_amount": str(bank_amt),
                    "counterparty_name": r["counterparty_name"],
                    "doc_id": r["doc_id"],
                    "document_type": r["document_type"],
                    "supplier_or_customer": r["supplier_or_customer"],
                    "document_number": r["document_number"],
                }
            )

    return {
        "errors": {
            "bank_over_allocated": bank_over,
            "doc_over_allocated": doc_over,
            "sign_mismatches": sign_mismatches,
        },
        "warnings": {
            "bank_partially_allocated": bank_partial,
            "doc_partially_allocated": doc_partial,
        },
    }


def unmatched_by_entity(conn: Connection, *, year: int | None = None) -> list[dict]:
    """Return unmatched documents and undocumented bank entries grouped by entity.

    Excludes bank transactions booked to doc-exempt accounts
    (accounts.doc_required = 0).

    If *year* is given, only includes documents/transactions dated in that year.

    Documents and bank transactions dated in a closed fiscal year (a current
    ``year_snapshots`` row) or a BNB-filed year (``annual_filings.bnb_filed_at``)
    are excluded: such items can never be allocated (the ``_create_allocation``
    choke point refuses them), so surfacing them as things to match is
    misleading. Deliberate corrections go through the manual-match override /
    reopening the year, not this listing.
    """
    year_filter_doc = ""
    year_filter_tx = ""
    params_doc: list = []
    params_tx: list = []
    if year is not None:
        year_filter_doc = "AND d.document_date >= ? AND d.document_date < ? "
        params_doc = [exercise_start(conn, year), exercise_start(conn, year + 1)]
        year_filter_tx = "AND bt.tx_date >= ? AND bt.tx_date < ? "
        params_tx = [exercise_start(conn, year), exercise_start(conn, year + 1)]

    # Years that can no longer accept allocations: closed (current snapshot) or
    # BNB-filed. Mirrors the candidate-engine filters in
    # find_match_candidates_progressive.
    blocked_years = _blocked_match_years(conn)

    docs_rows = conn.execute(
        "SELECT d.id, d.document_type, d.document_date, d.supplier_or_customer, "
        "d.amount_incl_vat, d.description, d.entity_id "
        "FROM documents d "
        "LEFT JOIN allocations a ON a.document_id = d.id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 AND d.entity_id IS NOT NULL "
        "AND a.document_id IS NULL " + year_filter_doc + "ORDER BY d.entity_id, d.document_date",
        params_doc,
    ).fetchall()

    txs_rows = conn.execute(
        "SELECT bt.id, bt.tx_date, bt.amount, bt.counterparty_name, "
        "bt.free_comm, bt.entity_id "
        "FROM bank_transactions bt "
        "LEFT JOIN allocations a ON a.bank_transaction_id = bt.id "
        "WHERE bt.entity_id IS NOT NULL "
        "AND a.bank_transaction_id IS NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 "
        "  FROM journal_entries je "
        "  JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "  JOIN accounts acc ON acc.code = jel.account_code "
        "  WHERE je.bank_transaction_id = bt.id "
        "  AND acc.doc_required = 0"
        ") " + year_filter_tx + "ORDER BY bt.entity_id, bt.tx_date",
        params_tx,
    ).fetchall()

    docs_by_entity: dict[int, list[dict]] = {}
    for d in docs_rows:
        if blocked_years and exercise_of(conn, d["document_date"]) in blocked_years:
            continue
        docs_by_entity.setdefault(d["entity_id"], []).append(
            {
                k: d[k]
                for k in (
                    "id",
                    "document_type",
                    "document_date",
                    "supplier_or_customer",
                    "amount_incl_vat",
                    "description",
                )
            }
        )

    # Exclude TXs fully explained by offsets
    txs_by_entity: dict[int, list[dict]] = {}
    for t in txs_rows:
        if blocked_years and exercise_of(conn, t["tx_date"]) in blocked_years:
            continue
        off = _offset_total_for_tx(conn, t["id"])
        if off >= abs(Decimal(t["amount"])):
            continue
        txs_by_entity.setdefault(t["entity_id"], []).append(
            {k: t[k] for k in ("id", "tx_date", "amount", "counterparty_name", "free_comm")}
        )

    payroll_eid = _payroll_entity_id(conn)
    all_entity_ids = sorted(docs_by_entity.keys() | txs_by_entity.keys())
    if payroll_eid is not None:
        all_entity_ids = [eid for eid in all_entity_ids if eid != payroll_eid]
    if not all_entity_ids:
        return []

    placeholders = ",".join("?" * len(all_entity_ids))
    name_rows = conn.execute(
        f"SELECT id, name FROM entities WHERE id IN ({placeholders}) ORDER BY name",
        all_entity_ids,
    ).fetchall()
    name_map = {r["id"]: r["name"] for r in name_rows}

    result = []
    for nr in name_rows:
        eid = nr["id"]
        result.append(
            {
                "entity_id": eid,
                "entity_name": name_map[eid],
                "documents": docs_by_entity.get(eid, []),
                "bank_transactions": txs_by_entity.get(eid, []),
            }
        )
    return result


def _find_allocated_document(
    conn: Connection,
    bank_tx_id: int,
) -> str | None:
    """Find a document allocated to this bank transaction, if any."""
    row = conn.execute(
        "SELECT document_id FROM allocations WHERE bank_transaction_id = ? LIMIT 1",
        (bank_tx_id,),
    ).fetchone()
    return row["document_id"] if row else None


def book_bank_transaction(
    conn: Connection,
    bank_tx_id: int,
    account_code: str,
    bank_account_code: str | None = None,
    document_id: str | None = None,
    *,
    _commit: bool = True,
) -> int:
    """Create a 2-line gross journal entry for a bank transaction
    (expense/income ↔ bank).

    VAT balances are derived at report time from ``documents.vat_amount`` —
    no 411/451 lines are created here.

    Returns the journal entry ID.
    """
    logger.debug("book_bank_transaction: tx=%d account=%s", bank_tx_id, account_code)
    tx_row = conn.execute(
        "SELECT bt.id, bt.tx_date, bt.amount, bt.currency, bt.counterparty_name, "
        "bt.free_comm, bt.account_code AS bank_acct, e.name AS entity_name "
        "FROM bank_transactions bt "
        "LEFT JOIN entities e ON e.id = bt.entity_id "
        "WHERE bt.id = ?",
        (bank_tx_id,),
    ).fetchone()
    if tx_row is None:
        msg = f"Bank transaction {bank_tx_id} not found"
        raise ValidationError(msg)

    if bank_account_code is None:
        bank_account_code = tx_row["bank_acct"]
    if not bank_account_code:
        msg = (
            f"Bank transaction {bank_tx_id} has no account_code set. "
            f"Register the bank account first, then backfill."
        )
        raise ValidationError(msg)

    tx_amount = Decimal(tx_row["amount"])
    tx_date = tx_row["tx_date"]
    tx_currency = tx_row["currency"]
    cp_name = (
        tx_row["entity_name"]
        or tx_row["counterparty_name"]
        or tx_row["free_comm"]
        or tx_row["bank_acct"]
    )

    abs_amount = abs(tx_amount)
    is_debit_to_bank = tx_amount > Decimal("0")  # Money coming in

    # Foreign currency: set original_currency on all journal lines
    fx_kwargs: dict = {}
    if tx_currency and tx_currency != "EUR":
        fx_kwargs = {
            "original_currency": tx_currency,
            "original_amount": abs_amount,
        }

    # Resolve document: explicit param → allocation lookup
    if document_id is None:
        document_id = _find_allocated_document(conn, bank_tx_id)

    if is_debit_to_bank:
        lines = [
            JournalEntryLine(bank_account_code, abs_amount, Decimal("0"), cp_name, **fx_kwargs),
            JournalEntryLine(account_code, Decimal("0"), abs_amount, cp_name, **fx_kwargs),
        ]
    else:
        lines = [
            JournalEntryLine(account_code, abs_amount, Decimal("0"), cp_name, **fx_kwargs),
            JournalEntryLine(bank_account_code, Decimal("0"), abs_amount, cp_name, **fx_kwargs),
        ]

    journal_code = detect_journal_code(lines)
    entry_id = create_journal_entry(
        conn,
        date=tx_date,
        journal_code=journal_code,
        description=f"Bank: {cp_name}",
        lines=lines,
        bank_transaction_id=bank_tx_id,
    )

    # Create allocation if document provided
    if document_id:
        # Only create if not already allocated
        existing = conn.execute(
            "SELECT id FROM allocations WHERE bank_transaction_id = ? AND document_id = ?",
            (bank_tx_id, document_id),
        ).fetchone()
        if not existing:
            _create_allocation(
                conn,
                bank_tx_id,
                document_id,
                abs_amount,
                entry_id,
            )

    if _commit:
        conn.commit()
    return entry_id


def book_by_hand(
    conn: Connection,
    bank_tx_id: int,
    account_code: str,
    *,
    username: str,
    bank_account_code: str | None = None,
    document_id: str | None = None,
) -> int:
    """Book one bank movement on an account by hand, audited; returns the entry's id.

    The one writer behind ``POST /bank/transactions/{tx_id}/book`` and
    ``komptine bank book``: the movement's FIN entry (:func:`book_bank_transaction`),
    its document linked when one is given, and the audit row, in one transaction the
    caller commits.

    Raises:
        ValidationError: No username, an unknown or locked movement, or one already
            booked (rebook it instead).
    """
    from komptine.audit import log_audit

    if not (username or "").strip():
        raise ValidationError("booking a bank transaction by hand requires a username (audited)")
    row = conn.execute(
        "SELECT account_locked FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"Bank transaction {bank_tx_id} not found")
    if row["account_locked"]:
        raise ValidationError(f"Bank transaction {bank_tx_id} is locked — unlock it first")
    existing = conn.execute(
        "SELECT id, journal_code FROM journal_entries WHERE bank_transaction_id = ? LIMIT 1",
        (bank_tx_id,),
    ).fetchone()
    if existing is not None:
        raise ValidationError(
            f"Bank transaction {bank_tx_id} already has {existing['journal_code']} journal "
            f"entry {existing['id']}; rebook it to change the account "
            f"(PUT /bank/transactions/{bank_tx_id}/rebook)."
        )
    entry_id = book_bank_transaction(
        conn,
        bank_tx_id,
        account_code,
        bank_account_code=bank_account_code,
        document_id=document_id,
        _commit=False,
    )
    log_audit(
        conn,
        username.strip(),
        "book",
        "bank_transaction",
        bank_tx_id,
        {"account_code": {"old": None, "new": account_code}},
    )
    return entry_id


# --- Counterparty Rules ---


def _years_reading_the_rules(conn: Connection, *args, **kwargs) -> frozenset[int]:
    """The years that read a counterparty's rule: those whose return komptine prepares.

    On the invoice basis an invoice not booked yet is deducted at the rate of the
    account its counterparty's rule names. No other figure reads a rule.
    """
    from komptine.vat_filing import years_prepared

    return years_prepared(conn)


@holds("Changing this booking rule", years=_years_reading_the_rules)
def add_rule(
    conn: Connection,
    entity_id: int | None = None,
    account_code: str = "",
    description: str | None = None,
    account_code_incoming: str | None = None,
    account_code_outgoing: str | None = None,
    category: str | None = None,
) -> CounterpartyRule:
    """Add a counterparty rule linked to an entity or a category."""
    from komptine.exceptions import AccountNotFoundError

    if not entity_id and not category:
        raise ValidationError("Either entity_id or category must be provided")
    if entity_id and category:
        raise ValidationError("Cannot set both entity_id and category on a rule")
    if not account_code:
        raise ValidationError("account_code is required")

    entity_name: str | None = None
    if entity_id:
        entity_row = conn.execute(
            "SELECT id, name FROM entities WHERE id = ?", (entity_id,)
        ).fetchone()
        if entity_row is None:
            raise ValidationError(f"Entity {entity_id} not found")
        entity_name = entity_row["name"]

    for code in (account_code, account_code_incoming, account_code_outgoing):
        if code is None:
            continue
        row = conn.execute("SELECT code FROM accounts WHERE code = ?", (code,)).fetchone()
        if row is None:
            raise AccountNotFoundError(code)

    cursor = conn.execute(
        "INSERT INTO counterparty_rules "
        "(entity_id, category, default_account_code, description, "
        "account_code_incoming, account_code_outgoing) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            entity_id,
            category,
            account_code,
            description,
            account_code_incoming,
            account_code_outgoing,
        ),
    )
    conn.commit()
    return CounterpartyRule(
        id=cursor.lastrowid,
        entity_id=entity_id,
        entity_name=entity_name,
        default_account_code=account_code,
        description=description,
        category=category,
        account_code_incoming=account_code_incoming,
        account_code_outgoing=account_code_outgoing,
    )


def maybe_create_rule(
    conn: Connection,
    bank_tx_id: int,
    account_code: str,
) -> CounterpartyRule | None:
    """Create a counterparty rule if the bank tx has an entity with no existing rule.

    Best-effort: logs and returns None on failure so the caller's
    booking is not rolled back by a rule-creation glitch.
    """
    try:
        row = conn.execute(
            "SELECT entity_id FROM bank_transactions WHERE id = ?",
            (bank_tx_id,),
        ).fetchone()
        if not row or not row["entity_id"]:
            return None
        entity_id = row["entity_id"]
        if get_rule_for_entity(conn, entity_id) is not None:
            return None
        return add_rule(conn, entity_id=entity_id, account_code=account_code)
    except Exception:
        logger.warning("maybe_create_rule failed for tx %d", bank_tx_id, exc_info=True)
        return None


def list_rules(conn: Connection) -> list[CounterpartyRule]:
    """List all counterparty rules."""
    rows = conn.execute(
        "SELECT cr.id, cr.entity_id, e.name AS entity_name, "
        "cr.category, cr.default_account_code, cr.description, "
        "cr.account_code_incoming, cr.account_code_outgoing "
        "FROM counterparty_rules cr "
        "LEFT JOIN entities e ON e.id = cr.entity_id "
        "ORDER BY cr.id"
    ).fetchall()
    return [
        CounterpartyRule(
            id=r["id"],
            entity_id=r["entity_id"],
            entity_name=r["entity_name"],
            default_account_code=r["default_account_code"],
            description=r["description"],
            category=r["category"],
            account_code_incoming=r["account_code_incoming"],
            account_code_outgoing=r["account_code_outgoing"],
        )
        for r in rows
    ]


@holds("Changing this booking rule", years=_years_reading_the_rules)
def remove_rule(conn: Connection, rule_id: int) -> bool:
    """Remove a counterparty rule by ID."""
    row = conn.execute("SELECT id FROM counterparty_rules WHERE id = ?", (rule_id,)).fetchone()
    if row is None:
        msg = f"Counterparty rule {rule_id} not found"
        raise ValidationError(msg)
    conn.execute("DELETE FROM counterparty_rules WHERE id = ?", (rule_id,))
    conn.commit()
    return True


@holds("Changing this booking rule", years=_years_reading_the_rules)
def update_rule(
    conn: Connection,
    rule_id: int,
    default_account_code: str,
    description: str | None = None,
    account_code_incoming: str | None = None,
    account_code_outgoing: str | None = None,
) -> CounterpartyRule:
    """Update an existing counterparty rule."""
    from komptine.exceptions import AccountNotFoundError

    row = conn.execute(
        "SELECT cr.id, cr.entity_id, e.name AS entity_name, cr.category "
        "FROM counterparty_rules cr LEFT JOIN entities e ON e.id = cr.entity_id "
        "WHERE cr.id = ?",
        (rule_id,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"Counterparty rule {rule_id} not found")

    for code in (default_account_code, account_code_incoming, account_code_outgoing):
        if code is None:
            continue
        acct = conn.execute("SELECT code FROM accounts WHERE code = ?", (code,)).fetchone()
        if acct is None:
            raise AccountNotFoundError(code)

    conn.execute(
        "UPDATE counterparty_rules SET "
        "default_account_code = ?, description = ?, "
        "account_code_incoming = ?, account_code_outgoing = ? "
        "WHERE id = ?",
        (
            default_account_code,
            description,
            account_code_incoming,
            account_code_outgoing,
            rule_id,
        ),
    )
    conn.commit()
    return CounterpartyRule(
        id=rule_id,
        entity_id=row["entity_id"],
        entity_name=row["entity_name"],
        default_account_code=default_account_code,
        description=description,
        category=row["category"],
        account_code_incoming=account_code_incoming,
        account_code_outgoing=account_code_outgoing,
    )


def get_rule_for_entity(
    conn: Connection,
    entity_id: int,
) -> CounterpartyRule | None:
    """Find the rule for a given entity.

    Resolution order: direct entity rule > category rule.
    """
    rules = list_rules(conn)
    for rule in rules:
        if rule.entity_id == entity_id:
            return rule

    # Fall back to category rule
    cat_row = conn.execute("SELECT category FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if cat_row and cat_row["category"]:
        category = cat_row["category"]
        for rule in rules:
            if rule.category == category:
                return rule

    return None


@dataclass
class BookedEntry:
    """Single auto-book result with provenance for UI unlinking."""

    bank_tx_id: int
    description: str
    rule: CounterpartyRule
    counterparty_name: str | None
    match_source: str  # "entity_rule", "category_rule", "text_rule", "own_entity"
    account_code: str = ""
    account_label: str = ""
    entity_id: int | None = None
    entity_name: str = ""
    amount: Decimal | None = None
    source_entity_id: int | None = None  # entity whose category was used (category_rule only)


@dataclass(frozen=True)
class LineWithoutParty:
    """An unbooked bank line auto-book skipped because no entity is linked to it."""

    bank_tx_id: int
    tx_date: str
    amount: Decimal
    counterparty_name: str | None
    communication: str | None


@dataclass(frozen=True)
class SettledOpenItem:
    """A bank line booked on a trade account as the payment of an invoice booked unpaid."""

    bank_tx_id: int
    document_id: str
    document_number: str
    counterparty: str
    account_code: str
    amount: Decimal


@dataclass(frozen=True)
class OpenItemCandidates:
    """An unbooked bank line left alone: its counterparty has invoices booked unpaid and
    still open, and which one it pays is not clear."""

    bank_tx_id: int
    tx_date: str
    amount: Decimal
    counterparty_name: str | None
    #: (document id, document number, amount still open)
    documents: tuple[tuple[str, str, Decimal], ...]
    reason: str = ""


@dataclass
class AutoBookResult:
    """Outcome of an auto_book_bank_to_account run, including diagnostic counters.

    ``no_party`` lists the lines skipped for want of an entity, to be given one (they
    never block the run); ``no_text`` counts the skipped lines that carry neither a
    counterparty name nor a communication. ``settled`` lists the lines booked as the
    payment of an invoice booked unpaid at a closing date, ``open_item_candidates``
    those left unbooked because which such invoice they pay is not clear.
    """

    booked: list[BookedEntry]
    rebooked: list[tuple[int, str]] = field(default_factory=list)
    candidates: int = 0
    no_text: int = 0
    no_rule_match: int = 0
    no_party: list[LineWithoutParty] = field(default_factory=list)
    settled: list[SettledOpenItem] = field(default_factory=list)
    open_item_candidates: list[OpenItemCandidates] = field(default_factory=list)


def _is_busy(exc: Exception) -> bool:
    msg = str(exc)
    return "SQLITE_BUSY" in msg or "database is locked" in msg


def auto_book_bank_to_account(
    conn: Connection,
    dry_run: bool = False,
    year: int | None = None,
    tx_ids: list[int] | None = None,
    *,
    username: str | None = None,
) -> AutoBookResult:
    """Auto-book unbooked bank transactions using counterparty rules.

    Also rebooks already-booked own-entity transfers to account 580
    if they are currently on a different account (unless locked).

    Transfers where the counterparty entity matches the company's own entity
    (``company_info.own_entity_id``) are booked to account 580 automatically.
    Each other candidate is booked by its entity's rule, else its category's rule,
    else a rule whose entity's name or alias its counterparty_name, then its free_comm,
    contains (case-insensitive substring, first match wins). A candidate without an
    entity is never booked: it is skipped and listed in ``no_party``.

    Before any rule, a candidate that pays an invoice booked unpaid at a closing date
    settles it on its trade account (``open_items.settlement_plan``), audited under
    ``username`` (``auto-book`` when the run names nobody). One whose counterparty has
    such invoices open without it being clear which it pays is left unbooked and
    listed in ``open_item_candidates``: a rule would put on the result what the
    closing entry already put there.
    """
    logger.info("auto_book: starting (dry_run=%s, year=%s)", dry_run, year)
    booked: list[BookedEntry] = []
    rebooked: list[tuple[int, str]] = []

    own_entity_row = conn.execute(
        "SELECT value FROM company_info WHERE key = 'own_entity_id'"
    ).fetchone()
    own_entity_id: int | None = int(own_entity_row["value"]) if own_entity_row else None

    _internal = "580"

    # Preload account labels for readable descriptions
    acct_label: dict[str, str] = {
        r["code"]: r["label"] for r in conn.execute("SELECT code, label FROM accounts").fetchall()
    }

    # Phase 1: rebook own-entity txs that are booked to the wrong account
    if own_entity_id:
        _p1_sql = (
            "SELECT bt.id, MIN(jel.account_code) AS target_acct, "
            "je.id AS entry_id "
            "FROM bank_transactions bt "
            "JOIN journal_entries je "
            "  ON je.bank_transaction_id = bt.id "
            "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "  AND jel.account_code NOT LIKE '5%' "
            "WHERE bt.entity_id = ? "
            "AND COALESCE(bt.account_locked, 0) = 0 "
        )
        _p1_params: list = [own_entity_id]
        if year is not None:
            _p1_sql += f"AND {load_closing(conn).sql_year('bt.tx_date')} = ? "
            _p1_params.append(year)
        if tx_ids is not None:
            ph1 = ",".join("?" * len(tx_ids))
            _p1_sql += f"AND bt.id IN ({ph1}) "
            _p1_params.extend(tx_ids)
        _p1_sql += "GROUP BY bt.id, je.id ORDER BY bt.tx_date"
        misbooked = conn.execute(_p1_sql, _p1_params).fetchall()
        for mb in misbooked:
            if mb["target_acct"] == _internal:
                continue
            if not dry_run:
                conn.commit()
                conn.execute("BEGIN")
                delete_journal_entry(
                    conn,
                    mb["entry_id"],
                    f"Auto-rebook own-entity to {_internal}",
                )
                book_bank_transaction(conn, mb["id"], _internal, _commit=False)
            desc = (
                f"TX #{mb['id']}: {mb['target_acct']} → {_internal} "
                f"{acct_label.get(_internal, '')} (internal transfer)"
            )
            rebooked.append((mb["id"], desc))

    # Phase 2: book unbooked transactions, committing every 10 bookings.
    conn.commit()
    # Read phase — no transaction needed; avoids holding a lock during preloading.

    _p2_sql = (
        "SELECT bt.id, bt.tx_date, bt.counterparty_name, bt.free_comm, bt.structured_comm, "
        "bt.amount, bt.entity_id, e.name AS entity_name "
        "FROM bank_transactions bt "
        "LEFT JOIN entities e ON e.id = bt.entity_id "
        "WHERE COALESCE(bt.account_locked, 0) = 0 "
        "AND bt.id NOT IN ("
        "  SELECT bank_transaction_id FROM journal_entries "
        "  WHERE bank_transaction_id IS NOT NULL"
        ") "
    )
    _p2_params: list = []
    if year is not None:
        _p2_sql += f"AND {load_closing(conn).sql_year('bt.tx_date')} = ? "
        _p2_params.append(year)
    if tx_ids is not None:
        ph2 = ",".join("?" * len(tx_ids))
        _p2_sql += f"AND bt.id IN ({ph2}) "
        _p2_params.extend(tx_ids)
    _p2_sql += "ORDER BY bt.tx_date"
    rows = conn.execute(_p2_sql, _p2_params).fetchall()

    _check_unmapped_bank_counterparties(conn, year=year)
    candidate_count = len(rows)

    # Phase 1.5: the payment of an invoice booked unpaid at a closing date settles it on
    # its trade account, before a rule could book it on the result a second time.
    from komptine import open_items as _open_items

    settled: list[SettledOpenItem] = []
    open_item_candidates: list[OpenItemCandidates] = []
    plan = _open_items.settlement_plan(conn, rows)
    for row in rows:
        hit = plan.get(row["id"])
        if hit is None:
            continue
        refused = ""
        if not isinstance(hit, tuple) and not dry_run:
            try:
                _open_items.settle(
                    conn, row["id"], hit.document_id, username=username or "auto-book"
                )
            except KomptineError as exc:  # a refusal, a closed year: left to the human
                conn.rollback()
                refused = str(exc)
        if isinstance(hit, tuple) or refused:
            items = hit if isinstance(hit, tuple) else (hit,)
            open_item_candidates.append(
                OpenItemCandidates(
                    bank_tx_id=row["id"],
                    tx_date=row["tx_date"],
                    amount=Decimal(row["amount"]),
                    counterparty_name=row["counterparty_name"],
                    documents=tuple((i.document_id, i.document_number, i.open) for i in items),
                    reason=refused,
                )
            )
            continue
        settled.append(
            SettledOpenItem(
                bank_tx_id=row["id"],
                document_id=hit.document_id,
                document_number=hit.document_number,
                counterparty=hit.counterparty,
                account_code=hit.account_code,
                amount=min(abs(Decimal(row["amount"])), hit.open),
            )
        )
    rows = [row for row in rows if row["id"] not in plan]

    no_text = 0
    no_rule_match = 0
    no_party: list[LineWithoutParty] = []
    own_rule = CounterpartyRule(
        id=0,
        entity_id=own_entity_id or 0,
        entity_name="(own company)",
        default_account_code=_internal,
        description="internal transfer",
    )

    # Preload rules, aliases, and entity names once to avoid N round-trips to Turso
    all_rules = list_rules(conn)
    entity_rules = [r for r in all_rules if r.entity_id]
    rule_by_entity: dict[int, CounterpartyRule] = {r.entity_id: r for r in entity_rules}
    rule_by_category: dict[str, CounterpartyRule] = {r.category: r for r in all_rules if r.category}

    # Preload entity categories for category-rule fallback
    entity_category_map: dict[int, str] = {}
    if rule_by_category:
        cat_rows = conn.execute(
            "SELECT id, category FROM entities WHERE category IS NOT NULL"
        ).fetchall()
        for cr in cat_rows:
            entity_category_map[cr["id"]] = cr["category"]

    if entity_rules:
        entity_ids = [r.entity_id for r in entity_rules]
        ph = ",".join("?" * len(entity_ids))
        alias_rows = conn.execute(
            f"SELECT entity_id, alias FROM entity_aliases WHERE entity_id IN ({ph})",
            entity_ids,
        ).fetchall()
        entity_name_rows = conn.execute(
            f"SELECT id, LOWER(name) AS name FROM entities WHERE id IN ({ph})",
            entity_ids,
        ).fetchall()
        entity_to_names: dict[int, list[str]] = {}
        for r in entity_name_rows:
            entity_to_names.setdefault(r["id"], []).append(r["name"])
        for r in alias_rows:
            entity_to_names.setdefault(r["entity_id"], []).append(r["alias"].lower())
    else:
        entity_to_names = {}

    def _find_rule_by_text(*texts: str | None) -> CounterpartyRule | None:
        """Match rules by alias substring against given texts (no DB calls)."""
        haystacks = [t.lower() for t in texts if t]
        if not haystacks:
            return None
        for hay in haystacks:
            for eid, names in entity_to_names.items():
                for name in names:
                    if name in hay:
                        return rule_by_entity[eid]
        return None

    def _resolve_row(row):
        """Determine booking target for a row.

        Returns (account_code, rule, match_source, source_entity_id) or None to skip.
        """
        nonlocal no_text, no_rule_match
        if own_entity_id and row["entity_id"] == own_entity_id:
            return _internal, own_rule, "own_entity", None

        cp = row["counterparty_name"]
        fc = row["free_comm"]
        if not row["entity_id"]:
            # Only a line whose counterparty name no entity carries blocks the run
            # (_check_unmapped_bank_counterparties); one without a name is listed instead.
            no_party.append(
                LineWithoutParty(
                    bank_tx_id=row["id"],
                    tx_date=row["tx_date"],
                    amount=Decimal(row["amount"]),
                    counterparty_name=cp,
                    communication=fc or row["structured_comm"],
                )
            )
            if not cp and not fc:
                no_text += 1
            return None

        match_source = "entity_rule"
        source_entity_id = None
        rule = rule_by_entity.get(row["entity_id"])
        if rule is None:
            cat = entity_category_map.get(row["entity_id"])
            if cat:
                rule = rule_by_category.get(cat)
                if rule is not None:
                    match_source = "category_rule"
                    source_entity_id = row["entity_id"]
        if rule is None:
            if not cp and not fc:
                no_text += 1
                return None
            rule = _find_rule_by_text(cp, fc)
            if rule is not None:
                match_source = "text_rule"

        if rule is None:
            no_rule_match += 1
            return None

        tx_amount = Decimal(row["amount"])
        return rule.resolve(tx_amount), rule, match_source, source_entity_id

    # pending_batch tracks (row, account_code) for uncommitted bookings so we
    # can replay them after a SQLITE_BUSY rollback.
    pending_batch: list[tuple] = []

    def _flush_batch():
        conn.commit()
        conn.execute("BEGIN")
        pending_batch.clear()

    def _book_one(row, account_code):
        import time

        for attempt in range(8):
            try:
                book_bank_transaction(conn, row["id"], account_code, _commit=False)
                return
            except OperationalError as exc:
                if not _is_busy(exc):
                    raise
                logger.warning(
                    "SQLITE_BUSY booking TX %d (attempt %d), replaying batch after delay",
                    row["id"],
                    attempt + 1,
                )
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                delay = 0.5 * (2**attempt)
                time.sleep(delay)
                conn.execute("BEGIN")
                for prev_row, prev_acct in pending_batch:
                    book_bank_transaction(conn, prev_row["id"], prev_acct, _commit=False)
        raise OperationalError(f"SQLITE_BUSY: gave up booking TX {row['id']} after 8 attempts")

    # Write phase — BEGIN only when we're ready to write.
    _tx_started = False

    try:
        for row in rows:
            resolved = _resolve_row(row)
            if resolved is None:
                continue
            account_code, rule, match_source, source_entity_id = resolved

            if not dry_run:
                if not _tx_started:
                    conn.execute("BEGIN")
                    _tx_started = True
                _book_one(row, account_code)
                pending_batch.append((row, account_code))
                if len(pending_batch) >= 10:
                    _flush_batch()

            desc = (
                f"TX #{row['id']} → {account_code} {acct_label.get(account_code, '')} "
                f"({rule.description or rule.entity_name})"
            )
            booked.append(
                BookedEntry(
                    row["id"],
                    desc,
                    rule,
                    row["counterparty_name"],
                    match_source,
                    account_code=account_code,
                    account_label=acct_label.get(account_code, ""),
                    entity_id=row["entity_id"] if match_source != "own_entity" else own_entity_id,
                    entity_name=row["entity_name"]
                    or (rule.entity_name if match_source != "own_entity" else "")
                    or "",
                    amount=Decimal(row["amount"]),
                    source_entity_id=source_entity_id,
                )
            )

        if pending_batch:
            conn.commit()
    except Exception:
        if _tx_started:
            conn.execute("ROLLBACK")
        raise

    logger.info(
        "auto_book: done — %d booked, %d rebooked, %d candidates, %d no_party, %d no_text, "
        "%d no_rule",
        len(booked),
        len(rebooked),
        candidate_count,
        len(no_party),
        no_text,
        no_rule_match,
    )
    return AutoBookResult(
        booked=booked,
        rebooked=rebooked,
        candidates=candidate_count,
        no_text=no_text,
        no_rule_match=no_rule_match,
        no_party=no_party,
        settled=settled,
        open_item_candidates=open_item_candidates,
    )


@dataclass(frozen=True)
class RecalcResult:
    """Result of a single recalculated entry."""

    old_entry_id: int
    new_entry_id: int
    bank_tx_id: int
    had_document: bool


def recalculate_vat_entries(
    conn: Connection,
    *,
    username: str,
    dry_run: bool = False,
) -> list[RecalcResult]:
    """Delete legacy journal entries that contain 411/451 lines and rebook
    them as simple 2-line gross entries (expense/income ↔ bank).

    VAT is not split into 411/451 lines on journal entries; those balances
    are derived at report time from ``documents.vat_amount``.  This function
    converts entries that carry such a split.

    Each deletion records ``username`` in ``entry_deletions``, and each rebook
    writes an audit row in the same transaction.

    Returns a list of RecalcResult for each corrected entry.
    """
    from komptine.audit import log_audit

    if not (username or "").strip():
        raise ValidationError("recalculate_vat_entries requires a username for the audit trail")
    username = username.strip()
    rows = conn.execute(
        "SELECT DISTINCT je.id, je.bank_transaction_id "
        "FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE jel.account_code IN ('411', '451') "
        "AND je.bank_transaction_id IS NOT NULL "
        "ORDER BY je.id"
    ).fetchall()

    if dry_run:
        results = []
        for row in rows:
            doc_id = _find_allocated_document(conn, row["bank_transaction_id"])
            results.append(
                RecalcResult(
                    old_entry_id=row["id"],
                    new_entry_id=0,
                    bank_tx_id=row["bank_transaction_id"],
                    had_document=doc_id is not None,
                )
            )
        return results

    results: list[RecalcResult] = []
    for row in rows:
        entry_id = row["id"]
        bank_tx_id = row["bank_transaction_id"]

        target_line = conn.execute(
            "SELECT account_code, debit, credit FROM journal_entry_lines "
            "WHERE entry_id = ? AND account_code NOT IN ('411', '451') "
            "AND account_code NOT LIKE '5%' "
            "LIMIT 1",
            (entry_id,),
        ).fetchone()
        if target_line is None:
            continue
        account_code = target_line["account_code"]

        doc_id = _find_allocated_document(conn, bank_tx_id)

        bank_line = conn.execute(
            "SELECT account_code FROM journal_entry_lines "
            "WHERE entry_id = ? AND account_code LIKE '5%' "
            "LIMIT 1",
            (entry_id,),
        ).fetchone()
        bank_account_code = bank_line["account_code"] if bank_line else None

        conn.commit()
        conn.execute("BEGIN")
        reason = "Recalculate VAT from document amounts"
        delete_journal_entry(conn, entry_id, reason, deleted_by=username)

        new_id = book_bank_transaction(
            conn,
            bank_tx_id,
            account_code,
            bank_account_code=bank_account_code,
            _commit=False,
        )
        log_audit(
            conn,
            username,
            "rebook",
            "journal_entry",
            entry_id,
            {"entry_id": {"old": entry_id, "new": new_id}, "reason": reason},
        )

        results.append(
            RecalcResult(
                old_entry_id=entry_id,
                new_entry_id=new_id,
                bank_tx_id=bank_tx_id,
                had_document=doc_id is not None,
            )
        )

    conn.commit()
    return results


@dataclass(frozen=True)
class BulkRebookResult:
    """Result of a single rebooked transaction."""

    bank_tx_id: int
    old_entry_id: int
    new_entry_id: int
    counterparty: str | None
    old_account: str
    new_account: str


def bulk_rebook(
    conn: Connection,
    source_account: str,
    target_account: str,
    counterparty_pattern: str | None = None,
    entity_id: int | None = None,
    dry_run: bool = False,
) -> list[BulkRebookResult]:
    """Rebook all bank transactions from one account to another.

    Finds journal entries whose non-bank line targets *source_account*,
    optionally filtered by a case-insensitive counterparty substring match
    or by entity_id, then deletes and re-books each to *target_account*.
    """
    query = (
        "SELECT je.id AS entry_id, je.bank_transaction_id, "
        "bt.counterparty_name "
        "FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "WHERE je.bank_transaction_id IS NOT NULL "
        "AND jel.account_code = ? "
        "AND COALESCE(bt.account_locked, 0) = 0 "
    )
    q_params: list = [source_account]
    if entity_id is not None:
        query += "AND bt.entity_id = ? "
        q_params.append(entity_id)
    query += "ORDER BY je.id"
    rows = conn.execute(query, q_params).fetchall()

    if counterparty_pattern:
        pat = counterparty_pattern.lower()
        rows = [r for r in rows if r["counterparty_name"] and pat in r["counterparty_name"].lower()]

    if dry_run:
        return [
            BulkRebookResult(
                bank_tx_id=r["bank_transaction_id"],
                old_entry_id=r["entry_id"],
                new_entry_id=0,
                counterparty=r["counterparty_name"],
                old_account=source_account,
                new_account=target_account,
            )
            for r in rows
        ]

    results: list[BulkRebookResult] = []
    for r in rows:
        old_id = r["entry_id"]
        bank_tx_id = r["bank_transaction_id"]

        conn.commit()
        conn.execute("BEGIN")
        delete_journal_entry(conn, old_id, f"Bulk rebook: {source_account} → {target_account}")

        new_id = book_bank_transaction(conn, bank_tx_id, target_account)

        results.append(
            BulkRebookResult(
                bank_tx_id=bank_tx_id,
                old_entry_id=old_id,
                new_entry_id=new_id,
                counterparty=r["counterparty_name"],
                old_account=source_account,
                new_account=target_account,
            )
        )

    conn.commit()
    return results


def _booked_account_practice(
    conn: Connection,
    year: int | None = None,
    include_locked: bool = False,
) -> list[Row]:
    """Booked bank transactions grouped by (entity, target account).

    Each row carries per-direction counts (``incoming_count``/``outgoing_count``)
    and totals for one (entity, non-55x target account) pair. Shared dominant-
    account source for :func:`attribution_audit` and
    :func:`seed_rules_from_history` so both see the same booking practice.

    ``include_locked`` — the audit excludes account-locked transactions (they
    cannot be rebooked anyway); rule seeding includes them (a locked booking is
    verified history, the strongest classification signal).
    """
    date_clause = ""
    params: list[str] = []
    if year is not None:
        date_clause = "AND bt.tx_date >= ? AND bt.tx_date <= ? "
        params = [exercise_start(conn, year), exercise_end(conn, year)]
    lock_clause = "" if include_locked else "AND COALESCE(bt.account_locked, 0) = 0 "

    return conn.execute(
        "SELECT bt.entity_id, e.name AS entity_name, "
        "jel.account_code AS target_account, a.label AS account_label, "
        "COUNT(*) AS tx_count, "
        "SUM(CASE WHEN CAST(bt.amount AS REAL) > 0 THEN 1 ELSE 0 END) AS incoming_count, "
        "SUM(CASE WHEN CAST(bt.amount AS REAL) < 0 THEN 1 ELSE 0 END) AS outgoing_count, "
        "(SUM(CASE WHEN CAST(bt.amount AS REAL) > 0 "
        f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) AS total_incoming, "
        "(SUM(CASE WHEN CAST(bt.amount AS REAL) < 0 "
        f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) AS total_outgoing "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "JOIN entities e ON e.id = bt.entity_id "
        "LEFT JOIN accounts a ON a.code = jel.account_code "
        "WHERE bt.entity_id IS NOT NULL "
        "AND jel.account_code NOT LIKE '55%' "
        + lock_clause
        + date_clause
        + "GROUP BY bt.entity_id, jel.account_code "
        "ORDER BY e.name, jel.account_code",
        params,
    ).fetchall()


def attribution_audit(
    conn: Connection,
    year: int | None = None,
) -> dict:
    """Compare entity rules against actual bank transaction attribution.

    Returns three sections:
    - discrepancies: entities where booked accounts diverge from the rule
    - unattributed: entities with unbooked bank transactions (no journal entry)
    - split_entities: entities with transactions booked to multiple accounts
    """
    date_clause = ""
    params: list[str] = []
    if year is not None:
        date_clause = "AND bt.tx_date >= ? AND bt.tx_date <= ? "
        params = [exercise_start(conn, year), exercise_end(conn, year)]

    # --- Section 1: booked transactions grouped by (entity, target_account) ---
    booked_rows = _booked_account_practice(conn, year=year, include_locked=False)

    practice_by_entity: dict[int, list[dict]] = {}
    entity_names: dict[int, str] = {}
    for r in booked_rows:
        eid = r["entity_id"]
        entity_names[eid] = r["entity_name"]
        practice_by_entity.setdefault(eid, []).append(
            {
                "account_code": r["target_account"],
                "account_label": r["account_label"] or "",
                "tx_count": r["tx_count"],
                "incoming_count": r["incoming_count"],
                "outgoing_count": r["outgoing_count"],
                "total_incoming": str(Decimal(str(r["total_incoming"])).quantize(Decimal("0.01"))),
                "total_outgoing": str(Decimal(str(r["total_outgoing"])).quantize(Decimal("0.01"))),
            }
        )

    rules = list_rules(conn)
    rule_by_entity: dict[int, CounterpartyRule] = {}
    for rule in rules:
        if rule.entity_id:
            rule_by_entity[rule.entity_id] = rule

    cat_rules: dict[str, CounterpartyRule] = {}
    for rule in rules:
        if rule.category and not rule.entity_id:
            cat_rules[rule.category] = rule

    all_eids = set(practice_by_entity.keys())

    # --- Section 2: unbooked transactions grouped by entity ---
    unbooked_rows = conn.execute(
        "SELECT bt.entity_id, e.name AS entity_name, "
        "COUNT(*) AS tx_count, "
        "(SUM(CASE WHEN CAST(bt.amount AS REAL) > 0 "
        f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) AS total_incoming, "
        "(SUM(CASE WHEN CAST(bt.amount AS REAL) < 0 "
        f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) AS total_outgoing "
        "FROM bank_transactions bt "
        "JOIN entities e ON e.id = bt.entity_id "
        "LEFT JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "WHERE bt.entity_id IS NOT NULL "
        "AND je.id IS NULL " + date_clause + "GROUP BY bt.entity_id "
        "ORDER BY tx_count DESC, e.name",
        params,
    ).fetchall()

    unbooked_by_entity: dict[int, dict] = {}
    for r in unbooked_rows:
        all_eids.add(r["entity_id"])
        entity_names[r["entity_id"]] = r["entity_name"]
        unbooked_by_entity[r["entity_id"]] = {
            "tx_count": r["tx_count"],
            "total_incoming": str(Decimal(str(r["total_incoming"])).quantize(Decimal("0.01"))),
            "total_outgoing": str(Decimal(str(r["total_outgoing"])).quantize(Decimal("0.01"))),
        }

    entity_categories: dict[int, str | None] = {}
    if all_eids:
        eids_list = list(all_eids)
        ph = ",".join("?" * len(eids_list))
        cat_rows = conn.execute(
            f"SELECT id, category FROM entities WHERE id IN ({ph})", eids_list
        ).fetchall()
        for r in cat_rows:
            entity_categories[r["id"]] = r["category"]

    def _resolve_rule(eid: int) -> CounterpartyRule | None:
        rule = rule_by_entity.get(eid)
        if rule:
            return rule
        cat = entity_categories.get(eid)
        if cat:
            return cat_rules.get(cat)
        return None

    # Pre-fetch account labels for rule account codes
    rule_acct_codes: set[str] = set()
    for eid in practice_by_entity:
        rule = _resolve_rule(eid)
        if rule:
            rule_acct_codes.add(rule.default_account_code)
            if rule.account_code_incoming:
                rule_acct_codes.add(rule.account_code_incoming)
            if rule.account_code_outgoing:
                rule_acct_codes.add(rule.account_code_outgoing)
    acct_labels: dict[str, str] = {}
    if rule_acct_codes:
        ph = ",".join("?" * len(rule_acct_codes))
        label_rows = conn.execute(
            f"SELECT code, label FROM accounts WHERE code IN ({ph})",
            list(rule_acct_codes),
        ).fetchall()
        acct_labels = {r["code"]: r["label"] for r in label_rows}

    # Build discrepancies
    discrepancies: list[dict] = []
    for eid, practices in practice_by_entity.items():
        rule = _resolve_rule(eid)

        rule_info: dict | None = None
        if rule:
            rule_info = {
                "rule_id": rule.id,
                "default_account_code": rule.default_account_code,
                "default_account_label": acct_labels.get(rule.default_account_code, ""),
                "account_code_incoming": rule.account_code_incoming,
                "account_label_incoming": acct_labels.get(rule.account_code_incoming or "", ""),
                "account_code_outgoing": rule.account_code_outgoing,
                "account_label_outgoing": acct_labels.get(rule.account_code_outgoing or "", ""),
                "description": rule.description,
                "is_category_rule": rule.category is not None and rule.entity_id is None,
            }

        mismatches: list[dict] = []
        for p in practices:
            acct = p["account_code"]
            if not rule:
                continue
            is_mismatch = False
            if p["incoming_count"] > 0:
                expected = rule.account_code_incoming or rule.default_account_code
                if acct != expected:
                    is_mismatch = True
            if p["outgoing_count"] > 0:
                expected = rule.account_code_outgoing or rule.default_account_code
                if acct != expected:
                    is_mismatch = True
            if is_mismatch:
                mismatches.append(p)

        has_split = len(practices) > 1
        has_rule_mismatch = len(mismatches) > 0

        if not has_split and not has_rule_mismatch:
            continue

        discrepancies.append(
            {
                "entity_id": eid,
                "entity_name": entity_names[eid],
                "rule": rule_info,
                "practice": practices,
                "mismatches": mismatches,
                "has_split": has_split,
                "has_rule_mismatch": has_rule_mismatch,
            }
        )

    # Build unattributed list
    unattributed: list[dict] = []
    for r in unbooked_rows:
        eid = r["entity_id"]
        rule = _resolve_rule(eid)
        unattributed.append(
            {
                "entity_id": eid,
                "entity_name": r["entity_name"],
                "tx_count": r["tx_count"],
                "total_incoming": str(Decimal(str(r["total_incoming"])).quantize(Decimal("0.01"))),
                "total_outgoing": str(Decimal(str(r["total_outgoing"])).quantize(Decimal("0.01"))),
                "has_rule": rule is not None,
                "rule_id": rule.id if rule else None,
                "rule_account": rule.default_account_code if rule else None,
            }
        )

    # --- Section 3: entities booked to multiple accounts (all txs) ---
    split_rows = conn.execute(
        "SELECT bt.entity_id, e.name AS entity_name, "
        "jel.account_code, a.label AS account_label, "
        "COUNT(*) AS tx_count, "
        f"{sql_money_sum('bt.amount')} AS total "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "JOIN entities e ON e.id = bt.entity_id "
        "LEFT JOIN accounts a ON a.code = jel.account_code "
        "WHERE bt.entity_id IS NOT NULL "
        "AND jel.account_code NOT LIKE '55%' "
        + date_clause
        + "GROUP BY bt.entity_id, jel.account_code "
        "ORDER BY e.name, jel.account_code",
        params,
    ).fetchall()

    split_by_entity: dict[int, list[dict]] = {}
    split_names: dict[int, str] = {}
    for r in split_rows:
        eid = r["entity_id"]
        split_names[eid] = r["entity_name"]
        split_by_entity.setdefault(eid, []).append(
            {
                "account_code": r["account_code"],
                "account_label": r["account_label"] or "",
                "tx_count": r["tx_count"],
                "total": str(Decimal(str(r["total"])).quantize(Decimal("0.01"))),
            }
        )

    split_entities: list[dict] = []
    all_split_eids = set(split_by_entity.keys()) | set(unbooked_by_entity.keys())
    for eid in all_split_eids:
        accounts = split_by_entity.get(eid, [])
        unbooked = unbooked_by_entity.get(eid)
        has_multiple_accounts = len(accounts) >= 2
        has_unbooked = unbooked is not None and unbooked["tx_count"] > 0
        if not has_multiple_accounts and not has_unbooked:
            continue
        if not has_multiple_accounts and has_unbooked and len(accounts) == 0:
            continue
        total_txs = sum(a["tx_count"] for a in accounts)
        name = split_names.get(eid) or entity_names.get(eid, "")
        entry: dict = {
            "entity_id": eid,
            "entity_name": name,
            "total_tx_count": total_txs + (unbooked["tx_count"] if unbooked else 0),
            "accounts": accounts,
        }
        if unbooked:
            entry["unbooked"] = unbooked
        split_entities.append(entry)
    split_entities.sort(key=lambda e: e["total_tx_count"], reverse=True)

    # --- Section 4: all entities ranked by booked tx count (for bulk locking) ---
    lock_rows = conn.execute(
        "SELECT bt.entity_id, e.name AS entity_name, "
        "COUNT(*) AS total, "
        "SUM(CASE WHEN COALESCE(bt.account_locked, 0) = 1 "
        "THEN 1 ELSE 0 END) AS locked, "
        "SUM(CASE WHEN COALESCE(bt.account_locked, 0) = 0 "
        "THEN 1 ELSE 0 END) AS unlocked, "
        "GROUP_CONCAT(DISTINCT jel.account_code) AS accounts "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "JOIN entities e ON e.id = bt.entity_id "
        "WHERE bt.entity_id IS NOT NULL "
        "AND jel.account_code NOT LIKE '55%' " + date_clause + "GROUP BY bt.entity_id "
        "ORDER BY COUNT(*) DESC",
        params,
    ).fetchall()

    entity_locks: list[dict] = []
    for r in lock_rows:
        entity_locks.append(
            {
                "entity_id": r["entity_id"],
                "entity_name": r["entity_name"],
                "total": r["total"],
                "locked": r["locked"],
                "unlocked": r["unlocked"],
                "accounts": r["accounts"] or "",
            }
        )

    return {
        "discrepancies": discrepancies,
        "unattributed": unattributed,
        "split_entities": split_entities,
        "entity_locks": entity_locks,
    }


# Target accounts that carry no classification signal: 55x = bank/cash side,
# 58x = internal transfers. Never seeded as rule accounts, and excluded from
# purity computation (a transfer booking is not a mis-classification).
def _is_transfer_account(code: str) -> bool:
    return code.startswith("55") or code.startswith("58")


@holds("Changing the booking rules", years=_years_reading_the_rules)
def seed_rules_from_history(
    conn: Connection,
    year: int,
    min_count: int = 2,
    min_purity: float = 0.9,
    apply: bool = False,
    categories: bool = False,
) -> list[dict]:
    """Propose (and optionally create) counterparty rules from booked history.

    For each entity with booked bank transactions in *year* the dominant
    target account is computed per direction (outgoing/incoming) from the
    same practice data :func:`attribution_audit` uses. A direction proposes a
    rule when the dominant account has at least *min_count* transactions and
    purity (dominant count / direction total) >= *min_purity*.

    Existing rules are NEVER overwritten: entities already covered by an
    entity rule or by their category's rule report ``skip_existing``.
    Skipped entirely (no proposal rows): ``is_intermediary`` entities, the
    own entity (``company_info.own_entity_id`` — internal transfers), and
    bookings to 55x/58x accounts (transfer legs, no classification signal).

    With ``categories=True``, additionally proposes CATEGORY rules: for each
    entity category with no category rule, member entities' bookings are
    pooled (both directions) and a rule is proposed when the pooled dominant
    account passes the same thresholds.

    ``apply=False`` returns proposals only; ``apply=True`` creates one rule
    per entity (combining qualifying directions) and per qualifying category.

    Each proposal dict: entity_id, entity_name, category, direction
    ('outgoing'|'incoming'|'all'), account_code, tx_count (dominant-account
    transactions), purity, action ('create'|'skip_existing'|'skip_impure'|
    'skip_low_count'), and rule_id when a rule was created.
    """
    rows = _booked_account_practice(conn, year=year, include_locked=True)

    own_entity_row = conn.execute(
        "SELECT value FROM company_info WHERE key = 'own_entity_id'"
    ).fetchone()
    own_entity_id: int | None = int(own_entity_row["value"]) if own_entity_row else None

    all_rules = list_rules(conn)
    ruled_entity_ids = {r.entity_id for r in all_rules if r.entity_id}
    ruled_categories = {r.category for r in all_rules if r.category}

    # Entity metadata for every entity seen in the practice rows
    entity_ids = sorted({r["entity_id"] for r in rows})
    entity_meta: dict[int, Row] = {}
    if entity_ids:
        ph = ",".join("?" * len(entity_ids))
        meta_rows = conn.execute(
            f"SELECT id, name, category, is_intermediary FROM entities WHERE id IN ({ph})",
            entity_ids,
        ).fetchall()
        entity_meta = {r["id"]: r for r in meta_rows}

    # Per-entity, per-direction account counts (transfer accounts excluded)
    direction_counts: dict[int, dict[str, dict[str, int]]] = {}
    entity_names: dict[int, str] = {}
    for r in rows:
        eid = r["entity_id"]
        entity_names[eid] = r["entity_name"]
        acct = r["target_account"]
        if _is_transfer_account(acct):
            continue
        dirs = direction_counts.setdefault(eid, {"outgoing": {}, "incoming": {}})
        if r["outgoing_count"]:
            dirs["outgoing"][acct] = dirs["outgoing"].get(acct, 0) + r["outgoing_count"]
        if r["incoming_count"]:
            dirs["incoming"][acct] = dirs["incoming"].get(acct, 0) + r["incoming_count"]

    def _dominant(counts: dict[str, int]) -> tuple[str, int, float]:
        """Return (account, dominant count, purity). Ties break on account code."""
        total = sum(counts.values())
        acct = max(sorted(counts), key=lambda a: counts[a])
        return acct, counts[acct], counts[acct] / total

    proposals: list[dict] = []

    for eid in sorted(direction_counts, key=lambda e: (entity_names[e], e)):
        if own_entity_id is not None and eid == own_entity_id:
            continue
        meta = entity_meta[eid]
        if meta["is_intermediary"]:
            continue
        category = meta["category"]
        has_rule = eid in ruled_entity_ids or (
            category is not None and category in ruled_categories
        )

        creations: dict[str, str] = {}  # direction -> account_code
        entity_rows: list[dict] = []
        for direction in ("outgoing", "incoming"):
            counts = direction_counts[eid][direction]
            if not counts:
                continue
            acct, dom_count, purity = _dominant(counts)
            if has_rule:
                action = "skip_existing"
            elif dom_count < min_count:
                action = "skip_low_count"
            elif purity < min_purity:
                action = "skip_impure"
            else:
                action = "create"
                creations[direction] = acct
            entity_rows.append(
                {
                    "entity_id": eid,
                    "entity_name": entity_names[eid],
                    "category": None,
                    "direction": direction,
                    "account_code": acct,
                    "tx_count": dom_count,
                    "purity": purity,
                    "action": action,
                }
            )

        if apply and creations:
            description = f"Seeded from {year} booking history"
            if len(creations) == 2 and creations["outgoing"] != creations["incoming"]:
                # Both directions qualify on different accounts: direction-aware
                # rule; default = the busier direction's account (tie → outgoing).
                out_total = sum(direction_counts[eid]["outgoing"].values())
                in_total = sum(direction_counts[eid]["incoming"].values())
                default = creations["incoming"] if in_total > out_total else creations["outgoing"]
                rule = add_rule(
                    conn,
                    entity_id=eid,
                    account_code=default,
                    description=description,
                    account_code_incoming=creations["incoming"],
                    account_code_outgoing=creations["outgoing"],
                )
            else:
                # Single qualifying direction (or both agree): plain default rule.
                # If the entity also has activity in a non-qualifying direction,
                # pin the qualifying direction explicitly so the intent is visible.
                (direction, acct), *_rest = creations.items()
                other = "incoming" if direction == "outgoing" else "outgoing"
                directional: dict[str, str | None] = {"incoming": None, "outgoing": None}
                if len(creations) == 1 and direction_counts[eid][other]:
                    directional[direction] = acct
                rule = add_rule(
                    conn,
                    entity_id=eid,
                    account_code=acct,
                    description=description,
                    account_code_incoming=directional["incoming"],
                    account_code_outgoing=directional["outgoing"],
                )
            for row in entity_rows:
                if row["action"] == "create":
                    row["rule_id"] = rule.id

        proposals.extend(entity_rows)

    if categories:
        # Pool member entities' bookings per category (both directions merged).
        cat_counts: dict[str, dict[str, int]] = {}
        for eid, dirs in direction_counts.items():
            if own_entity_id is not None and eid == own_entity_id:
                continue
            meta = entity_meta[eid]
            if meta["is_intermediary"] or meta["category"] is None:
                continue
            pool = cat_counts.setdefault(meta["category"], {})
            for counts in dirs.values():
                for acct, n in counts.items():
                    pool[acct] = pool.get(acct, 0) + n

        for cat in sorted(cat_counts):
            counts = cat_counts[cat]
            if not counts:
                continue
            acct, dom_count, purity = _dominant(counts)
            if cat in ruled_categories:
                action = "skip_existing"
            elif dom_count < min_count:
                action = "skip_low_count"
            elif purity < min_purity:
                action = "skip_impure"
            else:
                action = "create"
            row = {
                "entity_id": None,
                "entity_name": cat,
                "category": cat,
                "direction": "all",
                "account_code": acct,
                "tx_count": dom_count,
                "purity": purity,
                "action": action,
            }
            if apply and action == "create":
                rule = add_rule(
                    conn,
                    category=cat,
                    account_code=acct,
                    description=f"Seeded from {year} booking history (category)",
                )
                row["rule_id"] = rule.id
            proposals.append(row)

    return proposals


# ── Offsets (bank-to-bank netting) ──────────────────────────────────


def _booked_counterpart_accounts(conn: Connection, tx_id: int) -> set[str]:
    """Non-55 account codes on a bank TX's journal entry (empty if unbooked)."""
    rows = conn.execute(
        "SELECT DISTINCT jel.account_code FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE je.bank_transaction_id = ? AND jel.account_code NOT LIKE '55%'",
        (tx_id,),
    ).fetchall()
    return {r["account_code"] for r in rows}


def _offset_years(conn: Connection, first: str, second: str) -> list[int]:
    """Refuse a pair whose later movement falls in a locked year; name the earlier one's year.

    The pair moves no figure of the accounts (a wash inside one account, no VAT) and no slip
    of the earlier year: the 281.50 of a year reads the refunds of that year. The later
    movement's year is the one it changes, and stays open; the earlier one's may be closed
    (the normal state when the slips are done), and the writer is held against its
    snapshot (:func:`komptine.locked_years.hold`).
    """
    check_year_closed_for_date(conn, max(first, second))
    return [load_closing(conn).year_of(min(first, second))]


def create_offset(
    conn: Connection,
    bank_tx_id: int,
    offset_tx_id: int,
    note: str | None = None,
    *,
    username: str,
) -> dict:
    """Link two bank transactions as an offset pair, auto-computing the amount.

    Both TXs must belong to the same entity and have opposite signs; when both
    are booked, their entries must hit the same non-55 account(s) — an offset
    is a wash whose two gross entries net out inside one account. Diverging
    accounts gross up both lines (and per-account DNA/fiche/BNB figures), or
    worse, break the net result when one side is a balance-sheet account; two
    genuinely different economic events should be documented, not offset.
    The offset amount = min(remaining on each side).
    Audit-logged on both transactions under ``username``.
    """
    if bank_tx_id == offset_tx_id:
        raise ValidationError("Cannot offset a transaction against itself")

    tx1 = conn.execute(
        "SELECT id, amount, entity_id, tx_date FROM bank_transactions WHERE id = ?",
        (bank_tx_id,),
    ).fetchone()
    tx2 = conn.execute(
        "SELECT id, amount, entity_id, tx_date FROM bank_transactions WHERE id = ?",
        (offset_tx_id,),
    ).fetchone()
    if tx1 is None:
        raise ValidationError(f"Bank transaction {bank_tx_id} not found")
    if tx2 is None:
        raise ValidationError(f"Bank transaction {offset_tx_id} not found")

    reached = _offset_years(conn, tx1["tx_date"], tx2["tx_date"])

    if tx1["entity_id"] is None or tx2["entity_id"] is None:
        raise ValidationError("Both transactions must have an entity assigned")
    if tx1["entity_id"] != tx2["entity_id"]:
        raise ValidationError(
            f"Transactions belong to different entities ({tx1['entity_id']} vs {tx2['entity_id']})"
        )

    amt1 = Decimal(tx1["amount"])
    amt2 = Decimal(tx2["amount"])
    if (amt1 > 0) == (amt2 > 0):
        raise ValidationError(
            f"Offset transactions must have opposite signs ({amt1} and {amt2} are same-sign)"
        )

    accounts1 = _booked_counterpart_accounts(conn, bank_tx_id)
    accounts2 = _booked_counterpart_accounts(conn, offset_tx_id)
    if accounts1 and accounts2 and accounts1 != accounts2:
        raise ValidationError(
            f"Offset sides are booked to different accounts: transaction "
            f"{bank_tx_id} → {sorted(accounts1)}, transaction {offset_tx_id} → "
            f"{sorted(accounts2)}. A wash pair must net inside one account — "
            "rebook one side, or document each transaction on its own (they "
            "look like two different economic events, not a wash)."
        )

    implied = conn.execute(
        "SELECT bank_transaction_id FROM bank_transaction_implied_vat "
        "WHERE bank_transaction_id IN (?, ?)",
        (bank_tx_id, offset_tx_id),
    ).fetchone()
    if implied is not None:
        raise ValidationError(
            f"Transaction {implied['bank_transaction_id']} carries an implied-VAT "
            "link; offsetting it would double-count the source document's VAT "
            "(the offset cancels the payment while the implied link still injects "
            "VAT into its period). Clear the implied VAT first if the offset is "
            "the correct explanation."
        )

    rem1 = _remaining_bank_amount(conn, bank_tx_id, abs(amt1))
    rem2 = _remaining_bank_amount(conn, offset_tx_id, abs(amt2))
    amount = min(rem1, rem2)
    if amount <= Decimal("0"):
        raise ValidationError("No remaining capacity on one or both transactions")

    # Normalize order so UNIQUE constraint catches both directions
    lo, hi = sorted([bank_tx_id, offset_tx_id])
    from komptine.audit import log_audit

    with hold(conn, "Pairing these movements", reached) as held:
        try:
            cursor = held.execute(
                "INSERT INTO bank_transaction_offsets "
                "(bank_transaction_id, offset_transaction_id, amount, note) "
                "VALUES (?, ?, ?, ?)",
                (lo, hi, str(amount), note),
            )
        except IntegrityError as e:
            raise ValidationError(
                f"Offset between {bank_tx_id} and {offset_tx_id} already exists"
            ) from e

        snapshot = {
            "offset_id": cursor.lastrowid,
            "bank_transaction_id": lo,
            "offset_transaction_id": hi,
            "amount": str(amount),
            "note": note,
        }
        for tx_id, other_id in ((lo, hi), (hi, lo)):
            log_audit(
                held,
                username,
                "offset_create",
                "bank_transaction",
                tx_id,
                {"offset": {"old": None, "new": {**snapshot, "other_transaction_id": other_id}}},
            )

    return {
        "bank_transaction_id": lo,
        "offset_transaction_id": hi,
        "amount": str(amount),
        "note": note,
    }


def delete_offset(conn: Connection, offset_id: int, *, username: str) -> None:
    """Remove an offset link.

    The deleted row (both TX ids, amount, note, created_at) is snapshotted
    into the audit log on both transactions under ``username``.
    """
    row = conn.execute(
        "SELECT o.id, o.bank_transaction_id, o.offset_transaction_id, "
        "o.amount, o.note, o.created_at, "
        "bt1.tx_date AS tx1_date, bt2.tx_date AS tx2_date "
        "FROM bank_transaction_offsets o "
        "JOIN bank_transactions bt1 ON bt1.id = o.bank_transaction_id "
        "JOIN bank_transactions bt2 ON bt2.id = o.offset_transaction_id "
        "WHERE o.id = ?",
        (offset_id,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"Offset {offset_id} not found")

    reached = _offset_years(conn, row["tx1_date"], row["tx2_date"])
    from komptine.audit import log_audit

    with hold(conn, "Removing this pair of movements", reached) as held:
        held.execute("DELETE FROM bank_transaction_offsets WHERE id = ?", (offset_id,))
        lo, hi = row["bank_transaction_id"], row["offset_transaction_id"]
        snapshot = {
            "offset_id": row["id"],
            "bank_transaction_id": lo,
            "offset_transaction_id": hi,
            "amount": row["amount"],
            "note": row["note"],
            "created_at": row["created_at"],
        }
        for tx_id, other_id in ((lo, hi), (hi, lo)):
            log_audit(
                held,
                username,
                "offset_delete",
                "bank_transaction",
                tx_id,
                {"offset": {"old": {**snapshot, "other_transaction_id": other_id}, "new": None}},
            )


def get_offsets_for_tx(conn: Connection, tx_id: int) -> list[dict]:
    """Return all offsets involving a given bank transaction."""
    rows = conn.execute(
        "SELECT o.id, o.bank_transaction_id, o.offset_transaction_id, "
        "o.amount, o.note, o.created_at, "
        "bt1.tx_date AS tx1_date, bt1.amount AS tx1_amount, "
        "bt1.counterparty_name AS tx1_cpty, "
        "bt2.tx_date AS tx2_date, bt2.amount AS tx2_amount, "
        "bt2.counterparty_name AS tx2_cpty "
        "FROM bank_transaction_offsets o "
        "JOIN bank_transactions bt1 ON bt1.id = o.bank_transaction_id "
        "JOIN bank_transactions bt2 ON bt2.id = o.offset_transaction_id "
        "WHERE o.bank_transaction_id = ? OR o.offset_transaction_id = ?",
        (tx_id, tx_id),
    ).fetchall()
    return [dict(r) for r in rows]


# --- FX-aware match proposals (foreign-currency documents) -----------------

_FX_INCOMING_DOC_TYPES = {"sale_invoice", "credit_note_purchase_reversal"}


@dataclass(frozen=True)
class FxMatchProposal:
    """A PROPOSED foreign-currency doc <-> bank TX pair — never auto-applied.

    ``same_currency`` proposals compare amounts directly (doc and TX share a
    non-EUR currency); cross-currency ones convert the doc amount to EUR at the
    nearest on-or-before ECB rate for the document date. ``deviation_pct`` is
    the relative gap between the expected and the actual bank amount — FX card
    spreads make ~1-2% normal. Application is a human decision: convert the
    document to the bank's EUR truth first, then match;
    a cross-currency allocation of the raw foreign amount would corrupt the
    remaining-amount arithmetic.
    """

    document_id: str
    bank_tx_id: int
    doc_supplier: str | None
    doc_number: str | None
    doc_date: str | None
    doc_amount: Decimal
    doc_currency: str
    tx_date: str
    tx_amount: Decimal
    tx_currency: str
    tx_counterparty: str | None
    expected_eur: Decimal | None
    rate_date: str | None
    rate_age_days: int | None
    deviation_pct: Decimal
    same_currency: bool
    entity_agreement: str  # same | doc_only | tx_only | none
    date_gap_days: int


def _fx_rate_series(conn: Connection, currencies: set[str]) -> dict[str, list[tuple[str, Decimal]]]:
    """(rate_date, rate) series per currency, ascending — X->EUR only."""
    if not currencies:
        return {}
    placeholders = ", ".join("?" for _ in currencies)
    rows = conn.execute(
        "SELECT from_currency, rate_date, rate FROM exchange_rates "  # noqa: S608
        f"WHERE to_currency = 'EUR' AND from_currency IN ({placeholders}) "
        "ORDER BY from_currency, rate_date",
        sorted(currencies),
    ).fetchall()
    series: dict[str, list[tuple[str, Decimal]]] = {}
    for r in rows:
        series.setdefault(r["from_currency"], []).append((r["rate_date"], Decimal(str(r["rate"]))))
    return series


def _fx_nearest_rate(
    series: list[tuple[str, Decimal]], day: str
) -> tuple[str, Decimal] | tuple[None, None]:
    """Nearest on-or-before (rate_date, rate); (None, None) when none exists."""
    import bisect

    dates = [s[0] for s in series]
    i = bisect.bisect_right(dates, day[:10])
    if i == 0:
        return None, None
    return series[i - 1]


def find_fx_match_proposals(
    conn: Connection,
    *,
    tolerance_pct: Decimal = Decimal("2.0"),
    window_days: int = 45,
    currency: str | None = None,
) -> list[FxMatchProposal]:
    """Propose bank TXs for unallocated FOREIGN-CURRENCY documents. Read-only.

    A candidate must: match the document's direction (purchase -> outgoing TX,
    sale/purchase-credit-note -> incoming), fall within ``window_days`` of the
    document date, and land within ``tolerance_pct`` of the expected amount —
    either the same-currency amount (doc and TX share the currency) or the EUR
    conversion at the nearest on-or-before X->EUR rate for the document date.
    Pairs whose two sides carry DIFFERENT known entities are dropped unless one
    is an intermediary (coincidences are common; a number match alone is not a
    link). Results are ranked best-first per doc (deviation, then date gap) and
    capped at three per document.
    """
    docs = conn.execute(
        "SELECT d.id, d.entity_id, d.document_type, d.document_date, d.amount_incl_vat, "
        "d.currency, d.supplier_or_customer, d.document_number, "
        f"COALESCE((SELECT {sql_money_sum('a.allocated_amount')} FROM allocations a "
        "          WHERE a.document_id = d.id), 0) AS allocated "
        "FROM documents d "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.duplicate_of IS NULL AND COALESCE(d.currency, 'EUR') <> 'EUR' "
        "AND d.amount_incl_vat IS NOT NULL AND d.document_date IS NOT NULL"
    ).fetchall()
    # A doc with ANY allocation is excluded outright — historical cross-currency
    # matches (USD face, EUR allocation) leave phantom sub-cent/sub-euro
    # "remainders" that would resurface fully-matched docs as candidates.
    docs = [d for d in docs if float(d["allocated"]) == 0]
    if currency:
        docs = [d for d in docs if d["currency"] == currency]
    if not docs:
        return []

    txs = conn.execute(
        "SELECT bt.id, bt.entity_id, bt.booking_date, bt.amount, bt.currency, "
        "bt.counterparty_name, "
        f"COALESCE((SELECT {sql_money_sum('a.allocated_amount')} FROM allocations a "
        "          WHERE a.bank_transaction_id = bt.id), 0) "
        f"+ COALESCE((SELECT {sql_money_sum('o.amount')} FROM bank_transaction_offsets o "
        "            WHERE o.bank_transaction_id = bt.id OR o.offset_transaction_id = bt.id), 0) "
        "AS covered "
        "FROM bank_transactions bt"
    ).fetchall()
    open_txs = [t for t in txs if abs(float(t["amount"])) - float(t["covered"]) > 0.005]

    inter_rows = conn.execute("SELECT id FROM entities WHERE is_intermediary = 1").fetchall()
    intermediaries = {r["id"] for r in inter_rows}
    series = _fx_rate_series(conn, {d["currency"] for d in docs})

    def _day(value: str | None) -> date | None:
        try:
            return date.fromisoformat(str(value)[:10])
        except (ValueError, TypeError):
            return None

    proposals: list[FxMatchProposal] = []
    for d in docs:
        doc_amount = Decimal(str(d["amount_incl_vat"]))
        doc_day = _day(d["document_date"])
        if doc_day is None or doc_amount <= 0:
            continue
        incoming = d["document_type"] in _FX_INCOMING_DOC_TYPES
        rate_date, rate = _fx_nearest_rate(series.get(d["currency"], []), d["document_date"])
        expected_eur = (doc_amount * rate).quantize(Decimal("0.01")) if rate else None

        mine: list[FxMatchProposal] = []
        for t in open_txs:
            tx_amount = Decimal(str(t["amount"]))
            if (tx_amount > 0) != incoming:
                continue
            tx_day = _day(t["booking_date"])
            if tx_day is None:
                continue
            gap = abs((tx_day - doc_day).days)
            if gap > window_days:
                continue
            if (
                d["entity_id"]
                and t["entity_id"]
                and d["entity_id"] != t["entity_id"]
                and d["entity_id"] not in intermediaries
                and t["entity_id"] not in intermediaries
            ):
                continue

            tx_ccy = t["currency"] or "EUR"
            same_ccy = tx_ccy == d["currency"]
            if same_ccy:
                target = doc_amount
            elif tx_ccy == "EUR" and expected_eur is not None:
                target = expected_eur
            else:
                continue
            deviation = abs(abs(tx_amount) - target) / target * Decimal("100")
            if deviation > tolerance_pct * (Decimal("0.25") if same_ccy else Decimal("1")):
                continue

            if d["entity_id"] and d["entity_id"] == t["entity_id"]:
                agreement = "same"
            elif d["entity_id"]:
                agreement = "doc_only"
            elif t["entity_id"]:
                agreement = "tx_only"
            else:
                agreement = "none"
            mine.append(
                FxMatchProposal(
                    document_id=d["id"],
                    bank_tx_id=t["id"],
                    doc_supplier=d["supplier_or_customer"],
                    doc_number=d["document_number"],
                    doc_date=d["document_date"],
                    doc_amount=doc_amount,
                    doc_currency=d["currency"],
                    tx_date=t["booking_date"],
                    tx_amount=tx_amount,
                    tx_currency=tx_ccy,
                    tx_counterparty=t["counterparty_name"],
                    expected_eur=None if same_ccy else expected_eur,
                    rate_date=None if same_ccy else rate_date,
                    rate_age_days=None
                    if same_ccy or rate_date is None
                    else abs((doc_day - _day(rate_date)).days),
                    deviation_pct=deviation.quantize(Decimal("0.001")),
                    same_currency=same_ccy,
                    entity_agreement=agreement,
                    date_gap_days=gap,
                )
            )
        mine.sort(key=lambda p: (p.deviation_pct, p.date_gap_days))
        proposals.extend(mine[:3])

    proposals.sort(key=lambda p: (p.deviation_pct, p.date_gap_days, p.document_id))
    return proposals
