"""Invoices open at a closing date, and the payments that settle them.

komptine counts an invoice once it is linked to a payment (``allocations``) or to an
entry (``entry_document_links``): its books follow the payments. An invoice of the year
that is not paid on 31 December belongs to the year all the same. :func:`book_unpaid`
books it at the closing date on its trade account (``400`` customers, ``440``
suppliers), linked to its document, so that the year's result and VAT hold it.

From then on the invoice is an *open item*: the payment that comes later settles it
(:func:`settle`), booked on the same trade account and recorded in
``open_item_settlements`` — never on the result a second time. An invoice whose later
payment was already matched and booked when the year is closed is converted: the match
is replaced by the closing entry and the settlement, in one transaction.

Nothing here derives a new figure: the closing entry is an ordinary two-line gross
entry, and its VAT is expanded at read time from the document link like any other
(``journal.vat_expansion_atoms``). See ``design/year-end.md``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from komptine.db import Connection
from komptine.exceptions import ValidationError

RECEIVABLE = "400"
PAYABLE = "440"
_CENT = Decimal("0.01")
_ZERO = Decimal("0")

#: document type -> (its trade account, the side an invoice of that type puts on it)
_SIDES = {
    "sale_invoice": (RECEIVABLE, "debit"),
    "credit_note_sale_reversal": (RECEIVABLE, "credit"),
    "purchase_invoice": (PAYABLE, "credit"),
    "credit_note_purchase_reversal": (PAYABLE, "debit"),
}
_SALE_TYPES = ("sale_invoice", "credit_note_sale_reversal")
_INCOMING_TYPES = ("sale_invoice", "credit_note_purchase_reversal")
DOCUMENT_TYPES = tuple(_SIDES)

#: An entry that is not a bank movement, linked to a document, with a line on the trade
#: account of that document's side (409, the write-down contra, is not one): the entry
#: that booked the invoice while it was unpaid.
_ACCRUAL_FROM = (
    "SELECT edl.document_id, edl.entry_id, edl.allocated_amount, je.entry_date, "
    "jel.account_code "
    "FROM entry_document_links edl "
    "JOIN journal_entries je ON je.id = edl.entry_id AND je.bank_transaction_id IS NULL "
    "JOIN documents d ON d.id = edl.document_id "
    "JOIN journal_entry_lines jel ON jel.id = ("
    "  SELECT MIN(t.id) FROM journal_entry_lines t WHERE t.entry_id = je.id AND ("
    "    (d.document_type IN ('sale_invoice', 'credit_note_sale_reversal') "
    "     AND t.account_code LIKE '40%' AND t.account_code NOT LIKE '409%') "
    "    OR (d.document_type IN ('purchase_invoice', 'credit_note_purchase_reversal') "
    "     AND t.account_code LIKE '44%')))"
)

#: The open items are those of the documents that count: a voided one, or one marked
#: as no invoice, is none (:func:`booked_unpaid_hold` keeps a booked one from
#: becoming either).
_ACCRUAL_SQL = _ACCRUAL_FROM + " WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0"

_LIVE = "d.is_void = 0 AND d.not_invoice_or_assimilated = 0 AND d.duplicate_of IS NULL"


def _money(value) -> Decimal:
    return Decimal(str(value or "0"))


@dataclass(frozen=True)
class OpenItem:
    """One invoice booked on a trade account while unpaid, and what has settled it since."""

    document_id: str
    document_type: str
    document_number: str
    document_date: str
    due_date: str | None
    entity_id: int | None
    counterparty: str
    structured_comm: str | None
    #: The trade account the invoice sits on: where its payment is booked.
    account_code: str
    booked: Decimal
    settled: Decimal
    booked_on: str
    entry_ids: tuple[int, ...]

    @property
    def open(self) -> Decimal:
        return (self.booked - self.settled).quantize(_CENT)

    @property
    def receivable(self) -> bool:
        return self.document_type in _SALE_TYPES


def open_items(
    conn: Connection, *, at: str | None = None, include_settled: bool = False
) -> list[OpenItem]:
    """The invoices booked on a trade account while unpaid, oldest first.

    ``at`` (an ISO date) gives the position at that day: closing entries dated after
    it and settlements made after it are left out. Without ``include_settled`` only
    the invoices with an amount still open are returned.
    """
    booked: dict[str, Decimal] = defaultdict(Decimal)
    accounts: dict[str, str] = {}
    entries: dict[str, list[int]] = defaultdict(list)
    booked_on: dict[str, str] = {}
    for r in conn.execute(_ACCRUAL_SQL).fetchall():
        if at is not None and r["entry_date"] > at:
            continue
        doc = r["document_id"]
        booked[doc] += _money(r["allocated_amount"])
        accounts.setdefault(doc, r["account_code"])
        entries[doc].append(r["entry_id"])
        booked_on[doc] = min(booked_on.get(doc, r["entry_date"]), r["entry_date"])
    if not booked:
        return []

    settled: dict[str, Decimal] = defaultdict(Decimal)
    for r in conn.execute(
        "SELECT document_id, amount, settled_on FROM open_item_settlements"
    ).fetchall():
        if at is None or r["settled_on"] <= at:
            settled[r["document_id"]] += _money(r["amount"])

    ids = sorted(booked)
    marks = ",".join("?" * len(ids))
    items = []
    for d in conn.execute(
        "SELECT d.id, d.document_type, d.document_number, d.document_date, d.due_date, "
        "d.entity_id, d.supplier_or_customer, d.structured_comm, e.name AS entity_name "
        "FROM documents d LEFT JOIN entities e ON e.id = d.entity_id "
        f"WHERE d.id IN ({marks})",
        ids,
    ).fetchall():
        item = OpenItem(
            document_id=d["id"],
            document_type=d["document_type"],
            document_number=d["document_number"],
            document_date=d["document_date"],
            due_date=d["due_date"],
            entity_id=d["entity_id"],
            counterparty=d["entity_name"] or d["supplier_or_customer"],
            structured_comm=d["structured_comm"],
            account_code=accounts[d["id"]],
            booked=booked[d["id"]].quantize(_CENT),
            settled=settled[d["id"]].quantize(_CENT),
            booked_on=booked_on[d["id"]],
            entry_ids=tuple(entries[d["id"]]),
        )
        if include_settled or item.open > _ZERO:
            items.append(item)
    return sorted(items, key=lambda i: (i.document_date, i.document_number, i.document_id))


def open_item(conn: Connection, document_id: str) -> OpenItem | None:
    """The open item of one document, settled or not; None when it was never booked unpaid."""
    for item in open_items(conn, include_settled=True):
        if item.document_id == document_id:
            return item
    return None


def booked_unpaid_hold(conn: Connection, document_id: str) -> str | None:
    """Why ``document_id`` cannot be voided or marked as no invoice now, if it cannot.

    A closing entry holds it on a trade account, payments settle it, a write-down
    rests on it: taking the document away would leave each of them without its
    invoice. The message lists what to undo first, in order.
    """
    entries = sorted(
        {
            r["entry_id"]
            for r in conn.execute(
                _ACCRUAL_FROM + " WHERE edl.document_id = ?", (document_id,)
            ).fetchall()
        }
    )
    settlements = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM open_item_settlements WHERE document_id = ? ORDER BY id",
            (document_id,),
        ).fetchall()
    ]
    decided = [
        r["year"]
        for r in conn.execute(
            "SELECT year FROM receivable_write_downs WHERE document_id = ? ORDER BY year DESC",
            (document_id,),
        ).fetchall()
    ]
    if not (entries or settlements or decided):
        return None
    steps = []
    if decided:
        years = ", ".join(str(y) for y in decided)
        steps.append(
            f"withdraw its write-down decision of {years} (komptine year-end clear --year"
            f" <year> --write-down {document_id}, the latest year first)"
        )
    if settlements:
        ids = ", ".join(str(s) for s in settlements)
        steps.append(f"remove its settlement {ids} (komptine year-end unsettle <id>)")
    if entries:
        ids = ", ".join(str(e) for e in entries)
        steps.append(f"delete its closing entry {ids} (komptine journal delete <entry>)")
    return f"Document {document_id} is booked unpaid. First " + "; then ".join(steps)


# ---------------------------------------------------------------------------
# What is unpaid at a closing date
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LaterPayment:
    """A payment made after the closing date and already matched to the invoice."""

    allocation_id: int
    bank_transaction_id: int
    tx_date: str
    amount: Decimal


@dataclass(frozen=True)
class UnpaidDocument:
    """One invoice of the exercise not paid at its closing date and not yet booked in it."""

    document_id: str
    document_type: str
    document_number: str
    document_date: str
    counterparty: str
    gross: Decimal
    #: The part unpaid at the closing date that no closing entry holds yet.
    unpaid: Decimal
    trade_account: str
    #: The other side of the closing entry (a result account, or an asset one), and
    #: where it comes from: "given", "payment" (where its later payment was booked) or
    #: "rule" (the counterparty's rule).
    account_code: str | None
    account_source: str
    later_payments: tuple[LaterPayment, ...] = ()
    #: Why komptine does not book this one itself; None when it can.
    blocker: str | None = None
    #: A bank movement of the same counterparty and amount, dated between the invoice
    #: and the closing date and matched to no document: the invoice may be paid. It
    #: is booked as unpaid only when the caller names it.
    possible_payment: int | None = None


def closing_span(conn: Connection, year: int) -> tuple[str, str]:
    """The first day and the closing date of the exercise that ends in ``year``."""
    from komptine.biztax import exercise_for_year

    exercise = exercise_for_year(conn, year)
    if exercise[-1] != year:
        raise ValidationError(
            f"{year} is a stub year of the exercise {exercise[0]}–{exercise[-1]}: its closing"
            f" date is 31 December {exercise[-1]}"
        )
    return f"{exercise[0]}-01-01", f"{year}-12-31"


def _booked_account(conn: Connection, bank_tx_id: int) -> str | None:
    """The account a bank movement is booked on (its entry's line off the bank), if booked."""
    row = conn.execute(
        "SELECT jel.account_code FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE je.bank_transaction_id = ? AND jel.account_code NOT LIKE '55%' "
        "ORDER BY jel.id LIMIT 1",
        (bank_tx_id,),
    ).fetchone()
    return row["account_code"] if row else None


def _payment_blocker(conn: Connection, bank_tx_id: int, convertible: set[str]) -> str | None:
    """Why the later payment ``bank_tx_id`` cannot be turned into a settlement."""
    from komptine.matching import _entry_protected_reason
    from komptine.year_close import year_lock

    tx = conn.execute(
        "SELECT tx_date, account_locked FROM bank_transactions WHERE id = ?", (bank_tx_id,)
    ).fetchone()
    lock = year_lock(conn, int(tx["tx_date"][:4]))
    if lock:
        return f"its payment (movement {bank_tx_id}) is in {lock} year {tx['tx_date'][:4]}"
    if tx["account_locked"]:
        return f"its payment (movement {bank_tx_id}) is locked on its account"
    protected = _entry_protected_reason(conn, bank_tx_id)
    if protected:
        return f"the entry of its payment (movement {bank_tx_id}) is {protected}"
    if conn.execute(
        "SELECT 1 FROM fixed_assets WHERE bank_transaction_id = ? AND is_void = 0", (bank_tx_id,)
    ).fetchone():
        return (
            f"its payment (movement {bank_tx_id}) carries a fixed asset of the register:"
            " book the invoice by hand"
        )
    others = [
        r["document_id"]
        for r in conn.execute(
            "SELECT document_id FROM allocations WHERE bank_transaction_id = ?", (bank_tx_id,)
        ).fetchall()
        if r["document_id"] not in convertible
    ]
    if others:
        return (
            f"its payment (movement {bank_tx_id}) also pays {len(others)} other document(s):"
            " book the invoice by hand"
        )
    return None


def unpaid_at_closing(
    conn: Connection, year: int, *, accounts: dict[str, str] | None = None
) -> list[UnpaidDocument]:
    """The invoices of the exercise ending in ``year`` unpaid at its closing date.

    An invoice or credit note dated in the exercise counts for what no payment made
    by the closing date and no entry covers. A payment made after the closing date
    does not pay it at that date, even when it is already matched: those are listed
    in ``later_payments`` and :func:`book_unpaid` turns them into settlements.
    ``accounts`` maps a document id to the account its closing entry takes, where
    komptine finds none itself or the caller knows better.
    """
    from komptine.accounts import is_appropriation_account
    from komptine.matching import _sign_compatible, get_rule_for_entity

    accounts = accounts or {}
    start, closing = closing_span(conn, year)
    marks = ",".join("?" * len(DOCUMENT_TYPES))
    docs = conn.execute(
        "SELECT d.id, d.document_type, d.document_number, d.document_date, d.amount_incl_vat, "
        "d.currency, d.entity_id, d.supplier_or_customer, e.name AS entity_name "
        "FROM documents d LEFT JOIN entities e ON e.id = d.entity_id "
        f"WHERE {_LIVE} AND d.document_type IN ({marks}) "
        "AND d.document_date >= ? AND d.document_date <= ? "
        "ORDER BY d.document_date, d.document_number, d.id",
        (*DOCUMENT_TYPES, start, closing),
    ).fetchall()
    if not docs:
        return []
    in_span = (
        f"SELECT d.id FROM documents d WHERE {_LIVE} "
        "AND d.document_date >= ? AND d.document_date <= ?"
    )
    paid: dict[str, Decimal] = defaultdict(Decimal)
    later: dict[str, list[LaterPayment]] = defaultdict(list)
    for a in conn.execute(
        "SELECT a.id, a.document_id, a.bank_transaction_id, a.allocated_amount, bt.tx_date "
        "FROM allocations a JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        f"WHERE a.document_id IN ({in_span}) ORDER BY bt.tx_date, a.id",
        (start, closing),
    ).fetchall():
        amount = _money(a["allocated_amount"])
        if a["tx_date"] <= closing:
            paid[a["document_id"]] += amount
        else:
            later[a["document_id"]].append(
                LaterPayment(a["id"], a["bank_transaction_id"], a["tx_date"], amount)
            )
    for link in conn.execute(
        f"SELECT document_id, allocated_amount FROM entry_document_links "
        f"WHERE document_id IN ({in_span})",
        (start, closing),
    ).fetchall():
        paid[link["document_id"]] += _money(link["allocated_amount"])  # an entry holds it

    pending = [d for d in docs if abs(_money(d["amount_incl_vat"])) - paid[d["id"]] >= _CENT]
    loose: dict[int, list] = defaultdict(list)
    for tx in conn.execute(
        "SELECT bt.id, bt.entity_id, bt.tx_date, bt.amount FROM bank_transactions bt "
        "WHERE bt.entity_id IS NOT NULL AND bt.tx_date >= ? AND bt.tx_date <= ? "
        "AND NOT EXISTS (SELECT 1 FROM allocations a WHERE a.bank_transaction_id = bt.id) "
        "AND NOT EXISTS (SELECT 1 FROM open_item_settlements s "
        "                WHERE s.bank_transaction_id = bt.id) "
        "ORDER BY bt.tx_date, bt.id",
        (start, closing),
    ).fetchall():
        loose[tx["entity_id"]].append(tx)
    convertible = {d["id"] for d in pending if d["currency"] == "EUR"}
    known = {r["code"] for r in conn.execute("SELECT code FROM accounts").fetchall()}
    found = []
    for d in pending:
        gross = abs(_money(d["amount_incl_vat"]))
        trade = _SIDES[d["document_type"]][0]
        payments = tuple(later[d["id"]])
        account, source, blocker = accounts.get(d["id"]), "given", None
        if account is None:
            for payment in payments:
                booked = _booked_account(conn, payment.bank_transaction_id)
                if booked and not booked.startswith(("40", "44")):
                    account, source = booked, "payment"
                    break
        if account is None and d["entity_id"] is not None:
            rule = get_rule_for_entity(conn, d["entity_id"])
            if rule is not None:
                # The sign of the payment the document calls for: money in for a sale.
                incoming = d["document_type"] in _INCOMING_TYPES
                account, source = rule.resolve(Decimal("1" if incoming else "-1")), "rule"
        if d["currency"] != "EUR":
            blocker = (
                f"in {d['currency']}: a non-EUR amount is valued from the position register,"
                " book it by hand"
            )
        elif account is None:
            blocker = "no account: its counterparty has no rule, give one (--account)"
        elif account not in known:
            blocker = f"account {account} is not in the chart"
        elif account[0] not in "67":
            # The VAT of an entry linked to its document is read on result accounts only.
            blocker = (
                f"account {account} is not a result account (class 6 or 7): an unpaid invoice"
                " for a fixed asset or a balance-sheet account is booked by hand"
            )
        elif is_appropriation_account(account):
            blocker = (
                f"account {account} appropriates the result (classes 69 and 79): no invoice"
                " is booked there, give the charge or income account it is for"
            )
        else:
            for payment in payments:
                blocker = _payment_blocker(conn, payment.bank_transaction_id, convertible)
                if blocker:
                    break
        found.append(
            UnpaidDocument(
                document_id=d["id"],
                document_type=d["document_type"],
                document_number=d["document_number"],
                document_date=d["document_date"],
                counterparty=d["entity_name"] or d["supplier_or_customer"],
                gross=gross,
                unpaid=(gross - paid[d["id"]]).quantize(_CENT),
                trade_account=trade,
                account_code=account,
                account_source=source if account else "",
                later_payments=payments,
                blocker=blocker,
                possible_payment=next(
                    (
                        tx["id"]
                        for tx in loose.get(d["entity_id"], ())
                        if tx["tx_date"] >= d["document_date"]
                        and abs(_money(tx["amount"])) == (gross - paid[d["id"]]).quantize(_CENT)
                        and _sign_compatible(_money(tx["amount"]), d["document_type"])
                    ),
                    None,
                ),
            )
        )
    return found


@dataclass
class BookUnpaidResult:
    """What :func:`book_unpaid` did, and what it left to the human."""

    year: int
    closing: str
    booked: list[tuple[UnpaidDocument, int]] = field(default_factory=list)
    settled: list[tuple[int, str, Decimal]] = field(default_factory=list)
    left: list[UnpaidDocument] = field(default_factory=list)


def _with_their_payments_whole(
    conn: Connection, ready: list[UnpaidDocument], left: list[UnpaidDocument]
) -> list[UnpaidDocument]:
    """The invoices of ``ready`` whose later payments pay nothing outside this run.

    A payment turned into a settlement leaves every match it has: one that also pays
    an invoice left aside (not named, or blocked) cannot be converted for the other
    alone. And its entry sits on one trade account: one that pays a receivable and a
    payable cannot settle both. Such an invoice moves to ``left`` with the reason —
    and so do the ones it was to be booked with, until the set is closed.
    """
    while True:
        booked_now = {doc.document_id for doc in ready}
        sides: dict[int, set[str]] = defaultdict(set)
        for doc in ready:
            for payment in doc.later_payments:
                sides[payment.bank_transaction_id].add(doc.trade_account)
        stuck: dict[str, str] = {}
        for doc in ready:
            for payment in doc.later_payments:
                others = [
                    r["document_id"]
                    for r in conn.execute(
                        "SELECT document_id FROM allocations WHERE bank_transaction_id = ?",
                        (payment.bank_transaction_id,),
                    ).fetchall()
                    if r["document_id"] not in booked_now
                ]
                if others:
                    stuck[doc.document_id] = (
                        f"its payment (movement {payment.bank_transaction_id}) also pays"
                        f" {len(others)} invoice(s) not booked in this run: book them"
                        " together, or this one by hand"
                    )
                    break
                if len(sides[payment.bank_transaction_id]) > 1:
                    accounts = " and ".join(sorted(sides[payment.bank_transaction_id]))
                    stuck[doc.document_id] = (
                        f"its payment (movement {payment.bank_transaction_id}) pays invoices"
                        f" on {accounts}, and a movement is booked on one account: book these"
                        " by hand"
                    )
                    break
        if not stuck:
            return ready
        left.extend(
            replace(doc, blocker=stuck[doc.document_id])
            for doc in ready
            if doc.document_id in stuck
        )
        ready = [doc for doc in ready if doc.document_id not in stuck]


def _closing_lines(document_type: str, account: str, amount: Decimal, name: str):
    from komptine.journal import JournalEntryLine

    trade, side = _SIDES[document_type]
    if side == "debit":
        return [
            JournalEntryLine(trade, amount, _ZERO, name),
            JournalEntryLine(account, _ZERO, amount, name),
        ]
    return [
        JournalEntryLine(account, amount, _ZERO, name),
        JournalEntryLine(trade, _ZERO, amount, name),
    ]


def book_unpaid(
    conn: Connection,
    year: int,
    *,
    username: str,
    accounts: dict[str, str] | None = None,
    documents: list[str] | None = None,
    dry_run: bool = False,
) -> BookUnpaidResult:
    """Book the invoices unpaid at the closing date of ``year``, each on its trade account.

    One entry per invoice, dated the closing date, for the unpaid gross amount: the
    trade account against the account the invoice is for, linked to the document with
    its own date as VAT date. A payment made after the closing date and already
    matched is unlinked (audited) and recorded as the settlement of the open item, its
    entry moved to the trade account. All of it in one transaction, committed here.

    ``documents`` restricts the run to those ids. An invoice komptine cannot book
    itself is returned in ``left`` with the reason, never guessed — and so is one
    that a bank movement of the year may have paid (same counterparty, same amount,
    matched to nothing): match that movement, or name the invoice in ``documents``
    to state it is unpaid. Running it again books only what is still unbooked.
    """
    from komptine.audit import log_audit
    from komptine.journal import create_journal_entry, detect_journal_code
    from komptine.matching import delete_allocation
    from komptine.year_close import check_year_closed

    who = (username or "").strip()
    if not who:
        raise ValidationError("booking the unpaid invoices requires a username (audited)")
    start, closing = closing_span(conn, year)
    for calendar_year in range(int(start[:4]), year + 1):
        check_year_closed(conn, calendar_year)

    result = BookUnpaidResult(year=year, closing=closing)
    ready = []
    for doc in unpaid_at_closing(conn, year, accounts=accounts):
        if documents is not None and doc.document_id not in documents:
            continue
        looks_paid = doc.possible_payment is not None and documents is None
        (result.left if doc.blocker or looks_paid else ready).append(doc)
    ready = _with_their_payments_whole(conn, ready, result.left)
    if dry_run or not ready:
        result.booked = [(doc, 0) for doc in ready] if dry_run else []
        return result

    reason = f"invoice unpaid on {closing}: booked at that date, its payment settles it"
    try:
        for doc in ready:
            for payment in doc.later_payments:
                delete_allocation(
                    conn, payment.allocation_id, username=who, reason=reason, commit=False
                )
        for doc in ready:
            lines = _closing_lines(
                doc.document_type, doc.account_code, doc.unpaid, doc.counterparty
            )
            entry_id = create_journal_entry(
                conn,
                date=closing,
                journal_code=detect_journal_code(lines),
                description=f"Unpaid on {closing}: {doc.document_number} {doc.counterparty}",
                lines=lines,
            )
            conn.execute(
                "INSERT INTO entry_document_links "
                "(entry_id, document_id, allocated_amount, vat_date) VALUES (?, ?, ?, ?)",
                (entry_id, doc.document_id, str(doc.unpaid), doc.document_date),
            )
            log_audit(
                conn,
                who,
                "book_unpaid",
                "document",
                doc.document_id,
                {
                    "entry_id": {"old": None, "new": entry_id},
                    "amount": {"old": None, "new": str(doc.unpaid)},
                    "account_code": {"old": None, "new": doc.account_code},
                    "closing": {"old": None, "new": closing},
                },
            )
            result.booked.append((doc, entry_id))
        for doc in ready:
            for payment in doc.later_payments:
                done = settle(
                    conn,
                    payment.bank_transaction_id,
                    doc.document_id,
                    username=who,
                    amount=payment.amount,
                    commit=False,
                )
                result.settled.append((payment.bank_transaction_id, doc.document_id, done.amount))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return result


# ---------------------------------------------------------------------------
# Settlements
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settlement:
    id: int
    document_id: str
    bank_transaction_id: int | None
    amount: Decimal
    settled_on: str
    account_code: str


def _settled_by(conn: Connection, bank_tx_id: int) -> Decimal:
    rows = conn.execute(
        "SELECT amount FROM open_item_settlements WHERE bank_transaction_id = ?", (bank_tx_id,)
    ).fetchall()
    return sum((_money(r["amount"]) for r in rows), _ZERO)


def settle(
    conn: Connection,
    bank_tx_id: int,
    document_id: str,
    *,
    username: str,
    amount: Decimal | None = None,
    commit: bool = True,
) -> Settlement:
    """Record that bank movement ``bank_tx_id`` pays the open item ``document_id``.

    The movement is booked on the open item's trade account: booked there if it has
    no entry yet, moved there if it was booked elsewhere (an entry something else
    relies on is refused). ``amount`` defaults to what the movement still has to
    give, capped at what the invoice still has open. Audited on the movement and on
    the document.

    Raises:
        ValidationError: no username, the document is not an open item or is fully
            settled, the movement runs the wrong way, is linked to a document, has
            nothing left, or sits in a closed year.
    """
    from komptine.audit import log_audit
    from komptine.journal import delete_journal_entry
    from komptine.matching import (
        _entry_protected_reason,
        _offset_total_for_tx,
        _sign_compatible,
        book_bank_transaction,
    )
    from komptine.year_close import check_year_closed_for_date

    who = (username or "").strip()
    if not who:
        raise ValidationError("settling an open item requires a username (audited)")
    item = open_item(conn, document_id)
    if item is None:
        raise ValidationError(
            f"Document {document_id} is not an open item: no closing entry booked it on a"
            " trade account"
        )
    if item.open < _CENT:
        raise ValidationError(f"Document {document_id} is already settled in full")
    tx = conn.execute(
        "SELECT id, tx_date, amount, currency, account_locked FROM bank_transactions WHERE id = ?",
        (bank_tx_id,),
    ).fetchone()
    if tx is None:
        raise ValidationError(f"Bank transaction {bank_tx_id} not found")
    tx_amount = _money(tx["amount"])
    if (tx["currency"] or "EUR") != "EUR":
        raise ValidationError(f"Bank transaction {bank_tx_id} is not in EUR: settle it by hand")
    if not _sign_compatible(tx_amount, item.document_type):
        way = "received" if tx_amount > 0 else "paid"
        raise ValidationError(
            f"Bank transaction {bank_tx_id} is money {way}: it cannot settle"
            f" {item.document_type} {item.document_number}"
        )
    check_year_closed_for_date(conn, tx["tx_date"])
    linked = conn.execute(
        "SELECT COUNT(*) AS n FROM allocations WHERE bank_transaction_id = ?", (bank_tx_id,)
    ).fetchone()["n"]
    if linked:
        raise ValidationError(
            f"Bank transaction {bank_tx_id} is matched to {linked} document(s): a movement"
            " either pays documents on the result or settles open items, not both"
        )
    remaining = (
        abs(tx_amount) - _offset_total_for_tx(conn, bank_tx_id) - _settled_by(conn, bank_tx_id)
    )
    if remaining < _CENT:
        raise ValidationError(f"Bank transaction {bank_tx_id} has nothing left to settle with")
    settled = min(remaining, item.open) if amount is None else Decimal(str(amount))
    if settled < _CENT or settled > remaining or settled > item.open:
        raise ValidationError(
            f"Amount {settled} does not fit: the movement has {remaining} left and the"
            f" invoice {item.open} open"
        )

    entry = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ? LIMIT 1", (bank_tx_id,)
    ).fetchone()
    if entry is not None and _booked_account(conn, bank_tx_id) != item.account_code:
        if _settled_by(conn, bank_tx_id) >= _CENT:
            # Moving the entry would take the settlements it already carries off their account.
            raise ValidationError(
                f"Bank transaction {bank_tx_id} already settles an open item on"
                f" {_booked_account(conn, bank_tx_id)}: a movement is booked on one account,"
                f" it cannot also settle {item.document_number} on {item.account_code}."
                " Book that part by hand"
            )
        if tx["account_locked"]:
            raise ValidationError(f"Bank transaction {bank_tx_id} is locked — unlock it first")
        protected = _entry_protected_reason(conn, bank_tx_id)
        if protected:
            raise ValidationError(
                f"Bank transaction {bank_tx_id}: its entry is {protected}; it cannot move to"
                f" {item.account_code}"
            )
        if conn.execute(
            "SELECT 1 FROM fixed_assets WHERE bank_transaction_id = ? AND is_void = 0",
            (bank_tx_id,),
        ).fetchone():
            raise ValidationError(
                f"Bank transaction {bank_tx_id} carries a fixed asset of the register: its"
                " entry cannot move"
            )
        delete_journal_entry(
            conn, entry["id"], f"Settles {item.document_number}, booked unpaid", deleted_by=who
        )
        entry = None
    if entry is None:
        book_bank_transaction(conn, bank_tx_id, item.account_code, _commit=False)

    cursor = conn.execute(
        "INSERT INTO open_item_settlements "
        "(document_id, bank_transaction_id, amount, settled_on, created_by) "
        "VALUES (?, ?, ?, ?, ?)",
        (document_id, bank_tx_id, str(settled), tx["tx_date"], who),
    )
    changes = {
        "settlement": {
            "old": None,
            "new": {
                "document_id": document_id,
                "bank_transaction_id": bank_tx_id,
                "amount": str(settled),
                "account_code": item.account_code,
            },
        }
    }
    log_audit(conn, who, "open_item_settle", "bank_transaction", bank_tx_id, changes)
    log_audit(conn, who, "open_item_settle", "document", document_id, changes)
    if commit:
        conn.commit()
    return Settlement(
        cursor.lastrowid, document_id, bank_tx_id, settled, tx["tx_date"], item.account_code
    )


def settle_without_payment(
    conn: Connection,
    document_id: str,
    *,
    amount: Decimal | None = None,
    settled_on: str,
    reason: str,
    username: str,
) -> Settlement:
    """Close an open item, or part of it, that no bank movement settles.

    For an invoice set off against a credit note, paid in cash, or lost for good: the
    entry that takes it off the trade account is the caller's, this records that the
    item is no longer open and why. Audited; committed here.

    Raises:
        ValidationError: no username or reason, the document is not an open item, the
            amount does not fit, ``settled_on`` is no date or falls before the
            invoice was booked unpaid.
        YearClosedError: ``settled_on`` falls in a closed year.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.year_close import check_year_closed_for_date

    who, why = require_audit_identity("settle_without_payment", username=username, reason=reason)
    item = open_item(conn, document_id)
    if item is None:
        raise ValidationError(f"Document {document_id} is not an open item")
    try:
        settled_on = date.fromisoformat(str(settled_on).strip()).isoformat()
    except ValueError as exc:
        raise ValidationError(f"{settled_on!r} is not a date (YYYY-MM-DD)") from exc
    if settled_on < item.booked_on:
        raise ValidationError(
            f"{item.document_number} was booked unpaid on {item.booked_on}: it cannot be"
            f" settled on {settled_on}, before that"
        )
    check_year_closed_for_date(conn, settled_on)
    settled = item.open if amount is None else Decimal(str(amount))
    if settled < _CENT or settled > item.open:
        raise ValidationError(f"Amount {settled} does not fit: the invoice has {item.open} open")
    cursor = conn.execute(
        "INSERT INTO open_item_settlements "
        "(document_id, bank_transaction_id, amount, settled_on, reason, created_by) "
        "VALUES (?, NULL, ?, ?, ?, ?)",
        (document_id, str(settled), settled_on, why, who),
    )
    log_audit(
        conn,
        who,
        "open_item_settle",
        "document",
        document_id,
        {
            "settlement": {
                "old": None,
                "new": {
                    "document_id": document_id,
                    "amount": str(settled),
                    "settled_on": settled_on,
                },
            },
            "reason": why,
        },
    )
    conn.commit()
    return Settlement(cursor.lastrowid, document_id, None, settled, settled_on, item.account_code)


def unsettle(conn: Connection, settlement_id: int, *, username: str, reason: str) -> dict:
    """Remove one settlement, audited with who and why; the invoice is open again.

    The payment's entry stays where it is, on the trade account: book the movement
    again where it belongs (``komptine bank rebook``), or settle another open item.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.year_close import check_year_closed_for_date

    who, why = require_audit_identity("unsettle", username=username, reason=reason)
    row = conn.execute(
        "SELECT id, document_id, bank_transaction_id, amount, settled_on "
        "FROM open_item_settlements WHERE id = ?",
        (settlement_id,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"Settlement {settlement_id} not found")
    check_year_closed_for_date(conn, row["settled_on"])
    conn.execute("DELETE FROM open_item_settlements WHERE id = ?", (settlement_id,))
    snapshot = {
        "document_id": row["document_id"],
        "bank_transaction_id": row["bank_transaction_id"],
        "amount": row["amount"],
        "settled_on": row["settled_on"],
    }
    changes = {"settlement": {"old": snapshot, "new": None}, "reason": why}
    log_audit(conn, who, "open_item_unsettle", "document", row["document_id"], changes)
    if row["bank_transaction_id"] is not None:
        log_audit(
            conn, who, "open_item_unsettle", "bank_transaction", row["bank_transaction_id"], changes
        )
    conn.commit()
    return snapshot


def list_settlements(conn: Connection, document_id: str | None = None) -> list[dict]:
    sql = (
        "SELECT id, document_id, bank_transaction_id, amount, settled_on, reason, created_by "
        "FROM open_item_settlements"
    )
    params: tuple = ()
    if document_id is not None:
        sql += " WHERE document_id = ?"
        params = (document_id,)
    return [dict(r) for r in conn.execute(sql + " ORDER BY settled_on, id", params).fetchall()]


# ---------------------------------------------------------------------------
# Which movement settles which open item
# ---------------------------------------------------------------------------


def _squashed(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").casefold())


def _identified(row, candidates: list[OpenItem], left: dict[str, Decimal]) -> OpenItem | None:
    """The one open item a movement names or fits, or None when that is not clear."""
    from komptine.utils import StructuredComm

    amount = abs(_money(row["amount"]))
    comm = StructuredComm.parse(row["structured_comm"])
    text = _squashed(row["free_comm"])
    named = [
        c
        for c in candidates
        if comm is not None and StructuredComm.parse(c.structured_comm) == comm
    ] or [
        c
        for c in candidates
        if len(_squashed(c.document_number)) >= 4 and _squashed(c.document_number) in text
    ]
    if named:
        return named[0] if len(named) == 1 and amount <= left[named[0].document_id] else None
    fitting = [c for c in candidates if left[c.document_id] == amount]
    return fitting[0] if len(fitting) == 1 else None


def settlement_plan(conn: Connection, rows) -> dict[int, OpenItem | tuple[OpenItem, ...]]:
    """For bank movements not booked yet: the open item each one settles.

    ``rows`` are bank transactions (id, amount, entity_id, structured_comm, free_comm)
    in date order. A movement of a counterparty with an open item running its way maps
    to that item when its structured communication or the invoice number in its
    communication names it (one item, not paid beyond what is open), or failing any
    reference when exactly one item has that amount open. Otherwise it maps to the
    candidates: such a movement is never booked from a rule, which would put on the
    result what a closing entry already put there. So does a movement in another
    currency, which :func:`settle` refuses: a preview never announces a settlement
    the run would not make. A movement matched to a document, or of a counterparty
    with nothing open, is absent.
    """
    from komptine.matching import _sign_compatible

    by_entity: dict[int, list[OpenItem]] = defaultdict(list)
    for item in open_items(conn):
        if item.entity_id is not None:
            by_entity[item.entity_id].append(item)
    if not by_entity:
        return {}
    # A movement matched to a document pays that document; one set off against another
    # movement is explained already.
    matched = {
        r["id"]
        for r in conn.execute(
            "SELECT bank_transaction_id AS id FROM allocations "
            "UNION SELECT bank_transaction_id FROM bank_transaction_offsets "
            "UNION SELECT offset_transaction_id FROM bank_transaction_offsets"
        ).fetchall()
    }
    foreign = {
        r["id"]
        for r in conn.execute(
            "SELECT id FROM bank_transactions WHERE COALESCE(currency, 'EUR') != 'EUR'"
        ).fetchall()
    }
    left = {i.document_id: i.open for items in by_entity.values() for i in items}
    plan: dict[int, OpenItem | tuple[OpenItem, ...]] = {}
    for row in rows:
        if row["entity_id"] not in by_entity or row["id"] in matched:
            continue
        amount = _money(row["amount"])
        candidates = [
            i
            for i in by_entity[row["entity_id"]]
            if left[i.document_id] >= _CENT and _sign_compatible(amount, i.document_type)
        ]
        if not candidates:
            continue
        item = None if row["id"] in foreign else _identified(row, candidates, left)
        if item is None:
            plan[row["id"]] = tuple(candidates)
            continue
        left[item.document_id] -= abs(amount)
        plan[row["id"]] = item
    return plan


# ---------------------------------------------------------------------------
# What the audit checks
# ---------------------------------------------------------------------------


def inconsistencies(conn: Connection) -> list[tuple[str, str, str]]:
    """What is wrong with the open items: (the date it concerns, what it is, severity).

    A settlement or a write-down whose invoice is no open item any more (its closing
    entry is gone, or the document was voided or marked as no invoice), an invoice
    settled beyond what was booked, a payment that settles an open item while its
    entry sits on another account (errors) — and a movement booked on the result that looks like
    the payment of an invoice still open: same counterparty, same amount, dated from
    the invoice on, matched to no document (a warning).
    """
    from komptine.matching import _sign_compatible

    found: list[tuple[str, str, str]] = []
    items = {i.document_id: i for i in open_items(conn, include_settled=True)}
    for s in list_settlements(conn):
        item = items.get(s["document_id"])
        if item is None:
            found.append(
                (
                    s["settled_on"],
                    f"settlement #{s['id']} of document {s['document_id']}: that invoice is"
                    " no open item any more (no closing entry books it on a trade account, or"
                    " it was voided or marked as no invoice)",
                    "error",
                )
            )
            continue
        if s["bank_transaction_id"] is None:
            continue
        booked = _booked_account(conn, s["bank_transaction_id"])
        if booked != item.account_code:
            found.append(
                (
                    s["settled_on"],
                    f"movement {s['bank_transaction_id']} settles {item.document_number}"
                    f" ({item.counterparty}) but is booked on {booked or 'nothing'}, not on"
                    f" {item.account_code}",
                    "error",
                )
            )
    for w in conn.execute(
        "SELECT w.document_id, w.year, w.amount, d.document_number "
        "FROM receivable_write_downs w LEFT JOIN documents d ON d.id = w.document_id "
        "WHERE w.year = (SELECT MAX(l.year) FROM receivable_write_downs l "
        "                WHERE l.document_id = w.document_id) "
        "ORDER BY w.document_id"
    ).fetchall():
        if w["document_id"] not in items and _money(w["amount"]) >= _CENT:
            found.append(
                (
                    f"{w['year']}-12-31",
                    f"write-down of {w['amount']} on {w['document_number'] or w['document_id']}"
                    f" (decision of {w['year']}): that invoice is no open item any more, yet"
                    " its write-down stands in the books and in the return",
                    "error",
                )
            )
    for item in items.values():
        if item.settled - item.booked >= _CENT:
            found.append(
                (
                    item.booked_on,
                    f"{item.document_number} ({item.counterparty}): settled {item.settled}"
                    f" for {item.booked} booked",
                    "error",
                )
            )
        if item.open < _CENT or item.entity_id is None:
            continue
        for tx in conn.execute(
            "SELECT bt.id, bt.tx_date, bt.amount, jel.account_code "
            "FROM bank_transactions bt "
            "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
            "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "  AND (jel.account_code LIKE '6%' OR jel.account_code LIKE '7%') "
            "WHERE bt.entity_id = ? AND bt.tx_date >= ? "
            "AND NOT EXISTS (SELECT 1 FROM allocations a WHERE a.bank_transaction_id = bt.id) "
            "ORDER BY bt.tx_date, bt.id",
            (item.entity_id, item.document_date),
        ).fetchall():
            amount = _money(tx["amount"])
            if abs(amount) == item.open and _sign_compatible(amount, item.document_type):
                found.append(
                    (
                        tx["tx_date"],
                        f"movement {tx['id']} of {tx['tx_date']} ({abs(amount)}) is booked on"
                        f" {tx['account_code']} and matched to no document, while"
                        f" {item.document_number} ({item.counterparty}) is still open for that"
                        f" amount on {item.account_code}: if it pays that invoice, komptine"
                        f" year-end settle {tx['id']} {item.document_id}",
                        "warning",
                    )
                )
                break
    return found
