"""Journal entry creation, validation, deletion, and VAT expansion.

Entries are hard-deleted when voided.  A snapshot of the original entry and
its lines is kept in ``entry_deletions`` for audit purposes (no void/reversal
pairs appear in reports).

VAT expansion: stored entries are 2-line gross (bank ↔ expense/income).
``expand_entry_vat`` derives 3+ line entries at read time by splitting
the target line into base amount + 411/451 VAT lines using the linked
document's ``document_vat_lines``.
"""

from __future__ import annotations

import itertools
import json
import logging
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal

from komptine.accounts import SOLE_PROPRIETOR_ACCOUNT, depreciable_asset_sql
from komptine.company import is_sole_proprietor
from komptine.db import Connection, OperationalError, Row
from komptine.exceptions import (
    AccountInactiveError,
    AccountNotFoundError,
    EntryNotFoundError,
    UnbalancedEntryError,
    ValidationError,
)
from komptine.exercise import Closing, exercise_of, load_closing
from komptine.locked_years import hold, holds, years_read_through
from komptine.vat import (
    AUTOLIQUIDATION_GRIDS,
    document_is_vat_neutral,
    has_dated_vat_decision,
    load_company_vat_policy,
    load_vat_deductibility_overrides,
    resolve_vat_deductibility,
)

logger = logging.getLogger("komptine.journal")

VALID_JOURNAL_CODES = ("ACH", "VEN", "FIN", "OD", "OUV")


def detect_journal_code(lines: list[JournalEntryLine]) -> str:
    """Determine journal code from account codes in the entry lines.

    Rules (first match wins, ignoring 55x/57x bank accounts):
      - 65x / 75x (financial charges/income) → FIN
      - 63x (depreciation/provisions) → OD
      - 5xx non-bank (e.g. 510 securities) → FIN
      - 6xx (other expenses) or 2xx (capital assets) → ACH
      - 7xx (other revenue) → VEN
      - anything else → OD
    """
    for line in lines:
        prefix2 = line.account_code[:2]
        if prefix2 in ("65", "75"):
            return "FIN"
        if prefix2 == "63":
            return "OD"
    for line in lines:
        prefix = line.account_code[:1]
        prefix2 = line.account_code[:2]
        if prefix2 in ("55", "57"):
            continue
        if prefix == "5":
            return "FIN"
        if prefix == "6" or prefix == "2":
            return "ACH"
        if prefix == "7":
            return "VEN"
    return "OD"


class _Keep:
    """Sentinel: leave a column untouched on update (distinct from ``None``)."""


_KEEP = _Keep()


@dataclass(frozen=True)
class JournalEntryLine:
    """A single line in a journal entry."""

    account_code: str
    debit: Decimal
    credit: Decimal
    description: str | None = None
    original_currency: str | None = None
    original_amount: Decimal | None = None


@dataclass(frozen=True)
class JournalEntry:
    """A complete journal entry with its lines."""

    id: int
    entry_date: str
    journal_code: str
    description: str
    bank_transaction_id: int | None
    lines: list[JournalEntryLine]


def _check_year_closed(conn: Connection, date: str) -> None:
    """Raise YearClosedError if the year of the given date has a snapshot."""
    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, date)


@dataclass(frozen=True)
class DocumentHold:
    """A document of a closed or BNB-filed year, matched to a payment of another year."""

    bank_tx_id: int
    document_id: str
    day: str
    year: int
    lock: str

    @property
    def read_by(self) -> str:
        """What the payment's entry is to the locked year, to end « its entry is … »."""
        return (
            f"read by {self.lock} year {self.year} for the VAT of document"
            f" {self.document_id} ({self.day})"
        )

    def refusal(self, action: str) -> str:
        """The sentence a writer refuses with; ``action`` is what it was about to do."""
        from komptine.year_close import lock_way_out

        return (
            f"Bank transaction {self.bank_tx_id} pays document {self.document_id}, dated"
            f" {self.day}: {self.lock} year {self.year} reads that document's VAT from the"
            f" entry of this payment, and {action} would change it."
            f" {lock_way_out(self.lock, self.year)}"
        )


def filed_year_stamp(conn: Connection, year: int) -> str | None:
    """When the BNB filing that locks exercise ``year`` was recorded, or None if none does.

    A member year of a long first exercise is filed with its end year.
    """
    from komptine.biztax import _pnl_year_group_map

    years = sorted({year, max(_pnl_year_group_map(conn).get(year, (year,)))})
    marks = ",".join("?" * len(years))
    row = conn.execute(
        f"SELECT bnb_filed_at FROM annual_filings WHERE bnb_filed_at IS NOT NULL "
        f"AND year IN ({marks}) ORDER BY year DESC LIMIT 1",
        years,
    ).fetchone()
    return None if row is None else str(row["bnb_filed_at"])


def _second(stamp: str) -> str:
    """A UTC timestamp to the second, in one spelling (``YYYY-MM-DD HH:MM:SS``)."""
    return str(stamp)[:19].replace("T", " ")


def override_matched_documents(conn: Connection, bank_tx_id: int) -> frozenset[str]:
    """The documents the ``allow_filed_year`` override matched to ``bank_tx_id``, still in force.

    That match is a superuser's audited decision (action ``filed_year_override`` on the
    bank transaction, ``matching._match_manually``): booking its payment completes the
    correction of the filed year it stands for. It stands for one filing: the override
    records the exercise of the document and when that exercise's filing was recorded,
    and answers only while the document is still dated in that exercise and that filing
    still stands. A withdrawn and recorded again filing, or a document dated since into
    another exercise, needs a new decision. An override recorded before it kept those
    two answers only for a filing recorded in an earlier second than itself (its time is
    to the second: within the same one, which came first is unknown). A document matched
    while its year was open carries no decision at all.
    """
    rows = conn.execute(
        "SELECT a.created_at, a.changes, d.document_date FROM audit_log a "
        "JOIN documents d ON d.id = json_extract(a.changes, '$.document_id.new') "
        "WHERE a.entity_type = 'bank_transaction' AND a.entity_id = ? "
        "AND a.action = 'filed_year_override'",
        (str(bank_tx_id),),
    ).fetchall()
    if not rows:
        return frozenset()
    closing = load_closing(conn)
    documents = set()
    for row in rows:
        changes = json.loads(row["changes"] or "{}")
        document_id = (changes.get("document_id") or {}).get("new")
        day = row["document_date"] or ""
        if not document_id or not day[:4].isdigit():
            continue
        year = closing.year_of(day)
        stamp = filed_year_stamp(conn, year)
        if stamp is None:
            continue  # not filed now: nothing to answer for
        if "filing" in changes:
            decided = (changes.get("filed_year") or {}).get("new") == year and (
                changes["filing"] or {}
            ).get("new") == stamp
        else:
            # To the second only: the same second cannot tell which came first, and only a
            # decision surely given after the filing answers for it.
            decided = _second(row["created_at"]) > _second(stamp)
        if decided:
            documents.add(str(document_id))
    return frozenset(documents)


def payment_document_hold(
    conn: Connection, bank_tx_id: int, entry_date: str, *, filed: bool = True
) -> DocumentHold | None:
    """The document that holds the entry of ``bank_tx_id``, dated ``entry_date``.

    A matched document's VAT is recognised at the document's date, with the entry of
    its payment for a source: no entry, nothing in the return; the account of each
    line says how much is deductible and which account the VAT is taken off
    (:func:`vat_expansion_atoms`). A document dated in another year than the entry
    therefore puts that entry in its own year's figures, and once that year is closed
    or BNB-filed the entry is not written, rewritten or deleted.

    A VAT-neutral document (``vat.document_is_vat_neutral``) expands to nothing and
    holds nothing; a document of the entry's own year is left to the entry's year.
    ``filed=False`` leaves out, for the first booking of a payment, a BNB-filed year's
    document that the ``allow_filed_year`` override matched to it
    (:func:`override_matched_documents`): a filed year cannot be reopened, and booking
    that payment completes the correction the override stands for. A document matched
    before its year was filed holds the entry like any other.
    """
    from komptine.year_close import year_lock

    closing = load_closing(conn)
    rows = conn.execute(
        "SELECT d.id, d.document_date FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        f"WHERE a.bank_transaction_id = ? AND {closing.sql_year('d.document_date')} != ? "
        "ORDER BY d.document_date, d.id",
        (bank_tx_id, closing.year_of(entry_date)),
    ).fetchall()
    locks: dict[int, str | None] = {}
    overridden: frozenset[str] | None = None
    for row in rows:
        day = row["document_date"]
        if not day[:4].isdigit():
            continue
        year = closing.year_of(day)
        if year not in locks:
            locks[year] = year_lock(conn, year)
        if not locks[year]:
            continue
        if locks[year] == "BNB-filed" and not filed:
            if overridden is None:
                overridden = override_matched_documents(conn, bank_tx_id)
            if row["id"] in overridden:
                continue
        if not document_is_vat_neutral(conn, row["id"]):
            return DocumentHold(bank_tx_id, row["id"], day, year, locks[year])
    return None


def _check_payment_documents_free(
    conn: Connection, bank_tx_id: int | None, entry_date: str, action: str, *, filed: bool = True
) -> None:
    """Refuse to write the entry of a payment that a locked year's document rests on."""
    if bank_tx_id is None:
        return
    hold = payment_document_hold(conn, bank_tx_id, entry_date, filed=filed)
    if hold:
        raise ValidationError(hold.refusal(action))


_BS_CLASSES = frozenset("12345")


def _validate_bs_currency(conn: Connection, lines: list[JournalEntryLine]) -> None:
    """Enforce single-currency constraint on balance sheet accounts.

    Each B/S account (class 1-5) is locked to the currency of its first
    entry.  NULL original_currency means EUR.
    """
    bs_lines = [ln for ln in lines if ln.account_code[:1] in _BS_CLASSES]
    if not bs_lines:
        return

    codes = list({ln.account_code for ln in bs_lines})
    placeholders = ",".join("?" * len(codes))
    rows = conn.execute(
        f"SELECT account_code, original_currency "
        f"FROM journal_entry_lines "
        f"WHERE account_code IN ({placeholders}) "
        f"GROUP BY account_code, original_currency",
        codes,
    ).fetchall()

    existing: dict[str, str | None] = {}
    for r in rows:
        existing[r["account_code"]] = r["original_currency"]

    for line in bs_lines:
        if line.account_code not in existing:
            continue
        expected = existing[line.account_code]
        actual = line.original_currency
        if actual != expected:
            exp_label = expected or "EUR"
            act_label = actual or "EUR"
            msg = (
                f"Account {line.account_code} is locked to currency "
                f"{exp_label}; cannot post in {act_label}"
            )
            raise ValidationError(msg)


def _validate_lines(conn: Connection, lines: list[JournalEntryLine]) -> None:
    """Validate journal entry lines before insertion."""
    if not lines:
        msg = "Journal entry must have at least one line"
        raise ValidationError(msg)

    total_debit = Decimal("0")
    total_credit = Decimal("0")
    currencies: set[str | None] = set()

    for line in lines:
        if line.debit != Decimal("0") and line.credit != Decimal("0"):
            msg = (
                f"Account {line.account_code}: debit and credit are mutually exclusive "
                f"(debit={line.debit}, credit={line.credit})"
            )
            raise ValidationError(msg)

        if line.debit < Decimal("0") or line.credit < Decimal("0"):
            msg = f"Account {line.account_code}: debit and credit must be non-negative"
            raise ValidationError(msg)

        # A euro amount must be a whole number of cents.  The balance sheet
        # quantizes every account balance to the cent while the P&L carries full
        # precision into the result, so a fractional-cent line lands on one side
        # only and the sheet silently stops balancing — e.g. a conversion line
        # written with crypto precision (three or six decimals) leaves a
        # standing -0.01.  Rejected rather than rounded: money is
        # never silently altered, and two legs rounding in opposite directions
        # would unbalance the entry.  Non-EUR lines are exempt — those columns
        # hold original-currency quantities (BTC to 8 decimals) and their EUR
        # value comes from the position register.
        if line.original_currency in (None, "EUR"):
            for side, value in (("debit", line.debit), ("credit", line.credit)):
                scaled = value * 100
                if scaled != scaled.to_integral_value():
                    msg = (
                        f"Account {line.account_code}: {side}={value} is not a whole "
                        f"number of cents. EUR amounts must be exact to the cent "
                        f"(round to 2 decimals before posting); only non-EUR lines "
                        f"may carry finer precision."
                    )
                    raise ValidationError(msg)

        row = conn.execute(
            "SELECT code, is_active FROM accounts WHERE code = ?",
            (line.account_code,),
        ).fetchone()
        if row is None:
            raise AccountNotFoundError(line.account_code)
        if not row["is_active"]:
            raise AccountInactiveError(line.account_code)

        total_debit += line.debit
        total_credit += line.credit
        # A line tagged EUR is a euro line like an untagged one.
        currencies.add(None if line.original_currency in (None, "EUR") else line.original_currency)

    _validate_bs_currency(conn, lines)

    # Skip the balance check only for an entry that mixes currencies — each line
    # carries its own currency's amount and the exchange result is derived at year
    # end. An entry in ONE currency balances in it, euro or not: debit 100 USD /
    # credit 50 USD is as wrong as the same in euros. Euro lines, tagged EUR or
    # untagged, are one currency.
    is_multi_currency = len(currencies) > 1
    if not is_multi_currency and total_debit != total_credit:
        raise UnbalancedEntryError(str(total_debit), str(total_credit))


def create_journal_entry(
    conn: Connection,
    date: str,
    journal_code: str,
    description: str,
    lines: list[JournalEntryLine],
    bank_transaction_id: int | None = None,
    allow_closed: bool = False,
) -> int:
    """Create a journal entry with validation.  Returns the entry ID.

    ``allow_closed`` skips the application-level closed-year guard. It exists
    solely for :func:`komptine.year_close.post_closed_year_correction`, which posts
    sanctioned correction entries into a published year while holding the
    matching DB-trigger override. Do not set it from ordinary code paths.

    The entry of a payment matched to a document of a closed year is refused:
    booking it puts that document's VAT in that year
    (:func:`payment_document_hold`, which says why a BNB-filed year lets it through).
    """
    logger.debug(
        "create_journal_entry: date=%s code=%s bank_tx=%s lines=%d desc=%.60s",
        date,
        journal_code,
        bank_transaction_id,
        len(lines),
        description,
    )
    if journal_code not in VALID_JOURNAL_CODES:
        msg = f"Invalid journal_code: {journal_code!r}. Must be one of {VALID_JOURNAL_CODES}"
        raise ValidationError(msg)

    _validate_lines(conn, lines)
    if allow_closed:
        return _insert_entry(conn, date, journal_code, description, lines, bank_transaction_id)
    _check_year_closed(conn, date)
    _check_payment_documents_free(conn, bank_transaction_id, date, "booking it", filed=False)
    with hold(
        conn,
        "Posting this entry",
        lambda: _years_a_new_entry_reaches(conn, date, bank_transaction_id),
        exempt=lambda: _filed_years_its_documents_answer_for(conn, date, bank_transaction_id),
    ) as held:
        return _insert_entry(held, date, journal_code, description, lines, bank_transaction_id)


def _years_a_new_entry_reaches(
    conn: Connection, date: str, bank_transaction_id: int | None
) -> frozenset[int]:
    """The years that will read an entry: its own, and those of its payment's documents."""
    years = frozenset({exercise_of(conn, date)})
    if bank_transaction_id is None:
        return years
    return years | years_read_through(conn, bank_tx_ids=[bank_transaction_id])


def _filed_years_its_documents_answer_for(
    conn: Connection, date: str, bank_transaction_id: int | None
) -> frozenset[int]:
    """The BNB-filed years the override matched a payment's documents into, before its own.

    A document of a filed year reaches a later payment by the ``allow_filed_year``
    override, and booking that payment completes the correction
    (:func:`payment_document_hold`): that year is the superuser's, and is not
    watched. The years after it are, and so is a filed year whose document was
    matched before the filing (:func:`override_matched_documents`).
    """
    if bank_transaction_id is None:
        return frozenset()
    overridden = override_matched_documents(conn, bank_transaction_id)
    if not overridden:
        return frozenset()
    from komptine.year_close import bnb_filed_calendar_years

    closing = load_closing(conn)
    marks = ",".join("?" * len(overridden))
    rows = conn.execute(
        "SELECT DISTINCT d.document_date FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        f"WHERE a.bank_transaction_id = ? AND a.document_id IN ({marks})",
        (bank_transaction_id, *sorted(overridden)),
    ).fetchall()
    filed = bnb_filed_calendar_years(conn)
    entry_year = closing.year_of(date)
    years = {
        closing.year_of(r["document_date"])
        for r in rows
        if r["document_date"] and r["document_date"][:4].isdigit()
    }
    return frozenset(year for year in years if year < entry_year and year in filed)


def _insert_entry(
    conn: Connection,
    date: str,
    journal_code: str,
    description: str,
    lines: list[JournalEntryLine],
    bank_transaction_id: int | None,
) -> int:
    """Write a checked entry and its lines; returns the entry ID."""
    cursor = conn.execute(
        "INSERT INTO journal_entries "
        "(entry_date, journal_code, description, bank_transaction_id) VALUES (?, ?, ?, ?)",
        (date, journal_code, description, bank_transaction_id),
    )
    entry_id = cursor.lastrowid

    for line in lines:
        conn.execute(
            "INSERT INTO journal_entry_lines "
            "(entry_id, account_code, debit, credit, description, "
            "original_currency, original_amount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                entry_id,
                line.account_code,
                str(line.debit),
                str(line.credit),
                line.description,
                line.original_currency,
                str(line.original_amount) if line.original_amount is not None else None,
            ),
        )

    logger.debug("create_journal_entry: created entry_id=%d", entry_id)
    return entry_id


def lines_snapshot(lines: list[JournalEntryLine]) -> list[dict]:
    """Every field a line stores, as ``entry_deletions`` and the audit rows keep it."""
    return [
        {
            "account_code": ln.account_code,
            "debit": str(ln.debit),
            "credit": str(ln.credit),
            "description": ln.description,
            "original_currency": ln.original_currency,
            "original_amount": (
                str(ln.original_amount) if ln.original_amount is not None else None
            ),
        }
        for ln in lines
    ]


def _years_reading_entry(conn: Connection, entry_id: int, *args, **kwargs) -> frozenset[int]:
    """The years an entry's figures are read by: its own, and its documents' (``locked_years``)."""
    return years_read_through(conn, entry_ids=[entry_id])


@holds("Deleting this journal entry", years=_years_reading_entry)
def delete_journal_entry(
    conn: Connection,
    entry_id: int,
    reason: str,
    deleted_by: str | None = None,
) -> None:
    """Hard-delete an entry.

    Snapshots the original entry + its lines into ``entry_deletions`` for
    audit purposes, then removes the entry and its lines.  Any allocation
    referencing this entry has ``journal_entry_id`` cleared (the allocation
    itself is preserved — it still links the bank tx to the document).
    A blank ``reason`` is refused: the snapshot is only worth its why. So is the
    entry of a payment matched to a document of a closed or BNB-filed year
    (:func:`payment_document_hold`), which every rebooking meets here first.
    """
    logger.info("delete_journal_entry: entry_id=%d reason=%s", entry_id, reason)
    if not (reason or "").strip():
        raise ValidationError(f"Deleting entry {entry_id} requires a reason")
    entry = get_journal_entry(conn, entry_id)
    if entry is None:
        raise EntryNotFoundError(entry_id)

    _check_year_closed(conn, entry.entry_date)
    _check_payment_documents_free(
        conn, entry.bank_transaction_id, entry.entry_date, f"deleting entry {entry_id}"
    )

    snapshot = lines_snapshot(entry.lines)

    conn.execute(
        "INSERT INTO entry_deletions "
        "(original_entry_id, entry_date, journal_code, description, "
        "bank_transaction_id, lines_json, reason, deleted_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            entry.id,
            entry.entry_date,
            entry.journal_code,
            entry.description,
            entry.bank_transaction_id,
            json.dumps(snapshot, ensure_ascii=False),
            reason,
            deleted_by,
        ),
    )

    conn.execute(
        "UPDATE allocations SET journal_entry_id = NULL WHERE journal_entry_id = ?",
        (entry_id,),
    )
    conn.execute("DELETE FROM entry_document_links WHERE entry_id = ?", (entry_id,))
    conn.execute("DELETE FROM journal_entry_lines WHERE entry_id = ?", (entry_id,))
    conn.execute("DELETE FROM journal_entries WHERE id = ?", (entry_id,))


def delete_entry_by_hand(conn: Connection, entry_id: int, *, username: str, reason: str) -> None:
    """A person deleting an entry: who and why go to ``entry_deletions`` and an audit row.

    The API's ``DELETE /journal/entries/{id}`` and ``komptine journal delete``
    share it, so neither can drop the author, the reason or the audit row. Does not commit.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity(
        "delete_journal_entry", username=username, reason=reason
    )
    entry = get_journal_entry(conn, entry_id)
    if entry is None:
        raise EntryNotFoundError(entry_id)
    _check_not_held(conn, entry_id)
    delete_journal_entry(conn, entry_id, reason, deleted_by=username)
    log_audit(
        conn,
        username,
        "delete",
        "journal_entry",
        entry_id,
        {
            "reason": {"old": None, "new": reason},
            "journal_code": {"old": entry.journal_code, "new": None},
            "entry_date": {"old": entry.entry_date, "new": None},
            "description": {"old": entry.description, "new": None},
            "lines": {"old": lines_snapshot(entry.lines), "new": None},
        },
    )


def _check_not_held(conn: Connection, entry_id: int) -> None:
    """Refuse to delete or rewrite by hand an entry a year-end record rests on.

    An entry booked from a recorded answer (stock, provisions, a write-down) is
    replaced or removed with that answer: deleted alone, the answer would stand in
    the return with nothing in the books. A closing entry that booked an invoice
    unpaid stays while a settlement or a write-down rests on it.
    """
    from komptine import open_items, year_end

    hold = year_end.recorded_entry_hold(conn, entry_id) or open_items.closing_entry_hold(
        conn, entry_id
    )
    if hold:
        raise ValidationError(hold)


def _years_an_update_reaches(
    conn: Connection, entry_id: int, date: str, *args, **kwargs
) -> frozenset[int]:
    """The years reading the entry now, and the exercise of the date it moves to.

    An entry moved to another date is read by that date's exercise from then on, and
    by every year after it: moved from 2026 into an open 2024, it reaches a closed 2025
    through the balances 2024 carries into it.
    """
    return _years_reading_entry(conn, entry_id) | {exercise_of(conn, date)}


@holds("Changing this journal entry", years=_years_an_update_reaches)
def update_journal_entry(
    conn: Connection,
    entry_id: int,
    date: str,
    journal_code: str,
    description: str,
    lines: list[JournalEntryLine],
) -> None:
    """Update an existing journal entry's metadata and lines.

    Replaces all lines and updates header fields.  The entry ID, bank
    transaction link, and allocation references are preserved. An entry a year-end
    record rests on is refused (:func:`_check_not_held`), and so is a change to the
    accounts or amounts of a payment matched to a document of a closed or BNB-filed
    year (:func:`payment_document_hold`); its date and description stay free.
    """
    logger.info(
        "update_journal_entry: entry_id=%d date=%s code=%s lines=%d",
        entry_id,
        date,
        journal_code,
        len(lines),
    )
    entry = get_journal_entry(conn, entry_id)
    if entry is None:
        raise EntryNotFoundError(entry_id)

    _check_year_closed(conn, entry.entry_date)
    _check_not_held(conn, entry_id)

    if journal_code not in VALID_JOURNAL_CODES:
        msg = f"Invalid journal_code: {journal_code!r}. Must be one of {VALID_JOURNAL_CODES}"
        raise ValidationError(msg)

    _validate_lines(conn, lines)
    _check_year_closed(conn, date)
    if _postings(lines) != _postings(entry.lines):
        _check_payment_documents_free(
            conn,
            entry.bank_transaction_id,
            entry.entry_date,
            f"changing the lines of entry {entry_id}",
        )

    conn.execute(
        "UPDATE journal_entries SET entry_date = ?, journal_code = ?, description = ? WHERE id = ?",
        (date, journal_code, description, entry_id),
    )

    conn.execute("DELETE FROM journal_entry_lines WHERE entry_id = ?", (entry_id,))
    for line in lines:
        conn.execute(
            "INSERT INTO journal_entry_lines "
            "(entry_id, account_code, debit, credit, description, "
            "original_currency, original_amount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                entry_id,
                line.account_code,
                str(line.debit),
                str(line.credit),
                line.description,
                line.original_currency,
                str(line.original_amount) if line.original_amount is not None else None,
            ),
        )

    _resync_accrual_pnl_account(conn, entry_id, lines)


def _postings(lines: list[JournalEntryLine]) -> list[tuple[str, Decimal, Decimal]]:
    """What the lines post, whatever their order and their descriptions."""
    return sorted((ln.account_code, ln.debit, ln.credit) for ln in lines)


def _resync_accrual_pnl_account(
    conn: Connection, entry_id: int, lines: list[JournalEntryLine]
) -> None:
    """Keep ``accruals.pnl_account`` in step with a re-accounted entry.

    ``accruals`` stores the P&L account the deferral relates to, and
    ``accrual_drift_audit`` resolves the current net base *through* it
    (``_net_pnl_base_for_tx(bank_transaction_id, pnl_account)``). Re-accounting
    an accrual's bank entry — or either of its two OD legs — would otherwise
    leave that column pointing at the old account, which surfaces later as
    phantom drift rather than at the moment of the edit.

    Syncs only when the new P&L account is unambiguous (exactly one line that is
    neither the accrual 49x account nor a 55x bank account). An ambiguous
    multi-line edit is left alone and logged: guessing here would be worse than
    the audit catching it. Tolerates the table being absent (hand-built test
    schemas), mirroring ``vat.load_vat_deductibility_overrides``.
    """
    try:
        rows = conn.execute(
            "SELECT id, accrual_account, pnl_account FROM accruals "
            "WHERE entry_id_source = ? OR entry_id_target = ? "
            "OR bank_transaction_id = ("
            "  SELECT bank_transaction_id FROM journal_entries"
            "  WHERE id = ? AND bank_transaction_id IS NOT NULL)",
            (entry_id, entry_id, entry_id),
        ).fetchall()
    except OperationalError:
        return

    for row in rows:
        candidates = [
            ln.account_code
            for ln in lines
            if ln.account_code != row["accrual_account"] and not ln.account_code.startswith("55")
        ]
        if len(set(candidates)) != 1:
            logger.warning(
                "accrual %d: entry %d has %d candidate P&L lines (%s) — "
                "pnl_account %s left unchanged; accrual_drift_audit will flag it",
                row["id"],
                entry_id,
                len(set(candidates)),
                sorted(set(candidates)),
                row["pnl_account"],
            )
            continue
        new_account = candidates[0]
        if new_account == row["pnl_account"]:
            continue
        logger.info(
            "accrual %d: pnl_account %s -> %s (entry %d re-accounted)",
            row["id"],
            row["pnl_account"],
            new_account,
            entry_id,
        )
        conn.execute("UPDATE accruals SET pnl_account = ? WHERE id = ?", (new_account, row["id"]))


def get_journal_entry(conn: Connection, entry_id: int) -> JournalEntry | None:
    """Get a journal entry with all its lines."""
    entries = _read_journal_entries(conn, [entry_id])
    return entries[0] if entries else None


def _read_journal_entries(conn: Connection, entry_ids: list[int]) -> list[JournalEntry]:
    marks = ",".join("?" * len(entry_ids))
    rows = conn.execute(
        "SELECT je.id, je.entry_date, je.journal_code, je.description, "
        "je.bank_transaction_id, "
        "jel.id AS line_id, jel.account_code, jel.debit, jel.credit, "
        "jel.description AS line_description, jel.original_currency, jel.original_amount "
        "FROM journal_entries je LEFT JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        f"WHERE je.id IN ({marks}) ORDER BY je.entry_date, je.id, jel.id",
        entry_ids,
    ).fetchall()
    entries = []
    for row in rows:
        if not entries or entries[-1].id != row["id"]:
            entries.append(
                JournalEntry(
                    id=row["id"],
                    entry_date=row["entry_date"],
                    journal_code=row["journal_code"],
                    description=row["description"],
                    bank_transaction_id=row["bank_transaction_id"],
                    lines=[],
                )
            )
        if row["line_id"] is not None:
            entries[-1].lines.append(
                JournalEntryLine(
                    account_code=row["account_code"],
                    debit=Decimal(row["debit"]),
                    credit=Decimal(row["credit"]),
                    description=row["line_description"],
                    original_currency=row["original_currency"],
                    original_amount=Decimal(row["original_amount"])
                    if row["original_amount"]
                    else None,
                )
            )
    return entries


def list_journal_entries(
    conn: Connection,
    journal_code: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    bank_tx_id: int | None = None,
) -> list[JournalEntry]:
    """List journal entries with optional filters."""
    query = "SELECT id FROM journal_entries WHERE 1=1"
    params: list = []

    if journal_code:
        query += " AND journal_code = ?"
        params.append(journal_code)
    if from_date:
        query += " AND entry_date >= ?"
        params.append(from_date)
    if to_date:
        query += " AND entry_date <= ?"
        params.append(to_date)
    if bank_tx_id is not None:
        query += " AND bank_transaction_id = ?"
        params.append(bank_tx_id)

    rows = conn.execute(query + " ORDER BY entry_date, id", params).fetchall()
    entries = []
    for batch in _batched([row["id"] for row in rows]):
        entries.extend(_read_journal_entries(conn, batch))
    return entries


# ---------------------------------------------------------------------------
# VAT expansion at read time
# ---------------------------------------------------------------------------

VAT_INPUT_ACCOUNT = "411"  # TVA à récupérer
VAT_OUTPUT_ACCOUNT = "451"  # TVA due

_PURCHASE_TYPES = ("purchase_invoice", "credit_note_purchase_reversal", "tax_govt")
_SALE_TYPES = ("sale_invoice", "credit_note_sale_reversal")

_ZERO = Decimal("0")
_ONE = Decimal("1")


def apportion_document_weights(
    lines: list[tuple[object, Decimal]],
    docs: list[tuple[str, Decimal]],
) -> dict[tuple[object, str], Decimal]:
    """Split each document's base/VAT over the lines VAT expansion may rewrite.

    *lines* is ``(line key, absolute line amount)`` for the entry's expandable
    lines (everything but the bank leg, or the class 6-7 lines of an OD entry);
    *docs* is ``(document id, absolute allocated amount)``.  The result gives
    the fraction of each document that each line carries.

    A bank entry normally books its counterpart to a *single* account, and that
    line carries the whole document set.  This returns an empty map for that
    case and callers fall back to a weight of 1, so the ordinary entry — every
    entry in a normal ledger — expands exactly as it did before apportionment
    existed.

    When the payment is split over several accounts (partial capitalisation,
    interest carved out of an invoice) there is no stored document↔line
    association to read, so the split is inferred:

    1. a document whose allocated amount equals the sum of an unambiguous set of
       lines is bound to those lines — komptine's own splitting workflow (book the
       invoice, then carve the extras out) is what makes that equality
       meaningful.  The search runs smallest set first, so a document equal to
       one line binds to that line rather than to some larger combination;
    2. whatever is left over is spread across the still-unbound lines pro rata
       by their share of the unbound total.

    Both steps distribute every document exactly once and in full, which is what
    keeps the expanded entry netting to the cash leg.  Binding is skipped as soon
    as a set size yields more than one candidate, so a coincidence never decides
    the split — pro rata does.
    """
    if len(lines) <= 1:
        return {}

    bound: dict[str, dict[object, Decimal]] = {}
    taken: set[object] = set()
    # Largest document first, so the binding pass does not depend on the order
    # rows happened to come back in.
    for doc_id, doc_amount in sorted(docs, key=lambda d: (-d[1], d[0])):
        free_lines = [(key, amount) for key, amount in lines if key not in taken]
        subset = _exact_amount_subset(free_lines, doc_amount)
        if subset is None:
            continue
        subset_total = sum((amount for _key, amount in subset), _ZERO)
        bound[doc_id] = {
            key: (amount / subset_total if subset_total > _ZERO else _ONE / Decimal(len(subset)))
            for key, amount in subset
        }
        taken.update(key for key, _amount in subset)

    free = [(key, amount) for key, amount in lines if key not in taken] or list(lines)
    free_keys = {key for key, _ in free}
    free_total = sum((amount for _key, amount in free), _ZERO)

    weights: dict[tuple[object, str], Decimal] = {}
    for doc_id, _doc_amount in docs:
        target = bound.get(doc_id)
        for key, amount in lines:
            if target is not None:
                weight = target.get(key, _ZERO)
            elif key not in free_keys:
                weight = _ZERO
            elif free_total > _ZERO:
                weight = amount / free_total
            else:
                # Every candidate line is zero-valued: pro rata is undefined, so
                # split equally rather than silently dropping the document.
                weight = _ONE / Decimal(len(free_keys))
            weights[(key, doc_id)] = weight
    return weights


# Subsets are enumerated exhaustively, so refuse to try it on an entry with an
# implausible number of counterpart lines rather than melting on 2**n.
_MAX_SUBSET_SEARCH_LINES = 12


def _exact_amount_subset(
    free_lines: list[tuple[object, Decimal]],
    target: Decimal,
) -> list[tuple[object, Decimal]] | None:
    """The one set of lines summing exactly to *target*, or None.

    Searched smallest set first — a document equal to a single line binds to
    that line, never to a larger combination that happens to reach the same
    total.  Returns None when a size yields several candidates (ambiguous: the
    caller falls back to pro rata) or when none does.
    """
    if target <= _ZERO or not free_lines or len(free_lines) > _MAX_SUBSET_SEARCH_LINES:
        return None
    for size in range(1, len(free_lines) + 1):
        matches = [
            combo
            for combo in itertools.combinations(free_lines, size)
            if sum((amount for _key, amount in combo), _ZERO) == target
        ]
        if len(matches) == 1:
            return list(matches[0])
        if len(matches) > 1:
            return None
    return None


_OD_RESULT_SQL = "substr(jel.account_code, 1, 1) IN ('6', '7')"
_OD_PP_RESULT_OR_ASSET_SQL = f"({_OD_RESULT_SQL} OR ({depreciable_asset_sql('jel.account_code')}))"

# The lines VAT expansion may rewrite: a bank entry's counterpart lines (all but
# the bank leg) and, for an OD entry carrying entry_document_links, its class 6/7
# lines (plus, on PP books, depreciable class 20–27 lines and private-use lines on
# 109 — distinguishing private consumption from an owner-funding credit leg).
# Shared by the ledger-wide split detection and the entry-scoped share lookup
# below so the two can never disagree about what an expandable line is.
_EXPANDABLE_LINES_SQL = (
    "SELECT je.id AS entry_id, jel.id AS line_id, jel.account_code, "
    "       jel.debit, jel.credit "
    "FROM journal_entries je "
    "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
    "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
    "WHERE jel.account_code != bt.account_code "
    "UNION ALL "
    "SELECT je.id, jel.id, jel.account_code, jel.debit, jel.credit "
    "FROM journal_entries je "
    "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
    "WHERE je.bank_transaction_id IS NULL "
    f"  AND {_OD_RESULT_SQL} "
    "  AND EXISTS ("
    "    SELECT 1 FROM entry_document_links edl WHERE edl.entry_id = je.id"
    "  )"
)


_UNSET = object()


def _owner_private_doc_sql(doc_alias: str = "d") -> str:
    """SQL predicate distinguishing private use on 109 from an owner-funding leg.

    Private consumption of a purchase is a debit to 109 (whereas a credit to 109
    funds a business purchase out of personal funds).  On a purchase credit note,
    reversing private consumption is a credit to 109 (whereas a debit to 109 on an
    ordinary credit note is the owner receiving the refund personally), except for
    the negative-subtotal charged-goods leg of a mixed credit note.  Sales never
    carry private input-VAT shares on 109.
    """
    return (
        f"(({doc_alias}.document_type IN ('purchase_invoice', 'tax_govt') "
        "AND CAST(jel.debit AS NUMERIC) > 0) "
        f"OR ({doc_alias}.document_type = 'credit_note_purchase_reversal' "
        "AND (CAST(jel.credit AS NUMERIC) > 0 "
        "OR (CAST(jel.debit AS NUMERIC) > 0 AND EXISTS ("
        "SELECT 1 FROM document_vat_lines dvl_neg "
        f"WHERE dvl_neg.document_id = {doc_alias}.id "
        "AND (CAST(dvl_neg.base_amount AS NUMERIC) < 0 "
        "OR CAST(dvl_neg.vat_amount AS NUMERIC) < 0))))))"
    )


def _resolve_owner_account(
    conn: Connection, owner_account: str | None | object = _UNSET
) -> str | None:
    if owner_account is _UNSET:
        return SOLE_PROPRIETOR_ACCOUNT if is_sole_proprietor(conn) else None
    return owner_account  # type: ignore[return-value]


def _od_expandable_account_sql(
    conn: Connection,
    owner_account: str | None | object = _UNSET,
    *,
    doc_alias: str | None = None,
) -> str:
    owner = _resolve_owner_account(conn, owner_account)
    if owner is None:
        return _OD_RESULT_SQL
    if doc_alias is not None:
        return (
            f"({_OD_PP_RESULT_OR_ASSET_SQL} "
            f"OR (jel.account_code = '{owner}' AND {_owner_private_doc_sql(doc_alias)}))"
        )
    return (
        f"(({_OD_PP_RESULT_OR_ASSET_SQL} AND EXISTS ("
        "SELECT 1 FROM entry_document_links edl WHERE edl.entry_id = je.id)) "
        f"OR (jel.account_code = '{owner}' AND EXISTS ("
        "SELECT 1 FROM entry_document_links edl "
        "JOIN documents d ON d.id = edl.document_id AND d.is_void = 0 "
        f"WHERE edl.entry_id = je.id AND {_owner_private_doc_sql('d')})))"
    )


def _bank_owner_filter_sql(owner: str | None, *, doc_alias: str | None = None) -> str:
    if owner is None:
        return ""
    if doc_alias is not None:
        return f"AND (jel.account_code != '{owner}' OR {_owner_private_doc_sql(doc_alias)}) "
    priv = _owner_private_doc_sql("d")
    return (
        f"AND (jel.account_code != '{owner}' "
        "OR EXISTS (SELECT 1 FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        f"WHERE a.bank_transaction_id = je.bank_transaction_id AND {priv}) "
        "OR EXISTS (SELECT 1 FROM bank_transaction_implied_vat iv "
        "JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        f"WHERE iv.bank_transaction_id = je.bank_transaction_id AND {priv})) "
    )


def _expandable_lines_sql(conn: Connection, owner_account: str | None | object = _UNSET) -> str:
    owner = _resolve_owner_account(conn, owner_account)
    if owner is None:
        return _EXPANDABLE_LINES_SQL
    return (
        "SELECT je.id AS entry_id, jel.id AS line_id, jel.account_code, "
        "       jel.debit, jel.credit "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE jel.account_code != bt.account_code "
        f"  {_bank_owner_filter_sql(owner)}"
        "UNION ALL "
        "SELECT je.id, jel.id, jel.account_code, jel.debit, jel.credit "
        "FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE je.bank_transaction_id IS NULL "
        f"  AND {_od_expandable_account_sql(conn, owner)}"
    )


def _read_expandable_lines(
    conn: Connection,
    where: str,
    params: list,
    *,
    owner_account: str | None | object = _UNSET,
) -> dict[int, list[tuple[int, str, Decimal]]]:
    """Expandable lines matching *where*, as ``(line id, account, |amount|)``."""
    rows = conn.execute(
        f"WITH expandable AS ({_expandable_lines_sql(conn, owner_account)}) "
        "SELECT entry_id, line_id, account_code, debit, credit FROM expandable "
        f"WHERE {where} ORDER BY entry_id, line_id",
        params,
    ).fetchall()

    lines: dict[int, list[tuple[int, str, Decimal]]] = {}
    for row in rows:
        amount = abs(Decimal(str(row["debit"])) - Decimal(str(row["credit"])))
        lines.setdefault(row["entry_id"], []).append((row["line_id"], row["account_code"], amount))
    return lines


def expandable_line_entry_ids(
    conn: Connection,
    where: str,
    params: list,
    *,
    owner_account: str | None | object = _UNSET,
) -> list[int]:
    """Entries having an expandable line that matches *where* (on ``account_code``).

    Lets a caller narrow a ledger-wide lookup to the entries a rule can actually
    touch — the VAT-deductibility resolver asks for the entries booked to a
    capped account — without duplicating the definition of an expandable line.
    """
    rows = conn.execute(
        f"WITH expandable AS ({_expandable_lines_sql(conn, owner_account)}) "
        f"SELECT DISTINCT entry_id FROM expandable WHERE {where} ORDER BY entry_id",
        params,
    ).fetchall()
    return [row["entry_id"] for row in rows]


def _entry_documents_by_source(
    conn: Connection,
    entry_ids: list[int],
    *,
    recognition_dates: dict[tuple[int, str], str] | None = None,
) -> tuple[dict[int, dict[str, Decimal]], dict[int, dict[str, Decimal]]]:
    """``(direct, implied)`` documents per entry, each ``{document id: amount}``.

    *direct* covers a bank entry's own allocations and an OD entry's
    ``entry_document_links``; *implied* covers the documents a target entry
    inherits from the source transaction of a ``bank_transaction_implied_vat``
    link.
    """
    direct: dict[int, dict[str, Decimal]] = {}
    implied: dict[int, dict[str, Decimal]] = {}
    # Each branch repeats the id list, so batch on a third of the usual size.
    for batch in _batched(sorted(set(entry_ids)), _ID_BATCH // 3):
        placeholders = ",".join("?" * len(batch))
        rows = conn.execute(
            "SELECT entry_id, doc_id, amount, source, recognition_date FROM ("
            "  SELECT je.id AS entry_id, d.id AS doc_id, a.allocated_amount AS amount, "
            "         'direct' AS source, d.document_date AS recognition_date "
            "  FROM journal_entries je "
            "  JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
            "  JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
            f"  WHERE je.id IN ({placeholders}) "
            "  UNION ALL "
            "  SELECT je.id, d.id, a.allocated_amount, 'implied', je.entry_date "
            "  FROM journal_entries je "
            "  JOIN bank_transaction_implied_vat iv "
            "    ON iv.bank_transaction_id = je.bank_transaction_id "
            "  JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id "
            "  JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
            f"  WHERE je.id IN ({placeholders}) "
            "  UNION ALL "
            "  SELECT je.id, d.id, edl.allocated_amount, 'direct', edl.vat_date "
            "  FROM journal_entries je "
            "  JOIN entry_document_links edl ON edl.entry_id = je.id "
            "  JOIN documents d ON d.id = edl.document_id AND d.is_void = 0 "
            f"  WHERE je.id IN ({placeholders})"
            ") ORDER BY entry_id, doc_id",
            batch * 3,
        ).fetchall()

        for row in rows:
            target = direct if row["source"] == "direct" else implied
            if recognition_dates is not None:
                pair = row["entry_id"], row["doc_id"]
                if target is direct or pair not in recognition_dates:
                    recognition_dates[pair] = row["recognition_date"]
            target.setdefault(row["entry_id"], {})[row["doc_id"]] = abs(Decimal(str(row["amount"])))
    return direct, implied


def _split_entry_documents(
    conn: Connection, entry_ids: list[int]
) -> dict[int, list[tuple[str, Decimal]]]:
    """Documents feeding each entry's VAT expansion, keyed by entry id.

    Mirrors :func:`vat_expansion_atoms`:
    a bank entry's own allocations, falling back to the source transaction's when
    it only carries implied VAT, and ``entry_document_links`` for OD entries.
    """
    direct, implied = _entry_documents_by_source(conn, entry_ids)
    return {
        eid: list(direct.get(eid, implied.get(eid, {})).items())
        for eid in set(direct) | set(implied)
    }


def split_entry_document_weights(
    conn: Connection, entry_id: int | None = None
) -> dict[tuple[int, str], Decimal]:
    """``(journal line id, document id)`` → share of that document the line carries.

    Only entries whose VAT expansion touches more than one line are represented;
    an absent pair carries weight 1.  Aggregate reports derive VAT with SQL that
    joins every expandable line to every allocated document, so without this
    weight a split entry would apply each document to each of its lines and
    multiply both base and VAT by the number of lines.
    """
    return _split_entry_document_weights(conn, [entry_id] if entry_id is not None else None)


def _split_entry_document_weights(
    conn: Connection,
    entry_ids: list[int] | None,
    *,
    owner_account: str | None | object = _UNSET,
) -> dict[tuple[int, str], Decimal]:
    if entry_ids is None:
        lines = _read_expandable_lines(
            conn,
            "entry_id IN (SELECT entry_id FROM expandable GROUP BY entry_id HAVING COUNT(*) > 1)",
            [],
            owner_account=owner_account,
        )
    else:
        marks = ",".join("?" * len(entry_ids))
        lines = _read_expandable_lines(
            conn, f"entry_id IN ({marks})", entry_ids, owner_account=owner_account
        )
        lines = {eid: rows for eid, rows in lines.items() if len(rows) > 1}
    if not lines:
        return {}
    docs = _split_entry_documents(conn, sorted(lines))

    weights: dict[tuple[int, str], Decimal] = {}
    for entry_id, entry_lines in lines.items():
        entry_docs = docs.get(entry_id)
        if not entry_docs:
            continue
        for (line_id, doc_id), weight in apportion_document_weights(
            [(line_id, amount) for line_id, _account, amount in entry_lines], entry_docs
        ).items():
            weights[(int(line_id), doc_id)] = weight  # type: ignore[arg-type]
    return weights


def attachment_moves_shares(
    conn: Connection, bank_tx_id: int, document_id: str, amount: Decimal
) -> bool:
    """Whether matching ``document_id`` for ``amount`` to ``bank_tx_id`` would change
    the share of a line that a document already on its entry carries.

    The split of an entry booked on several accounts is inferred from amounts
    (:func:`apportion_document_weights`): a newcomer whose amount equals a set of
    lines is bound to them, and takes them from the documents beside it. So a
    document with no VAT of its own can still move theirs, to an account
    deductible at another rate. Asked with the rule itself, never a copy of it.

    False for a movement that is not booked, an entry with a single expandable
    line, and one that carries no other document: nothing is there to move.
    """
    entry = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (bank_tx_id,)
    ).fetchone()
    if entry is None:
        return False
    lines = _read_expandable_lines(conn, "entry_id = ?", [entry["id"]]).get(entry["id"], [])
    if len(lines) <= 1:
        return False
    direct, _implied = _entry_documents_by_source(conn, [entry["id"]])
    held = [
        (doc, share) for doc, share in direct.get(entry["id"], {}).items() if doc != document_id
    ]
    if not held:
        return False
    keyed = [(line_id, line_amount) for line_id, _account, line_amount in lines]
    before = apportion_document_weights(keyed, held)
    after = apportion_document_weights(keyed, [*held, (document_id, abs(amount))])
    return any(after[pair] != share for pair, share in before.items())


_CREDIT_NOTE_TYPES = ("credit_note_purchase_reversal", "credit_note_sale_reversal")


@dataclass(frozen=True)
class _MixedCreditInfo:
    """Sign breakdown of a credit note mixing positive credits with negative charges."""

    normal_is_debit: bool  # False for purchase CN (Cr), True for sale CN (Dr)
    pos_gross: Decimal  # sum(base + vat) of positive lines (> 0)
    neg_gross: Decimal  # abs(sum(base + vat)) of negative lines (> 0)


def _mixed_credit_info(
    conn: Connection, document_ids: Collection[str]
) -> dict[str, _MixedCreditInfo]:
    """Return :class:`_MixedCreditInfo` for credit notes that carry both positive and
    negative VAT subtotals and a strictly positive net credit total.

    Returns ``{}`` on databases without such documents (zero extra work on ordinary
    entries).
    """
    ids = sorted(set(document_ids))
    if not ids:
        return {}
    by_doc: dict[str, tuple[str, list[tuple[Decimal, Decimal]]]] = {}
    for start in range(0, len(ids), _ID_BATCH):
        batch = ids[start : start + _ID_BATCH]
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
            "SELECT d.id, d.document_type, dvl.base_amount, dvl.vat_amount "
            "FROM documents d "
            "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
            f"WHERE d.id IN ({marks}) "
            "AND d.document_type IN ('credit_note_purchase_reversal', 'credit_note_sale_reversal')",
            batch,
        ).fetchall():
            entry = by_doc.setdefault(r["id"], (r["document_type"], []))
            entry[1].append((Decimal(str(r["base_amount"])), Decimal(str(r["vat_amount"]))))

    result: dict[str, _MixedCreditInfo] = {}
    for doc_id, (doc_type, lines) in by_doc.items():
        pos_gross = _ZERO
        neg_gross = _ZERO
        has_pos = False
        has_neg = False
        for base, vat in lines:
            gross = base + vat
            if base > _ZERO or vat > _ZERO:
                has_pos = True
                pos_gross += gross
            elif base < _ZERO or vat < _ZERO:
                has_neg = True
                neg_gross += -gross
        if has_pos and has_neg and (pos_gross - neg_gross) > _ZERO:
            result[doc_id] = _MixedCreditInfo(
                normal_is_debit=(doc_type == "credit_note_sale_reversal"),
                pos_gross=pos_gross,
                neg_gross=neg_gross,
            )
    return result


def _read_signed_expandable_lines(
    conn: Connection,
    where: str,
    params: list,
    *,
    owner_account: str | None | object = _UNSET,
) -> dict[int, list[tuple[int, str, bool, Decimal]]]:
    """Expandable lines matching *where*, as ``(line id, account, is_debit, |amount|)``."""
    rows = conn.execute(
        f"WITH expandable AS ({_expandable_lines_sql(conn, owner_account)}) "
        "SELECT entry_id, line_id, account_code, debit, credit FROM expandable "
        f"WHERE {where} ORDER BY entry_id, line_id",
        params,
    ).fetchall()

    lines: dict[int, list[tuple[int, str, bool, Decimal]]] = {}
    for row in rows:
        debit = Decimal(str(row["debit"]))
        credit = Decimal(str(row["credit"]))
        is_debit = debit > _ZERO
        amount = debit if is_debit else credit
        lines.setdefault(row["entry_id"], []).append(
            (row["line_id"], row["account_code"], is_debit, amount)
        )
    return lines


def _apportion_side_lines(
    side_lines: list[tuple[int, str, Decimal]], doc_id: str, target: Decimal
) -> dict[int, Decimal]:
    """Apportion a document component across one side's expandable lines."""
    if not side_lines:
        return {}
    if len(side_lines) == 1:
        return {side_lines[0][0]: _ONE}
    weights = apportion_document_weights(
        [(lid, amt) for lid, _acct, amt in side_lines], [(doc_id, target)]
    )
    return {lid: weights.get((lid, doc_id), _ZERO) for lid, _acct, _amt in side_lines}


def _classify_mixed_credit_entry(
    entry_lines: list[tuple[int, str, bool, Decimal]],
    doc_id: str,
    info: _MixedCreditInfo,
) -> tuple[str, dict[int, Decimal], dict[int, Decimal]]:
    """Classify how an entry books a mixed credit note.

    Returns ``(mode, pos_weights, neg_weights)`` where ``mode`` is:

    - ``"single"``: one expandable line (net booking); sign of each VAT line is preserved.
    - ``"gross_split"``: lines on both sides (credited leg on ``normal_is_debit`` and
      charged leg on ``not normal_is_debit``); positive VAT lines map exclusively to the
      credit-side lines, negative VAT lines map exclusively to the charge-side lines.
    - ``"ambiguous"``: multiple expandable lines all on the same side (cannot tell which
      line carries the charged goods vs the credited deposit/goods).
    """
    if len(entry_lines) <= 1:
        only = {entry_lines[0][0]: _ONE} if entry_lines else {}
        return "single", only, only
    normal_lines = [
        (lid, acct, amt) for lid, acct, is_d, amt in entry_lines if is_d == info.normal_is_debit
    ]
    charge_lines = [
        (lid, acct, amt) for lid, acct, is_d, amt in entry_lines if is_d != info.normal_is_debit
    ]
    if normal_lines and charge_lines:
        return (
            "gross_split",
            _apportion_side_lines(normal_lines, doc_id, info.pos_gross),
            _apportion_side_lines(charge_lines, doc_id, info.neg_gross),
        )
    return "ambiguous", {}, {}


def expansion_mixed_credit_shares(
    conn: Connection,
    entry_ids: Collection[int],
    document_ids: Collection[str],
) -> tuple[
    dict[tuple[int, str], tuple[tuple[Decimal, str], ...]],
    dict[tuple[int, str], tuple[tuple[Decimal, str], ...]],
    set[tuple[int, str]],
]:
    """Per-direction account shares for mixed credit notes booked on *entry_ids*.

    Returns ``(credit_shares, charge_shares, ambiguous)`` keyed by ``(entry_id, doc_id)``:

    - For a **gross split** entry (lines on both sides, e.g. ``Dr 600 121.00`` for goods
      and ``Cr 416 150.00`` for a returned deposit), ``credit_shares`` carries only the
      credit-side lines and ``charge_shares`` carries only the charge-side lines.
    - For an **ambiguous** same-side split (2+ expandable lines all on the same side),
      the ``(entry_id, doc_id)`` pair is placed in ``ambiguous`` so callers can block it.
    - Non-mixed documents and single-line net bookings are absent (callers fall back to
      :func:`expansion_document_shares`).
    """
    mixed = _mixed_credit_info(conn, document_ids)
    if not mixed or not entry_ids:
        return {}, {}, set()

    signed_lines: dict[int, list[tuple[int, str, bool, Decimal]]] = {}
    for batch in _batched(sorted(set(entry_ids))):
        marks = ",".join("?" * len(batch))
        signed_lines.update(_read_signed_expandable_lines(conn, f"entry_id IN ({marks})", batch))
    if not signed_lines:
        return {}, {}, set()

    direct, implied = _entry_documents_by_source(conn, sorted(signed_lines))
    credit_shares: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]] = {}
    charge_shares: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]] = {}
    ambiguous: set[tuple[int, str]] = set()
    for entry_id, entry_lines in signed_lines.items():
        acct_by_line = {lid: acct for lid, acct, _is_d, _amt in entry_lines}
        for source in (implied, direct):
            for doc_id in source.get(entry_id, ()):
                info = mixed.get(doc_id)
                if info is None:
                    continue
                mode, pos_w, neg_w = _classify_mixed_credit_entry(entry_lines, doc_id, info)
                if mode == "gross_split":
                    credit_parts = tuple(
                        (w, acct_by_line[lid]) for lid, w in pos_w.items() if w > _ZERO
                    )
                    charge_parts = tuple(
                        (w, acct_by_line[lid]) for lid, w in neg_w.items() if w > _ZERO
                    )
                    if credit_parts:
                        credit_shares[(entry_id, doc_id)] = credit_parts
                    if charge_parts:
                        charge_shares[(entry_id, doc_id)] = charge_parts
                elif mode == "ambiguous":
                    ambiguous.add((entry_id, doc_id))
    return credit_shares, charge_shares, ambiguous


def expansion_document_shares(
    conn: Connection,
    entry_ids: Collection[int],
    *,
    recognition_dates: dict[tuple[int, str], str] | None = None,
    owner_account: str | None | object = _UNSET,
) -> dict[tuple[int, str], tuple[tuple[Decimal, str], ...]]:
    """``(entry id, document id)`` → the ``(share, account code)`` its lines carry.

    :func:`split_entry_document_weights` answers the aggregate SQL's question —
    "how much of this document does *this line* carry" — for the entries that
    have more than one expandable line.  This answers the document's side of the
    same apportionment for *any* entry: which accounts a document's base and VAT
    land on, and in what proportion.  An entry booking its counterpart to a
    single line yields that one line at a full share, so the two views agree by
    construction.

    Callers use it to resolve a rule that depends on the *account* — VAT
    deductibility above all: a document paid by a split entry is
    deductible at each line's own rate, not at whichever capped line the entry
    happened to list first.  Lines with a zero share are omitted; an entry with
    no expandable line at all (an internal transfer, an OD booking outside class
    6/7) is absent, and callers fall back to their no-restriction default.

    Directly allocated and implied-VAT documents are apportioned separately, so
    an entry carrying **both** (a transaction with its own invoice that also
    inherits VAT from another — links the guards refuse) resolves a
    rate for each.  The aggregate VAT return counts both branches, and a
    document missing from this map would silently deduct in full.
    """
    if not entry_ids:
        return {}

    lines: dict[int, list[tuple[int, str, Decimal]]] = {}
    for batch in _batched(sorted(set(entry_ids))):
        placeholders = ",".join("?" * len(batch))
        lines.update(
            _read_expandable_lines(
                conn,
                f"entry_id IN ({placeholders})",
                batch,
                owner_account=owner_account,
            )
        )
    if not lines:
        return {}
    direct, implied = _entry_documents_by_source(
        conn, sorted(lines), recognition_dates=recognition_dates
    )

    shares: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]] = {}
    for entry_id, entry_lines in lines.items():
        # Implied first, so an entry holding both lets its own allocation win —
        # the rule the per-entry expansion follows.
        for source in (implied, direct):
            entry_docs = list(source.get(entry_id, {}).items())
            if not entry_docs:
                continue
            # Empty for a single-line entry: that line carries the whole document.
            weights = apportion_document_weights(
                [(line_id, amount) for line_id, _account, amount in entry_lines], entry_docs
            )
            for doc_id, _amount in entry_docs:
                parts = tuple(
                    (weights.get((line_id, doc_id), _ONE), account)
                    for line_id, account, _amount in entry_lines
                    if weights.get((line_id, doc_id), _ONE) > _ZERO
                )
                if parts:
                    shares[(entry_id, doc_id)] = parts
    return shares


# Entry-id lists are chunked into IN(...) batches rather than passed whole, so a
# year-sized export cannot run into the host's bound-parameter limit.
_ID_BATCH = 400


def _batched(items: list[int], size: int = _ID_BATCH):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def line_documents(conn: Connection, entry_ids: list[int]) -> dict[int, tuple[str, ...]]:
    """Documents backing each journal line of *entry_ids*, keyed by line id.

    Listings that show a supporting-document reference next to a posting must
    not join ``allocations`` straight onto the row query.  That join
    repeats the *line* once per allocated document, so a transaction settling
    three invoices would print each of its lines three times — and the ledger's
    running balance would count the amount three times with it.

    Resolving the documents separately keeps one row per posting.  Which
    documents a line gets is the apportionment already computed for VAT: for a
    **split** entry only those with a non-zero weight, so a financial-charge line
    is not credited with the invoice that funded the capitalised line beside it.
    An entry booking its counterpart to a single line carries every document
    allocated to it, which is what the weights say too (empty map ⇒ weight 1).

    Only documents allocated through the entry's own bank transaction are
    resolved, exactly as the replaced join did; ``entry_document_links`` remain
    out of scope here.
    """
    if not entry_ids:
        return {}

    docs_by_entry: dict[int, list[str]] = {}
    lines_by_entry: dict[int, list[int]] = {}
    for batch in _batched(sorted(set(entry_ids))):
        placeholders = ",".join("?" * len(batch))
        for row in conn.execute(
            "SELECT je.id AS entry_id, a.document_id "
            "FROM journal_entries je "
            "JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
            f"WHERE je.id IN ({placeholders}) "
            "ORDER BY je.id, a.id",
            batch,
        ).fetchall():
            docs_by_entry.setdefault(row["entry_id"], []).append(row["document_id"])
        for row in conn.execute(
            "SELECT id AS line_id, entry_id FROM journal_entry_lines "
            f"WHERE entry_id IN ({placeholders}) ORDER BY entry_id, id",
            batch,
        ).fetchall():
            lines_by_entry.setdefault(row["entry_id"], []).append(row["line_id"])

    if not docs_by_entry:
        return {}
    weights = split_entry_document_weights(conn)

    result: dict[int, tuple[str, ...]] = {}
    for entry_id, entry_docs in docs_by_entry.items():
        for line_id in lines_by_entry.get(entry_id, []):
            if any((line_id, doc_id) in weights for doc_id in entry_docs):
                result[line_id] = tuple(
                    doc_id for doc_id in entry_docs if weights.get((line_id, doc_id), _ZERO) > _ZERO
                )
            else:
                result[line_id] = tuple(entry_docs)
    return result


def _payroll_entity_id(conn: Connection) -> int | None:
    try:
        row = conn.execute(
            "SELECT value FROM company_info WHERE key = 'payroll_entity_id'"
        ).fetchone()
    except Exception:
        return None
    return int(row["value"]) if row else None


def expand_entry_vat(conn: Connection, entry: JournalEntry) -> JournalEntry:
    """Render a stored gross entry using the shared deductible-VAT atoms.

    Group the resolved atoms by posting, VAT account, rate and direction. Each
    posting keeps its undocumented remainder and non-deductible VAT in its cost;
    no apportionment, deductibility or register-override rule is repeated here.
    """
    return expand_entries_vat(conn, [entry])[0]


def _render_entry_vat(
    entry: JournalEntry, atoms: list[VatExpansionAtom], line_ids: list[int]
) -> JournalEntry:
    vat_by_line: dict[int, dict[tuple[str, str, bool], Decimal]] = {}
    legacy_lines = {atom.line_id for atom in atoms if atom.legacy_credit}
    for atom in atoms:
        amounts = vat_by_line.setdefault(atom.line_id, {})
        # A reversal and a charge at the same rate are separate VAT movements.
        key = (
            atom.vat_account,
            atom.vat_rate,
            atom.deductible_vat < _ZERO and not atom.legacy_credit,
        )
        amounts[key] = amounts.get(key, _ZERO) + atom.deductible_vat

    new_lines: list[JournalEntryLine] = []
    for line_id, line in zip(line_ids, entry.lines, strict=True):
        amounts = vat_by_line.get(line_id, {})
        total_vat = sum(amounts.values(), _ZERO)
        is_debit = line.debit > _ZERO
        legacy = line_id in legacy_lines
        debit, credit = vat_line_delta(
            line.debit if is_debit else line.credit, is_debit, total_vat, in_window=not legacy
        )
        new_lines.append(replace(line, debit=line.debit - debit, credit=line.credit - credit))
        for (vat_account, _rate, _negative), vat in amounts.items():
            if vat != _ZERO:
                vat_debit, vat_credit = _vat_columns(vat, is_debit, legacy)
                new_lines.append(
                    JournalEntryLine(
                        account_code=vat_account,
                        debit=vat_debit,
                        credit=vat_credit,
                        description=line.description,
                    )
                )
    return JournalEntry(
        id=entry.id,
        entry_date=entry.entry_date,
        journal_code=entry.journal_code,
        description=entry.description,
        bank_transaction_id=entry.bank_transaction_id,
        lines=new_lines,
    )


def expand_entries_vat(
    conn: Connection,
    entries: list[JournalEntry],
) -> list[JournalEntry]:
    """Expand VAT lines for a list of journal entries."""
    if not entries:
        return []
    atoms_by_entry: dict[int, list[VatExpansionAtom]] = {}
    line_ids: dict[int, list[int]] = {}
    policy = load_company_vat_policy(conn)
    # The atom query binds the selection once per UNION branch.
    for batch in _batched(sorted({entry.id for entry in entries}), _ID_BATCH // 3):
        atoms = _vat_expansion_atoms(conn, None, None, True, batch, policy=policy)
        if not atoms:
            continue
        for atom in atoms:
            atoms_by_entry.setdefault(atom.entry_id, []).append(atom)
        marks = ",".join("?" * len(batch))
        # JournalEntryLine has no stored id. Its order is the journal line id order.
        for row in conn.execute(
            "SELECT entry_id, id FROM journal_entry_lines "
            f"WHERE entry_id IN ({marks}) ORDER BY entry_id, id",
            batch,
        ).fetchall():
            line_ids.setdefault(row["entry_id"], []).append(row["id"])
    return [
        _render_entry_vat(entry, atoms_by_entry[entry.id], line_ids[entry.id])
        if entry.id in atoms_by_entry
        else entry
        for entry in entries
    ]


@dataclass(frozen=True)
class VatExpansionAtom:
    """One per-(journal line, document VAT line) deductible-VAT atom.

    The single source both the aggregate reports
    (:func:`vat_expansion_adjustments` → trial balance / P&L / balance sheet)
    and the per-account ledger consume, so their VAT carve-outs cannot drift
    (the ledger's parallel SQL omitted the deductibility cap,
    the payroll-entity and OUV exclusions, and the recognition-date window).

    ``deductible_vat`` is cent-quantized after the allocation proportion, the
    split-entry apportionment weight and the per-account
    deductibility cap.  ``recognition_date`` is the accrual date the aggregate
    keys the atom on: the document date (direct allocations), the target
    entry's date (implied VAT) or the link's ``vat_date``
    (entry_document_links), and the entry's own date where that date is before
    the books (:func:`vat_books_start`).  ``entry_date`` is the gross line's own posting
    date — when the two fall in different report windows the ledger shows the
    atom as a standalone adjustment row instead of netting it into the line.
    """

    line_id: int
    entry_id: int
    entry_date: str
    account_code: str
    document_id: str
    deductible_vat: Decimal
    is_debit: bool
    is_pnl: bool
    recognition_date: str
    vat_rate: str
    vat_account: str
    line_gross: Decimal = Decimal("0")
    legacy_credit: bool = False

    @property
    def vat_columns(self) -> tuple[Decimal, Decimal]:
        """VAT debit and credit, preserving the movements of older snapshots."""
        return _vat_columns(self.deductible_vat, self.is_debit, self.legacy_credit)


def _vat_columns(vat: Decimal, is_debit: bool, legacy: bool) -> tuple[Decimal, Decimal]:
    if vat < _ZERO and not legacy:
        is_debit = not is_debit
        vat = -vat
    return (vat, _ZERO) if is_debit else (_ZERO, vat)


def vat_line_delta(
    line_gross: Decimal,
    is_debit: bool,
    total_vat: Decimal,
    *,
    in_window: bool = True,
) -> tuple[Decimal, Decimal]:
    """Return ``(debit_reduction, credit_reduction)`` for one journal line's VAT total.

    Matches :func:`_render_entry_vat` and :func:`reports.account_ledger` identically:
    when an in-window line's VAT reduction exceeds its raw ``line_gross`` (for instance
    on a mixed-rate credit note whose net credit is smaller than the reversed VAT), the
    excess flips onto the opposite debit/credit column rather than leaving a negative
    debit or credit figure in aggregate reports. Pass ``in_window=False`` for
    standalone adjustments and legacy snapshots that retain signed amounts.
    """
    if in_window:
        net = line_gross - total_vat
        if is_debit:
            return (total_vat, _ZERO) if net >= _ZERO else (line_gross, net)
        return (_ZERO, total_vat) if net >= _ZERO else (net, line_gross)
    return (total_vat, _ZERO) if is_debit else (_ZERO, total_vat)


def _register_override_lines(
    conn: Connection, entry_ids: list[int] | None
) -> dict[tuple[int, str], Decimal]:
    """``(entry id, account code) → recoverable VAT the register STATES``.

    A fixed-asset row's ``recoverable_vat_override`` is a depreciable-base
    decision: an override of 0 records that the booking's VAT was never
    deducted (e.g. works whose VAT was booked as non-deductible) and belongs in
    the acquisition value (art. 3:13 KB WVV).  The computed expansion must
    honour it — otherwise the balance sheet nets VAT off an account whose
    register (and depreciation schedule) carries it gross, the two can never
    tie, and a phantom 411 receivable appears for VAT that is not recoverable.

    A line is governed by the register only when EVERY non-void asset linked
    to it carries an override — a mixed line (one asset decided, one not) is
    left to the computed model, since the override speaks only for its own
    asset and no stored association apportions the line's VAT between them.
    Empty (hence byte-identical) on any ledger without overrides.
    ``entry_ids`` limits the answer to the selected entries.
    """
    entry_filter = f"AND je.id IN ({','.join('?' * len(entry_ids))})" if entry_ids else ""
    try:
        rows = conn.execute(
            "SELECT fa.bank_transaction_id AS tx, fa.asset_account AS acct, "
            "fa.recoverable_vat_override AS ov, je.id AS entry_id "
            "FROM fixed_assets fa "
            "JOIN journal_entries je ON je.bank_transaction_id = fa.bank_transaction_id "
            f"WHERE fa.is_void = 0 AND fa.bank_transaction_id IS NOT NULL {entry_filter}",
            entry_ids or [],
        ).fetchall()
    except OperationalError:
        return {}

    by_line: dict[tuple[int, str], list] = {}
    for r in rows:
        by_line.setdefault((r["entry_id"], r["acct"]), []).append(r["ov"])
    return {
        key: sum(Decimal(str(ov)) for ov in ovs)
        for key, ovs in by_line.items()
        if all(ov is not None for ov in ovs)
    }


def vat_expansion_atoms(
    conn: Connection,
    from_date: str | None = None,
    to_date: str | None = None,
    exclude_ouv: bool = True,
    *,
    entry_id: int | None = None,
) -> list[VatExpansionAtom]:
    """Resolve every deductible-VAT atom recognised in the window.

    Three branches mirror ``expand_entry_vat``: direct bank-TX allocations
    (keyed on ``d.document_date``), implied VAT (``je.entry_date``) and
    entry_document_links (``edl.vat_date``).  Atoms with a zero apportionment
    weight or a zero deductible amount are dropped — exactly the rows the
    aggregate skips.
    ``entry_id`` scopes the same resolver to the entry view, without a date
    window: its documents can be recognised outside the payment's year.
    """
    return _vat_expansion_atoms(
        conn,
        from_date,
        to_date,
        exclude_ouv,
        [entry_id] if entry_id is not None else None,
    )


def vat_books_start(conn: Connection) -> str | None:
    """The first day of the books' first exercise, or None for books with no entry.

    The books count their years from the exercise of their first entry
    (``reports.balance_sheet``). A document dated before that day (an invoice to the
    company in formation, a supplier's last invoice before the opening) has no year of
    the books to hold its VAT, while the 411 balance would hold it: the balance sheet
    was out by that VAT. Its VAT is counted on the date of the entry that pays or links
    it, with the cost it is taken off (:func:`_vat_expansion_rows`, which reads the same
    first exercise in its query); the VAT return still dates it by the invoice. While
    the current snapshots of the books counted it otherwise (the document's date, or the
    books' first day), every year keeps their form (``year_close.vat_before_books_in_force``).
    """
    first = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()["d"]
    if first is None:
        return None
    closing = load_closing(conn)
    return closing.start(closing.year_of(first))


def _vat_expansion_rows(
    conn: Connection,
    from_date: str | None,
    to_date: str | None,
    exclude_ouv: bool,
    entry_ids: list[int] | None,
    *,
    vat_line_ids: list[int] | None = None,
    owner_account: str | None | object = _UNSET,
    closing: Closing | None = None,
    before_books_forms: list[dict] | None = None,
) -> list[Row]:
    """Fetch the selected postings or the instalments of selected invoices.

    ``closing`` is the company's closing date, which dates the books' first exercise
    (:func:`vat_books_start`); without it a date before the books is kept as it is.
    ``before_books_forms`` are the current snapshots' forms
    (``year_close.vat_before_books_forms``), from which the query takes the one in
    force (``year_close.vat_before_books_in_force``).
    """
    base_where = "WHERE 1=1"
    base_params = entry_ids or vat_line_ids or []
    if entry_ids is not None:
        marks = ",".join("?" * len(entry_ids))
        base_where += f" AND je.id IN ({marks})"
    elif vat_line_ids is not None:
        marks = ",".join("?" * len(vat_line_ids))
        base_where += f" AND dvl.id IN ({marks})"
    if exclude_ouv:
        base_where += " AND je.journal_code != 'OUV'"

    # Accrual basis: each branch recognises a document's VAT in the period of
    # the document's own date — direct allocations key off the invoice date
    # (d.document_date), OD entry-document links off their explicit edl.vat_date,
    # and implied-VAT targets (which have no invoice of their own) stay on the
    # target entry's je.entry_date (its payment period).
    #
    # CAVEAT: the gross 2-line journal entry remains payment-dated. For a
    # document whose invoice date and payment date fall in different periods,
    # the VAT slice derived here lands in the invoice period while the gross
    # expense (the journal line) lands in the payment period. This is
    # deliberate — it makes the periodic VAT return accrual-correct — but it
    # means sub-annual (and year-boundary) account reports will not internally
    # reconcile (gross-vs-VAT period skew). Accepted trade-off.
    #
    # A date before the books has no year of the books to be counted in
    # (:func:`vat_books_start`): that VAT is counted on the date of the entry that
    # pays or links the document, with its cost. The rules (the account's
    # deductibility, the company's VAT status) still read the document's own date,
    # ``rule_date``, and so does the rounding of a reverse charge's instalments.
    def _date_clause(date_col: str) -> tuple[str, list]:
        clause = ""
        p: list = []
        if from_date:
            clause += f" AND {date_col} >= ?"
            p.append(from_date)
        if to_date:
            clause += f" AND {date_col} <= ?"
            p.append(to_date)
        return clause, p

    # vat_books_start's exercise and year_close.vat_before_books_in_force, read in
    # this query rather than apart.
    first_year = closing.sql_year("MIN(entry_date)") if closing else "NULL"
    start = closing.sql_start("MIN(entry_date)") if closing else "NULL"
    snaps_sql = (
        "SELECT json_extract(value, '$.year') AS year, json_extract(value, '$.form') AS form, "
        "json_extract(value, '$.rank') AS rank "
        "FROM json_each(?)"
    )
    books_sql = (
        "SELECT f.first_year, f.start, "
        "COALESCE((SELECT s.form FROM snaps s WHERE s.year >= f.first_year "
        "ORDER BY s.rank DESC LIMIT 1), 'payment') AS form "
        f"FROM (SELECT {first_year} AS first_year, {start} AS start FROM journal_entries) f"
    )
    year_of = closing.sql_year if closing else (lambda column: "NULL")

    def _moved(column: str) -> str:
        return (
            f"CASE WHEN {year_of(column)} < (SELECT first_year FROM books) "
            "THEN CASE (SELECT form FROM books) WHEN 'payment' THEN je.entry_date "
            f"WHEN 'first_day' THEN (SELECT start FROM books) ELSE {column} END "
            f"ELSE {column} END"
        )

    direct_day = _moved("d.document_date")
    edl_day = _moved("edl.vat_date")
    direct_clause, direct_params = _date_clause(direct_day)
    implied_clause, implied_params = _date_clause("je.entry_date")
    edl_clause, edl_params = _date_clause(edl_day)

    # Exclude payroll entity bank TXs: their payments bundle wages (no VAT)
    # with service fees into account 62. VAT is handled via the wage breakdown.
    payroll_eid = _payroll_entity_id(conn)

    def _payroll_filter(date_col: str) -> tuple[str, list]:
        """Leave the payroll's payments out of one branch, recognised on ``date_col``.

        A payment with no entity is not the payroll's: `!=` alone is NULL there and
        drops its VAT from the trial balance while the return keeps it. A
        year deposited before that rule took effect keeps the earlier form
        (``vat.vat_line_rules_legacy_years``).
        """
        if payroll_eid is None:
            return "", []
        from komptine.vat import vat_line_rules_legacy_years

        legacy = sorted(vat_line_rules_legacy_years(conn))
        if not legacy:
            return "AND (bt.entity_id IS NULL OR bt.entity_id != ?) ", [payroll_eid]
        marks = ",".join("?" * len(legacy))
        return (
            "AND (bt.entity_id != ? OR (bt.entity_id IS NULL "
            f"AND CAST(substr({date_col}, 1, 4) AS INTEGER) NOT IN ({marks}))) ",
            [payroll_eid, *legacy],
        )

    direct_payroll, direct_payroll_params = _payroll_filter("d.document_date")
    implied_payroll, implied_payroll_params = _payroll_filter("je.entry_date")

    if vat_line_ids is not None:
        # An implied payment borrows the document but does not settle it.
        implied_clause += " AND 0"
    owner = _resolve_owner_account(conn, owner_account)
    bank_owner_clause = _bank_owner_filter_sql(owner, doc_alias="d")
    od_account_clause = _od_expandable_account_sql(conn, owner, doc_alias="d")
    return conn.execute(
        f"WITH snaps AS ({snaps_sql}), books AS ({books_sql}) "
        "SELECT line_id, entry_id, entry_date, recognition_date, rule_date, implied_entry, "
        "document_id, dvl_id, account_code, base_amount, vat_amount, vat_grid_code, debit, credit, "
        "document_type, "
        "account_type, allocated_amount, amount_incl_vat, vat_rate, made_at FROM ("
        "SELECT jel.id AS line_id, je.id AS entry_id, je.entry_date AS entry_date, "
        f"{direct_day} AS recognition_date, d.document_date AS rule_date, NULL AS implied_entry, "
        "d.id AS document_id, dvl.id AS dvl_id, jel.account_code, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, jel.debit, jel.credit, "
        "d.document_type, acc.account_type, "
        "a.allocated_amount, d.amount_incl_vat, dvl.vat_rate, "
        "MAX(COALESCE(a.created_at, ''), COALESCE(je.created_at, '')) AS made_at "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{direct_clause} "
        "AND jel.account_code != bt.account_code "
        f"{bank_owner_clause}{direct_payroll}"
        "UNION ALL "
        "SELECT jel.id AS line_id, je.id AS entry_id, je.entry_date AS entry_date, "
        "je.entry_date AS recognition_date, je.entry_date AS rule_date, je.id AS implied_entry, "
        "d.id AS document_id, dvl.id AS dvl_id, jel.account_code, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, jel.debit, jel.credit, "
        "d.document_type, acc.account_type, "
        "a.allocated_amount, d.amount_incl_vat, dvl.vat_rate, "
        "COALESCE(je.created_at, '') AS made_at "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.bank_transaction_id = je.bank_transaction_id "
        "JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{implied_clause} "
        "AND jel.account_code != bt.account_code "
        f"{bank_owner_clause}{implied_payroll}"
        "UNION ALL "
        "SELECT jel.id AS line_id, je.id AS entry_id, je.entry_date AS entry_date, "
        f"{edl_day} AS recognition_date, edl.vat_date AS rule_date, NULL AS implied_entry, "
        "d.id AS document_id, dvl.id AS dvl_id, jel.account_code, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, jel.debit, jel.credit, "
        "d.document_type, acc.account_type, "
        "edl.allocated_amount, d.amount_incl_vat, dvl.vat_rate, "
        "MAX(COALESCE(edl.created_at, ''), COALESCE(je.created_at, '')) AS made_at "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN entry_document_links edl ON edl.entry_id = je.id "
        "JOIN documents d ON d.id = edl.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{edl_clause} "
        f"AND {od_account_clause}"
        ")",
        [json.dumps(before_books_forms or [])]
        + base_params
        + direct_params
        + direct_payroll_params
        + base_params
        + implied_params
        + implied_payroll_params
        + base_params
        + edl_params,
    ).fetchall()


def _atom_row_key(row) -> tuple:
    """What tells one resolver row from another: the posting, the document and its line."""
    return (
        row["entry_id"],
        row["line_id"],
        row["document_id"],
        row["dvl_id"],
        row["implied_entry"],
    )


def _spread_reverse_charge(
    items: list, rate: Decimal, total: Decimal, *, capped: bool = False
) -> list[Decimal]:
    """``total`` over ``items``, in their order: each its own rounding, the cents the
    rounding left over to those it shorted most, one each in turn until none is left, so
    the shares always add up to ``total``. ``capped`` gives one cent each at most, as #106
    and #110 spread them: the years they froze keep it."""
    cent = Decimal("0.01")
    exact_vats = [b * Decimal("0.21") * (_ONE - rate) for _r, b in items]
    rounded_vats = [v.quantize(cent) for v in exact_vats]
    diff_cents = int((total - sum(rounded_vats, _ZERO)) * 100)
    if diff_cents != 0:
        step = cent if diff_cents > 0 else -cent
        order = sorted(
            range(len(items)),
            key=lambda i: (
                (exact_vats[i] - rounded_vats[i], -i)
                if diff_cents > 0
                else (rounded_vats[i] - exact_vats[i], -i)
            ),
            reverse=True,
        )
        given = min(abs(diff_cents), len(items)) if capped else abs(diff_cents)
        for k in range(given):
            rounded_vats[order[k % len(items)]] += step
    return rounded_vats


def _reverse_charge_due(bases: Decimal, rate: Decimal) -> Decimal:
    """The unrecovered self-assessed VAT of ``bases``, rounded once."""
    cent = Decimal("0.01")
    due = (bases * Decimal("0.21")).quantize(cent)
    return due - (due * rate).quantize(cent)


def _instalment_shares(items: list, rate: Decimal, *, several_days: bool) -> list[Decimal]:
    """#110's shares of a line's instalments, in their (sorted) order: one spread when the
    line had them on one day, else each instalment what it adds to the rounded running
    total, which the instalments after it never change."""
    cent = Decimal("0.01")
    if not several_days:
        total = _reverse_charge_due(sum((b.quantize(cent) for _r, b in items), _ZERO), rate)
        return _spread_reverse_charge(items, rate, total, capped=True)
    shares: list[Decimal] = []
    running = done = _ZERO
    for _row, base in items:
        running += base.quantize(cent)
        target = _reverse_charge_due(running, rate)
        shares.append(target - done)
        done = target
    return shares


def _moment(text) -> datetime | None:
    """A time the books wrote (``YYYY-MM-DD HH:MM:SS`` in UTC, or ISO), or None."""
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text).replace(" ", "T"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _held_at(row, closed_at: str | None) -> bool:
    """Whether an instalment was in the books when a year was closed at ``closed_at``.

    Its ``made_at`` is when its allocation or entry, the later of the two, was written.
    Without either time it is taken as held.
    """
    made, closed = _moment(row["made_at"]), _moment(closed_at)
    return made is None or closed is None or made <= closed


def _unlinked_instalments(conn: Connection, documents: set[str]) -> dict[str, list[tuple]]:
    """Each allocation of ``documents`` that was unlinked, as the unlink's audit keeps it:
    when it was made, when it was unlinked, the movement's date
    (``matching.delete_allocation``). An unlink audited without them is left out."""
    if not documents:
        return {}
    marks = ",".join("?" * len(documents))
    try:
        rows = conn.execute(
            "SELECT created_at, changes FROM audit_log WHERE action = 'allocation_delete' "
            f"AND entity_type = 'document' AND entity_id IN ({marks})",
            sorted(documents),
        ).fetchall()
    except OperationalError:  # a hand-built schema keeps no audit
        return {}
    unlinked: dict[str, list[tuple]] = {}
    for row in rows:
        old = json.loads(row["changes"] or "{}")["allocation"]["old"]
        made, gone = _moment(old.get("created_at")), _moment(row["created_at"])
        if made and gone and old.get("tx_date"):
            unlinked.setdefault(str(old["document_id"]), []).append((made, gone, old["tx_date"]))
    return unlinked


def _reverse_charge_shares(
    items: list,
    rate: Decimal,
    frozen: dict[int, tuple[str, str | None]] | None = None,
    year_of=None,
    unlinked: dict[str, list[tuple]] | None = None,
) -> list[Decimal]:
    """The unrecovered self-assessed VAT of a VAT line's instalments, in ``items`` order.

    One rounding decision for the line, taken day by day: each day, in order, takes
    what it adds to the rounded total of the days up to it, and spreads that over its
    own instalments (:func:`_spread_reverse_charge`). A line paid on one day is rounded
    once, as it always was. Instalments paid on different days, a reverse charge dated
    before the books counted on each payment's date, then read the same shares in
    every report window, they add up to the line's single rounding, and a later day
    never changes an earlier one, down to each instalment's account, which a closed
    year may hold. Sorts ``items`` in place: the input order can differ between a full
    scan and a selected entry.

    ``frozen`` maps a year a release before this one closed to its rounding and its
    close (``year_close.vat_reverse_charge_rounding``); ``year_of`` dates an instalment.
    Such a year keeps what it froze. ``"year"``, #106's, rounded the year's instalments
    on their own. ``"instalment"``, #110's, rounded the line instalment by instalment
    when it had instalments on several days at the close, else in one spread: its own
    and the earlier ones, a later one already in the books, or one unlinked since that
    stood then (``unlinked``: :func:`_unlinked_instalments`). The days after take what
    they add to the line's rounded total after what those years hold.
    """
    items.sort(
        key=lambda item: (item[0]["recognition_date"], item[0]["entry_id"], item[0]["line_id"])
    )
    cent = Decimal("0.01")
    shares: list[Decimal | None] = [None] * len(items)
    if frozen:
        years = [year_of(r["recognition_date"]) for r, _b in items]
        for year, (rounding, closed_at) in frozen.items():
            mine = [i for i, y in enumerate(years) if y == year]
            if not mine:
                continue
            if rounding == "year":
                part = [items[i] for i in mine]
                total = _reverse_charge_due(sum((b.quantize(cent) for _r, b in part), _ZERO), rate)
                kept = _spread_reverse_charge(part, rate, total, capped=True)
            else:
                days = {
                    items[i][0]["recognition_date"]
                    for i, y in enumerate(years)
                    if y <= year or _held_at(items[i][0], closed_at)
                }
                closed = _moment(closed_at)
                days |= {
                    day
                    for made, gone, day in (unlinked or {}).get(items[0][0]["document_id"], ())
                    if closed is not None and made <= closed < gone
                }
                upto = [i for i, y in enumerate(years) if y <= year]
                every = _instalment_shares(
                    [items[i] for i in upto], rate, several_days=len(days) > 1
                )
                kept = [every[upto.index(i)] for i in mine]
            for i, share in zip(mine, kept, strict=True):
                shares[i] = share
    running = _ZERO
    start = 0
    while start < len(items):
        day = items[start][0]["recognition_date"]
        end = start + 1
        while end < len(items) and items[end][0]["recognition_date"] == day:
            end += 1
        running += sum((b.quantize(cent) for _r, b in items[start:end]), _ZERO)
        todo = [i for i in range(start, end) if shares[i] is None]
        if todo:
            given = sum((share for share in shares[:end] if share is not None), _ZERO)
            spread = _spread_reverse_charge(
                [items[i] for i in todo], rate, _reverse_charge_due(running, rate) - given
            )
            for i, share in zip(todo, spread, strict=True):
                shares[i] = share
        start = end
    return shares


def _vat_expansion_atoms(
    conn: Connection,
    from_date: str | None,
    to_date: str | None,
    exclude_ouv: bool,
    entry_ids: list[int] | None,
    *,
    policy=None,
) -> list[VatExpansionAtom]:
    from komptine.year_close import (
        current_snapshots,
        legacy_credit_note_years,
        vat_before_books_forms,
    )

    if policy is None:
        policy = load_company_vat_policy(conn)
    owner = policy.owner_account
    # One read of the snapshots answers both rules they keep an earlier form of.
    snapshots = current_snapshots(conn)
    closing = load_closing(conn)
    forms = vat_before_books_forms(snapshots)
    dated = {"closing": closing, "before_books_forms": forms}
    # The years a release before this one closed keep its reverse-charge rounding.
    frozen = {
        f["year"]: (f["rounding"], f["closed_at"])
        for f in forms
        if f["rounding"] in ("instalment", "year")
    }
    rows = _vat_expansion_rows(
        conn, from_date, to_date, exclude_ouv, entry_ids, owner_account=owner, **dated
    )
    if not rows:
        return []
    unlinked = (
        _unlinked_instalments(
            conn,
            {r["document_id"] for r in rows if r["vat_grid_code"] in AUTOLIQUIDATION_GRIDS},
        )
        if any(rounding == "instalment" for rounding, _closed in frozen.values())
        else {}
    )

    vat_overrides = load_vat_deductibility_overrides(conn, policy=policy)
    # Split entries apportion the document between their postings. The weights
    # for sibling payments are needed even in a view of one instalment.
    weights = _split_entry_document_weights(conn, entry_ids, owner_account=owner)
    selected = set(entry_ids or [])
    if selected and (not policy.always_deductible or vat_overrides):
        lines = {
            (row["dvl_id"], row["rule_date"])
            for row in rows
            if row["implied_entry"] is None
            and row["document_type"] in _PURCHASE_TYPES
            and row["vat_grid_code"] in AUTOLIQUIDATION_GRIDS
            and (
                not policy.deductible_on(row["rule_date"])
                or has_dated_vat_decision(row["account_code"], vat_overrides, row["rule_date"])
            )
        }
        # Use the same cent allocation as a full report even when the caller
        # requests a single entry or the invoice spans two rendering batches.
        for line_ids in _batched(sorted({line_id for line_id, _ in lines}), _ID_BATCH // 3):
            siblings = _vat_expansion_rows(
                conn,
                from_date,
                to_date,
                exclude_ouv,
                None,
                vat_line_ids=line_ids,
                owner_account=owner,
                **dated,
            )
            extra = [
                r
                for r in siblings
                if r["entry_id"] not in selected and (r["dvl_id"], r["rule_date"]) in lines
            ]
            for batch in _batched(sorted({r["entry_id"] for r in extra})):
                weights.update(_split_entry_document_weights(conn, batch, owner_account=owner))
            rows.extend(extra)

    # A reverse charge dated before the books is counted on each instalment's payment
    # date, so its instalments can fall in different report windows. Their rounding is
    # decided over all of them, whatever the window (below): the others are read too,
    # for that decision only.
    seen = {_atom_row_key(r) for r in rows}
    moved = sorted(
        {
            r["dvl_id"]
            for r in rows
            if r["implied_entry"] is None
            and r["recognition_date"] != r["rule_date"]
            and r["document_type"] in _PURCHASE_TYPES
            and r["vat_grid_code"] in AUTOLIQUIDATION_GRIDS
        }
    )
    context: set[tuple] = set()
    for line_ids in _batched(moved, _ID_BATCH // 3):
        others = [
            r
            for r in _vat_expansion_rows(
                conn,
                None,
                None,
                exclude_ouv,
                None,
                vat_line_ids=line_ids,
                owner_account=owner,
                **dated,
            )
            if _atom_row_key(r) not in seen
        ]
        for batch in _batched(sorted({r["entry_id"] for r in others})):
            weights.update(_split_entry_document_weights(conn, batch, owner_account=owner))
        context.update(_atom_row_key(r) for r in others)
        seen.update(_atom_row_key(r) for r in others)
        rows.extend(others)

    legacy_years = legacy_credit_note_years(conn, snapshots=snapshots)
    # Mixed credit notes (positive credited subtotals + negative charged subtotals)
    # on a gross split entry (lines on both sides, e.g. Dr 600 121.00 for goods and
    # Cr 416 150.00 for a returned deposit) attribute each subtotal strictly to the
    # matching side so VAT is extracted exclusively from the taxable goods leg.
    credit_doc_ids = {
        row["document_id"] for row in rows if row["document_type"] in _CREDIT_NOTE_TYPES
    }
    mixed_credits = _mixed_credit_info(conn, credit_doc_ids) if credit_doc_ids else {}
    mixed_split_cache: dict[
        tuple[int, str], tuple[str, dict[int, Decimal], dict[int, Decimal]]
    ] = {}
    if mixed_credits:
        mixed_entry_ids = sorted(
            {row["entry_id"] for row in rows if row["document_id"] in mixed_credits}
        )
        signed_lines: dict[int, list[tuple[int, str, bool, Decimal]]] = {}
        for batch in _batched(mixed_entry_ids):
            marks = ",".join("?" * len(batch))
            signed_lines.update(
                _read_signed_expandable_lines(
                    conn, f"entry_id IN ({marks})", batch, owner_account=owner
                )
            )
        for row in rows:
            doc_id = row["document_id"]
            if doc_id not in mixed_credits:
                continue
            key = (row["entry_id"], doc_id)
            if key not in mixed_split_cache:
                mixed_split_cache[key] = _classify_mixed_credit_entry(
                    signed_lines.get(row["entry_id"], []), doc_id, mixed_credits[doc_id]
                )

    atoms: list[VatExpansionAtom] = []
    # A VAT line's instalments share one rounding decision. Implied movements
    # and links recognised on a different day have independent VAT amounts.
    rc_groups: dict[tuple[int, str, int | None, Decimal], list[tuple[Row, Decimal]]] = {}
    for row in rows:
        acct = row["account_code"]
        doc_abs = abs(Decimal(str(row["amount_incl_vat"])))
        alloc_abs = abs(Decimal(str(row["allocated_amount"])))
        proportion = alloc_abs / doc_abs if doc_abs else Decimal("1")
        raw_vat = Decimal(str(row["vat_amount"]))
        raw_base_val = Decimal(str(row["base_amount"]))
        legacy = bool(legacy_years) and closing.year_of(row["recognition_date"]) in legacy_years
        mixed_split = mixed_split_cache.get((row["entry_id"], row["document_id"]))
        if not legacy and mixed_split is not None and mixed_split[0] == "gross_split":
            _, pos_w, neg_w = mixed_split
            if raw_vat < _ZERO or raw_base_val < _ZERO:
                weight = neg_w.get(row["line_id"], _ZERO)
                # On the charge side (e.g. Dr 600 121.00), extracting the charged
                # goods' VAT reduces the debit line and debits 411: positive sign.
                signed_vat = -raw_vat
                signed_base = -raw_base_val
            else:
                weight = pos_w.get(row["line_id"], _ZERO)
                signed_vat = raw_vat
                signed_base = raw_base_val
        else:
            weight = weights.get((row["line_id"], row["document_id"]), _ONE)
            signed_vat = raw_vat
            signed_base = raw_base_val
        if weight == _ZERO:
            continue
        is_purchase = row["document_type"] in _PURCHASE_TYPES
        # The rules read the document's own date, even where its VAT is counted on
        # the entry's (a document dated before the books, :func:`vat_books_start`).
        company_deductible = policy.deductible_on(row["rule_date"])

        deductibility = (
            resolve_vat_deductibility(
                acct,
                vat_overrides,
                on_date=row["rule_date"],
                company_deductible=company_deductible,
            )
            if is_purchase
            else Decimal("1")
        )
        # A reverse charge carries no supplier VAT. The unrecovered part of the
        # self-assessment increases cost and the net 451 liability (art. 51 §2
        # CTVA, art. 3:14 AR/CSA). Preserve pre-decision periods as booked.
        if (
            is_purchase
            and row["vat_grid_code"] in AUTOLIQUIDATION_GRIDS
            and deductibility < _ONE
            and (
                not company_deductible
                or has_dated_vat_decision(acct, vat_overrides, row["rule_date"])
            )
        ):
            raw_base = signed_base * proportion * weight
            key = (row["dvl_id"], row["rule_date"], row["implied_entry"], deductibility)
            rc_groups.setdefault(key, []).append((row, raw_base))
            continue
        if context and _atom_row_key(row) in context:
            continue  # read for a reverse charge's rounding only

        vat = (signed_vat * proportion * weight).quantize(Decimal("0.01"))
        deductible_vat = (vat * deductibility).quantize(Decimal("0.01"))

        if deductible_vat == Decimal("0"):
            continue

        # Money is TEXT on disk. A debit stored as "0.00" compares greater
        # than "0" as text. Only old snapshots retain that historical test.
        debit = Decimal(row["debit"])
        is_debit = row["debit"] > "0" if legacy else debit > _ZERO
        atoms.append(
            VatExpansionAtom(
                line_id=row["line_id"],
                entry_id=row["entry_id"],
                entry_date=row["entry_date"],
                account_code=acct,
                document_id=row["document_id"],
                deductible_vat=deductible_vat,
                is_debit=is_debit,
                is_pnl=row["account_type"] in ("expense", "income"),
                recognition_date=row["recognition_date"],
                vat_rate=str(row["vat_rate"]),
                vat_account=VAT_INPUT_ACCOUNT if is_purchase else VAT_OUTPUT_ACCOUNT,
                line_gross=debit if is_debit else Decimal(row["credit"]),
                legacy_credit=legacy,
            )
        )

    for (_line, _day, _implied, rate), items in rc_groups.items():
        rounded_vats = _reverse_charge_shares(items, rate, frozen, closing.year_of, unlinked)
        for (row, _raw_base), rc_vat_due in zip(items, rounded_vats, strict=True):
            if rc_vat_due == _ZERO or (selected and row["entry_id"] not in selected):
                continue
            if context and _atom_row_key(row) in context:
                continue
            debit = Decimal(row["debit"])
            is_debit = debit > _ZERO
            atoms.append(
                VatExpansionAtom(
                    line_id=row["line_id"],
                    entry_id=row["entry_id"],
                    entry_date=row["entry_date"],
                    account_code=row["account_code"],
                    document_id=row["document_id"],
                    deductible_vat=-rc_vat_due,
                    is_debit=is_debit,
                    is_pnl=row["account_type"] in ("expense", "income"),
                    recognition_date=row["recognition_date"],
                    vat_rate="0.21",
                    vat_account=VAT_OUTPUT_ACCOUNT,
                    line_gross=debit if is_debit else Decimal(row["credit"]),
                )
            )
    # The fixed-asset register's recoverable_vat_override governs its own
    # booking lines (see _register_override_lines): the stated figure replaces
    # the computed netting — 0 drops the line's atoms entirely, a positive
    # figure scales them down to it (never up: an override cannot create VAT
    # the documents do not carry).
    override_lines = _register_override_lines(conn, entry_ids)
    if override_lines:
        computed: dict[tuple[int, str], Decimal] = {}
        for atom in atoms:
            if atom.vat_account != VAT_INPUT_ACCOUNT:
                continue
            key = (atom.entry_id, atom.account_code)
            if key in override_lines:
                computed[key] = computed.get(key, Decimal("0")) + abs(atom.deductible_vat)
        kept: list[VatExpansionAtom] = []
        for atom in atoms:
            key = (atom.entry_id, atom.account_code)
            target = override_lines.get(key) if atom.vat_account == VAT_INPUT_ACCOUNT else None
            if target is None:
                kept.append(atom)
                continue
            if target == Decimal("0"):
                continue
            factor = min(Decimal("1"), target / computed[key])
            scaled = (atom.deductible_vat * factor).quantize(Decimal("0.01"))
            if scaled != Decimal("0"):
                kept.append(replace(atom, deductible_vat=scaled))
        atoms = kept
    return atoms


def vat_expansion_adjustments(
    conn: Connection,
    from_date: str | None = None,
    to_date: str | None = None,
    exclude_ouv: bool = True,
) -> tuple[
    dict[str, tuple[Decimal, Decimal]],
    Decimal,
    Decimal,
    Decimal,
    Decimal,
]:
    """Compute per-account VAT adjustments for aggregate reports.

    Returns ``(adjustments, d411, c411, pnl_d411, pnl_c411)`` where:

    - ``adjustments``: maps account_code → (debit_reduction, credit_reduction)
    - ``d411/c411``: total debit/credit to add to 411 (all VAT — both
      purchases and sales — consolidated into a single account)
    - ``pnl_d411/pnl_c411``: same but only from expense/income accounts —
      use these for P&L net-result corrections

    The reductions should be subtracted from the raw journal line totals.
    The 411 amounts should be added as the derived VAT balance. At
    presentation time the net is shown as 411 (asset) or flipped to 451
    (liability) depending on sign.

    A per-account aggregation of :func:`vat_expansion_atoms` — the ledger
    consumes the same atoms, so the two views cannot drift.
    """
    adjustments: dict[str, list[Decimal]] = {}
    d411 = Decimal("0")
    c411 = Decimal("0")
    pnl_d411 = Decimal("0")
    pnl_c411 = Decimal("0")

    by_line: dict[tuple[int, str, bool, Decimal, bool], Decimal] = {}
    for atom in vat_expansion_atoms(conn, from_date, to_date, exclude_ouv):
        in_window = (from_date is None or atom.entry_date >= from_date) and (
            to_date is None or atom.entry_date <= to_date
        )
        line_key = (
            atom.line_id,
            atom.account_code,
            atom.is_debit,
            atom.line_gross,
            in_window and not atom.legacy_credit,
        )
        by_line[line_key] = by_line.get(line_key, _ZERO) + atom.deductible_vat
        debit, credit = atom.vat_columns
        d411 += debit
        c411 += credit
        if atom.is_pnl:
            pnl_d411 += debit
            pnl_c411 += credit

    for (_line_id, acct, is_debit, line_gross, in_window), total_vat in by_line.items():
        if acct not in adjustments:
            adjustments[acct] = [Decimal("0"), Decimal("0")]
        d_red, c_red = vat_line_delta(line_gross, is_debit, total_vat, in_window=in_window)
        adjustments[acct][0] += d_red
        adjustments[acct][1] += c_red

    adj_tuples = {k: (v[0], v[1]) for k, v in adjustments.items()}
    return adj_tuples, d411, c411, pnl_d411, pnl_c411
