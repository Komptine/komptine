"""The year-end answers no document can give: stock, provisions, doubtful customers.

Three facts of a closing date are in nobody's invoices or bank statements: what is in
stock, which risks call for a provision, which customers will not pay. Each is asked
of the human, recorded with its basis, and booked by komptine from the record:

- **Stock** (:func:`set_stock`): the inventory of 31 December by kind, or the
  statement that there is none. One entry brings each stock account (30 to 34) to
  the count, against 609 (purchases) or 71 (production).
- **Provisions** (:func:`set_provisions`): every provision standing at the closing
  date, each with what it covers and how it is taxed, or the statement that none is
  needed. One entry brings 160 / 162 / 163 / 164 to the list, against 635 to 638.
- **Doubtful customers** (:func:`set_write_down`): for one invoice still open, the
  part judged lost (0 = looked at, nothing lost), the reason and the tax treatment.
  Booked 6340 ↔ 409, reversed through 6341.

**Tax.** A provision or a write-down recorded as *taxed* joins the taxed reserve
whose change enters the corporate-tax base (``write_downs.exercise_taxed_write_downs``:
return codes 1009 and 1020). One recorded as *exempt* stays in the result as booked;
the fill sheet names the form 204.3 to attach (art. 48 CIR92, art. 22 to 27
AR/CIR92). komptine does not judge the conditions: the human does, and states why.

**Zero rows = unchanged.** Books with no row in ``year_end_answers`` and
``receivable_write_downs`` compute exactly as before.

See ``design/year-end.md``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from komptine.db import Connection, sql_money_sum
from komptine.exceptions import ValidationError

_CENT = Decimal("0.01")
_ZERO = Decimal("0")

#: kind -> (the stock account the count is booked on, the account its change goes
#: through). 609 lowers the purchases consumed, 71 is the production put in stock.
STOCK_KINDS: dict[str, tuple[str, str]] = {
    "raw_materials": ("300", "609"),
    "supplies": ("310", "609"),
    "work_in_progress": ("320", "712"),
    "finished_goods": ("330", "713"),
    "goods": ("340", "609"),
}

#: kind -> (the provision account, the balance prefixes it stands for, the charge
#: account of an addition, the account of a use or reversal).
PROVISION_KINDS: dict[str, tuple[str, tuple[str, ...], str, str]] = {
    "pensions": ("160", ("160",), "6350", "6351"),
    "major_repairs": ("162", ("162",), "6360", "6361"),
    "environmental": ("163", ("163",), "6370", "6371"),
    "other": ("164", ("164", "165"), "6380", "6381"),
}

WRITE_DOWN_CHARGE = "6340"
WRITE_DOWN_REVERSAL = "6341"
WRITE_DOWN_CONTRA = "409"
TAX_TREATMENTS = ("exempt", "taxed")

#: A customer invoice still open this many days after it fell due at the closing
#: date is put to the human. A threshold of komptine's, not of the law: the law asks
#: for a write-down when repayment is uncertain (AR 29/04/2019 art. 3:46).
OVERDUE_DAYS = 90


def _money(value, what: str) -> Decimal:
    try:
        amount = Decimal(str(value)).quantize(_CENT)
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"{what}: {value!r} is not an amount") from exc
    if amount < _ZERO:
        raise ValidationError(f"{what}: an amount is never negative ({amount})")
    return amount


def _who_and_basis(operation: str, username: str, basis: str) -> tuple[str, str]:
    who, why = (username or "").strip(), (basis or "").strip()
    if not who:
        raise ValidationError(f"{operation} requires a username (audited)")
    if not why:
        raise ValidationError(f"{operation} requires a basis: what the answer rests on")
    return who, why


def _open_exercise(conn: Connection, year: int) -> str:
    """The closing date of ``year``, refused when the year is closed."""
    from komptine.open_items import closing_span
    from komptine.year_close import check_year_closed

    _start, closing = closing_span(conn, year)
    check_year_closed(conn, year)
    return closing


def _balance(conn: Connection, prefixes: tuple[str, ...], through: str, *, credit: bool) -> Decimal:
    """The balance of the accounts under ``prefixes`` on ``through``, write-down
    contras (30 9 … 34 9) left out. ``credit`` gives a liability its natural sign."""
    plus, minus = ("jel.credit", "jel.debit") if credit else ("jel.debit", "jel.credit")
    like = " OR ".join("jel.account_code LIKE ?" for _ in prefixes)
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum(plus, minus=minus)}, 0) AS balance "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE ({like}) AND je.entry_date <= ?",
        (*(f"{p}%" for p in prefixes), through),
    ).fetchone()
    return Decimal(str(row["balance"])).quantize(_CENT)


def _stock_balance(conn: Connection, account: str, through: str) -> Decimal:
    family = account[:2]
    return _balance(conn, (family,), through, credit=False) - _balance(
        conn, (family + "9",), through, credit=False
    )


def _ensure_accounts(conn: Connection, codes) -> None:
    """Add to this company's chart the standard accounts an entry needs and it lacks."""
    import csv

    from komptine.accounts import BUNDLED_PCMN_CSV, add_account

    have = {r["code"] for r in conn.execute("SELECT code FROM accounts").fetchall()}
    missing = sorted(set(codes) - have)
    if not missing:
        return
    with open(BUNDLED_PCMN_CSV, encoding="utf-8", newline="") as handle:
        chart = {row["code"].strip(): row for row in csv.DictReader(handle)}
    for code in missing:
        if code not in chart:
            raise ValidationError(f"Account {code} is in neither this chart nor the standard one")
        row = chart[code]
        parent = (row["parent_code"] or "").strip() or None
        add_account(conn, code, row["label"].strip(), row["account_type"].strip(), parent)


@dataclass(frozen=True)
class Answer:
    year: int
    question: str
    answer: dict
    basis: str
    entry_id: int | None
    recorded_by: str
    recorded_at: str

    @property
    def none(self) -> bool:
        return bool(self.answer.get("none"))


def get_answer(conn: Connection, year: int, question: str) -> Answer | None:
    row = conn.execute(
        "SELECT year, question, answer, basis, entry_id, recorded_by, recorded_at "
        "FROM year_end_answers WHERE year = ? AND question = ?",
        (year, question),
    ).fetchone()
    if row is None:
        return None
    return Answer(
        row["year"],
        row["question"],
        json.loads(row["answer"]),
        row["basis"],
        row["entry_id"],
        row["recorded_by"],
        row["recorded_at"],
    )


def _record(
    conn: Connection,
    year: int,
    question: str,
    answer: dict,
    basis: str,
    who: str,
    closing: str,
    lines: list,
    description: str,
) -> Answer:
    """Replace the year's answer and its entry, audited, in one transaction."""
    from komptine.audit import log_audit
    from komptine.journal import create_journal_entry

    previous = get_answer(conn, year, question)
    entry_id = None
    if lines:
        entry_id = create_journal_entry(
            conn, date=closing, journal_code="OD", description=description, lines=lines
        )
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO year_end_answers (year, question, answer, basis, entry_id, recorded_by, "
        "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(year, question) DO UPDATE SET answer = excluded.answer, "
        "basis = excluded.basis, entry_id = excluded.entry_id, "
        "recorded_by = excluded.recorded_by, recorded_at = excluded.recorded_at",
        (year, question, json.dumps(answer, sort_keys=True), basis, entry_id, who, stamp),
    )
    log_audit(
        conn,
        who,
        "set",
        "year_end_answer",
        f"{year}:{question}",
        {
            "answer": {"old": previous.answer if previous else None, "new": answer},
            "basis": {"old": previous.basis if previous else None, "new": basis},
            "entry_id": {"old": previous.entry_id if previous else None, "new": entry_id},
        },
    )
    conn.commit()
    return Answer(year, question, answer, basis, entry_id, who, stamp)


def _drop_entry(conn: Connection, entry_id: int | None, who: str, why: str) -> None:
    from komptine.journal import delete_journal_entry

    if (
        entry_id is not None
        and conn.execute("SELECT 1 FROM journal_entries WHERE id = ?", (entry_id,)).fetchone()
    ):
        delete_journal_entry(conn, entry_id, why, deleted_by=who)


def clear_answer(conn: Connection, year: int, question: str, *, username: str, reason: str) -> None:
    """Withdraw one year's stock or provisions answer and its entry, audited."""
    from komptine.audit import log_audit, require_audit_identity

    who, why = require_audit_identity("clear_year_end_answer", username=username, reason=reason)
    _open_exercise(conn, year)
    previous = get_answer(conn, year, question)
    if previous is None:
        raise ValidationError(f"No {question} answer is recorded for {year}")
    try:
        _drop_entry(conn, previous.entry_id, who, f"{question} answer of {year} withdrawn: {why}")
        conn.execute(
            "DELETE FROM year_end_answers WHERE year = ? AND question = ?", (year, question)
        )
        log_audit(
            conn,
            who,
            "delete",
            "year_end_answer",
            f"{year}:{question}",
            {"answer": {"old": previous.answer, "new": None}, "reason": why},
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Stock
# ---------------------------------------------------------------------------


def stock_question_due(conn: Connection, year: int) -> bool:
    """Whether the books of the exercise ending in ``year`` call for a stock answer.

    They do once goods or materials were bought (class 60) or a stock stands in the
    books (class 3) at either end of the exercise. A company that sells services
    alone is not asked.
    """
    from komptine.open_items import closing_span

    start, closing = closing_span(conn, year)
    bought = conn.execute(
        "SELECT 1 FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.account_code LIKE '60%' AND jel.account_code NOT LIKE '609%' "
        "AND je.entry_date >= ? AND je.entry_date <= ? LIMIT 1",
        (start, closing),
    ).fetchone()
    if bought:
        return True
    eve = f"{int(start[:4]) - 1}-12-31"
    stocked = ("30", "31", "32", "33", "34", "35", "36", "37")
    return any(_balance(conn, stocked, day, credit=False) != _ZERO for day in (eve, closing))


def set_stock(
    conn: Connection,
    year: int,
    *,
    counts: dict[str, Decimal] | None,
    basis: str,
    username: str,
) -> Answer:
    """Record the stock on the closing date of ``year`` and book it.

    ``counts`` maps a kind of :data:`STOCK_KINDS` to its inventory value; ``None``
    states there is no stock. Each stock account is brought to its count by one
    entry on the closing date (an increase: stock ↔ 609 or 71; a decrease the other
    way). A new answer for the same year replaces the previous one and its entry.

    Raises:
        ValidationError: no username or basis, an unknown kind, or a stock standing
            in the books that the answer does not mention (give it a count, 0
            included: komptine never empties a stock account unasked).
    """
    from komptine.journal import JournalEntryLine

    who, why = _who_and_basis("recording the stock", username, basis)
    closing = _open_exercise(conn, year)
    counted = {}
    for kind, value in (counts or {}).items():
        if kind not in STOCK_KINDS:
            raise ValidationError(
                f"Unknown kind of stock {kind!r}: one of {', '.join(STOCK_KINDS)}"
            )
        counted[kind] = _money(value, f"stock of {kind}")
    _ensure_accounts(conn, {a for kind in counted for a in STOCK_KINDS[kind]})
    try:
        previous = get_answer(conn, year, "stock")
        _drop_entry(
            conn, previous.entry_id if previous else None, who, f"stock of {year} recorded again"
        )
        lines = []
        for kind, (account, variation) in STOCK_KINDS.items():
            booked = _stock_balance(conn, account, closing)
            if kind not in counted:
                if booked != _ZERO:
                    raise ValidationError(
                        f"The books carry {booked} of {kind} (class {account[:2]}) on {closing}:"
                        f" give its count, 0 if nothing is left"
                    )
                continue
            change = counted[kind] - booked
            label = f"Stock {closing}: {kind.replace('_', ' ')}"
            if change > _ZERO:
                lines += [
                    JournalEntryLine(account, change, _ZERO, label),
                    JournalEntryLine(variation, _ZERO, change, label),
                ]
            elif change < _ZERO:
                lines += [
                    JournalEntryLine(variation, -change, _ZERO, label),
                    JournalEntryLine(account, _ZERO, -change, label),
                ]
        answer = {"counts": {k: str(v) for k, v in counted.items()}} if counted else {"none": True}
        return _record(
            conn, year, "stock", answer, why, who, closing, lines, f"Closing stock {closing}"
        )
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Provisions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Provision:
    """One provision standing at a closing date."""

    kind: str
    label: str
    amount: Decimal
    tax: str
    tax_basis: str


def _provision(raw: dict) -> Provision:
    kind = str(raw.get("kind", "")).strip()
    if kind not in PROVISION_KINDS:
        raise ValidationError(
            f"Unknown kind of provision {kind!r}: one of {', '.join(PROVISION_KINDS)}"
        )
    label = str(raw.get("label", "")).strip()
    if not label:
        raise ValidationError("A provision needs a label: the risk or charge it covers")
    amount = _money(raw.get("amount"), f"provision « {label} »")
    tax = str(raw.get("tax", "")).strip()
    tax_basis = str(raw.get("tax_basis", "")).strip()
    if amount > _ZERO and (tax not in TAX_TREATMENTS or not tax_basis):
        raise ValidationError(
            f"Provision « {label} »: say how it is taxed (exempt or taxed) and on what basis."
            " Exempt needs every condition of art. 48 CIR92 and art. 24 to 27 AR/CIR92, and"
            " the form 204.3; otherwise it is taxed"
        )
    return Provision(kind, label, amount, tax if amount > _ZERO else "", tax_basis)


def provisions_of(answer: Answer | None) -> tuple[Provision, ...]:
    if answer is None:
        return ()
    return tuple(_provision(item) for item in answer.answer.get("items", ()))


def set_provisions(
    conn: Connection,
    year: int,
    *,
    items: list[dict] | None,
    basis: str,
    username: str,
) -> Answer:
    """Record the provisions standing on the closing date of ``year`` and book them.

    ``items`` lists every provision still needed (kind, label, amount, tax,
    tax_basis), the ones carried over from earlier years included; ``None`` states
    that none is needed. Each provision account is brought to the total of its
    kind by one entry on the closing date: an addition through 6350 / 6360 / 6370
    / 6380, a use or reversal through 6351 / 6361 / 6371 / 6381. A new answer for
    the same year replaces the previous one and its entry.

    Raises:
        ValidationError: no username or basis, an item without label, amount, tax
            treatment or tax basis, or a provision standing in the books that the
            answer does not mention (give that kind an amount, 0 to reverse it).
    """
    from komptine.journal import JournalEntryLine

    who, why = _who_and_basis("recording the provisions", username, basis)
    closing = _open_exercise(conn, year)
    listed = [_provision(item) for item in (items or [])]
    totals: dict[str, Decimal] = {}
    for item in listed:
        totals[item.kind] = totals.get(item.kind, _ZERO) + item.amount
    needed = set()
    for kind in totals:
        account, _prefixes, charge, reversal = PROVISION_KINDS[kind]
        needed |= {account, charge, reversal}
    _ensure_accounts(conn, needed)
    try:
        previous = get_answer(conn, year, "provisions")
        _drop_entry(
            conn,
            previous.entry_id if previous else None,
            who,
            f"provisions of {year} recorded again",
        )
        lines = []
        for kind, (account, prefixes, charge, reversal) in PROVISION_KINDS.items():
            booked = _balance(conn, prefixes, closing, credit=True)
            if kind not in totals:
                if booked != _ZERO:
                    raise ValidationError(
                        f"The books carry a provision of {booked} for {kind} ({account}) on"
                        f" {closing}: list it with its amount, 0 if it is no longer needed"
                    )
                continue
            change = totals[kind] - booked
            label = f"Provisions {closing}: {kind.replace('_', ' ')}"
            if change > _ZERO:
                lines += [
                    JournalEntryLine(charge, change, _ZERO, label),
                    JournalEntryLine(account, _ZERO, change, label),
                ]
            elif change < _ZERO:
                lines += [
                    JournalEntryLine(account, -change, _ZERO, label),
                    JournalEntryLine(reversal, _ZERO, -change, label),
                ]
        answer: dict = (
            {
                "items": [
                    {
                        "kind": i.kind,
                        "label": i.label,
                        "amount": str(i.amount),
                        "tax": i.tax,
                        "tax_basis": i.tax_basis,
                    }
                    for i in listed
                ]
            }
            if listed
            else {"none": True}
        )
        return _record(
            conn, year, "provisions", answer, why, who, closing, lines, f"Provisions {closing}"
        )
    except Exception:
        conn.rollback()
        raise


def provisions_standing(conn: Connection, as_of: str) -> tuple[Provision, ...]:
    """The provisions of the latest answer whose closing date is on or before ``as_of``."""
    row = conn.execute(
        "SELECT MAX(year) AS year FROM year_end_answers "
        "WHERE question = 'provisions' AND year <= ?",
        (_closed_through(as_of),),
    ).fetchone()
    if row is None or row["year"] is None:
        return ()
    return provisions_of(get_answer(conn, row["year"], "provisions"))


def _closed_through(as_of: str) -> int:
    """The last year whose 31 December is on or before ``as_of``."""
    day = date.fromisoformat(as_of[:10])
    return day.year if (day.month, day.day) == (12, 31) else day.year - 1


# ---------------------------------------------------------------------------
# Doubtful customers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WriteDown:
    document_id: str
    year: int
    amount: Decimal
    reason: str
    tax_treatment: str
    tax_basis: str | None
    entry_id: int | None
    recorded_by: str


def _write_down(row) -> WriteDown:
    return WriteDown(
        row["document_id"],
        row["year"],
        Decimal(row["amount"]),
        row["reason"],
        row["tax_treatment"],
        row["tax_basis"],
        row["entry_id"],
        row["recorded_by"],
    )


_WRITE_DOWN_COLUMNS = (
    "document_id, year, amount, reason, tax_treatment, tax_basis, entry_id, recorded_by"
)


def write_downs_standing(conn: Connection, as_of: str) -> tuple[WriteDown, ...]:
    """Per invoice, the latest decision whose closing date is on or before ``as_of``."""
    rows = conn.execute(
        f"SELECT {_WRITE_DOWN_COLUMNS} FROM receivable_write_downs w WHERE year = ("
        "  SELECT MAX(l.year) FROM receivable_write_downs l "
        "  WHERE l.document_id = w.document_id AND l.year <= ?) "
        "ORDER BY document_id",
        (_closed_through(as_of),),
    ).fetchall()
    return tuple(_write_down(r) for r in rows)


def set_write_down(
    conn: Connection,
    document_id: str,
    year: int,
    *,
    amount: Decimal,
    reason: str,
    username: str,
    tax_treatment: str | None = None,
    tax_basis: str | None = None,
) -> WriteDown:
    """Record what is judged lost on one customer invoice at the closing date of ``year``.

    ``amount`` is the write-down standing at that date (not the year's addition): 0
    records that the invoice was looked at and nothing is lost, or reverses an
    earlier write-down. The entry on the closing date books the change since the
    previous decision: an addition 6340 ↔ 409, a reversal 409 ↔ 6341. A positive
    amount needs its tax treatment (``exempt`` or ``taxed``) and the basis of it.

    Raises:
        ValidationError: no username or reason, the invoice is not a customer
            invoice booked unpaid, the amount exceeds what was open at the closing
            date, or a positive amount comes without tax treatment and basis.
    """
    from komptine.audit import log_audit
    from komptine.journal import JournalEntryLine, create_journal_entry
    from komptine.open_items import open_items

    who, why = _who_and_basis("recording a write-down", username, reason)
    closing = _open_exercise(conn, year)
    standing = _money(amount, "write-down")
    item = next(
        (
            i
            for i in open_items(conn, at=closing, include_settled=True)
            if i.document_id == document_id
        ),
        None,
    )
    if item is None or not item.receivable or item.document_type != "sale_invoice":
        raise ValidationError(
            f"Document {document_id} is not a customer invoice booked unpaid on {closing}:"
            f" komptine year-end book-unpaid --year {year} books the unpaid ones"
        )
    if standing > item.open:
        raise ValidationError(
            f"A write-down of {standing} exceeds what {item.document_number} still had open"
            f" on {closing} ({item.open})"
        )
    treatment, tax_why = (tax_treatment or "").strip(), (tax_basis or "").strip()
    if standing > _ZERO and (treatment not in TAX_TREATMENTS or not tax_why):
        raise ValidationError(
            "A write-down needs its tax treatment (exempt or taxed) and the basis of it."
            " Exempt needs every condition of art. 48 CIR92 and art. 22 to 27 AR/CIR92 (a"
            " loss made likely by events of the period, particular to this receivable) and"
            " the form 204.3; otherwise it is taxed"
        )
    if standing == _ZERO:
        treatment, tax_why = "none", ""
    _ensure_accounts(conn, {WRITE_DOWN_CHARGE, WRITE_DOWN_REVERSAL, WRITE_DOWN_CONTRA})

    earlier = conn.execute(
        f"SELECT {_WRITE_DOWN_COLUMNS} FROM receivable_write_downs "
        "WHERE document_id = ? AND year <= ? ORDER BY year DESC",
        (document_id, year),
    ).fetchall()
    same_year = next((_write_down(r) for r in earlier if r["year"] == year), None)
    before = next((Decimal(r["amount"]) for r in earlier if r["year"] < year), _ZERO)
    try:
        if same_year is not None:
            _drop_entry(conn, same_year.entry_id, who, f"write-down of {year} recorded again")
        change = standing - before
        name = f"{item.document_number} {item.counterparty}"
        entry_id = None
        if change > _ZERO:
            lines = [
                JournalEntryLine(WRITE_DOWN_CHARGE, change, _ZERO, name),
                JournalEntryLine(WRITE_DOWN_CONTRA, _ZERO, change, name),
            ]
            entry_id = create_journal_entry(
                conn,
                date=closing,
                journal_code="OD",
                description=f"Write-down {closing}: {name}",
                lines=lines,
            )
        elif change < _ZERO:
            lines = [
                JournalEntryLine(WRITE_DOWN_CONTRA, -change, _ZERO, name),
                JournalEntryLine(WRITE_DOWN_REVERSAL, _ZERO, -change, name),
            ]
            entry_id = create_journal_entry(
                conn,
                date=closing,
                journal_code="OD",
                description=f"Write-down reversed {closing}: {name}",
                lines=lines,
            )
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO receivable_write_downs (document_id, year, amount, reason, "
            "tax_treatment, tax_basis, entry_id, recorded_by, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(document_id, year) DO UPDATE SET amount = excluded.amount, "
            "reason = excluded.reason, tax_treatment = excluded.tax_treatment, "
            "tax_basis = excluded.tax_basis, entry_id = excluded.entry_id, "
            "recorded_by = excluded.recorded_by, recorded_at = excluded.recorded_at",
            (
                document_id,
                year,
                str(standing),
                why,
                treatment,
                tax_why or None,
                entry_id,
                who,
                stamp,
            ),
        )
        log_audit(
            conn,
            who,
            "set",
            "receivable_write_down",
            document_id,
            {
                "year": year,
                "amount": {
                    "old": str(same_year.amount) if same_year else None,
                    "new": str(standing),
                },
                "tax_treatment": {
                    "old": same_year.tax_treatment if same_year else None,
                    "new": treatment,
                },
                "reason": why,
                "tax_basis": tax_why or None,
                "entry_id": entry_id,
            },
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return WriteDown(document_id, year, standing, why, treatment, tax_why or None, entry_id, who)


def clear_write_down(
    conn: Connection, document_id: str, year: int, *, username: str, reason: str
) -> None:
    """Withdraw one year's decision on one invoice, and its entry, audited."""
    from komptine.audit import log_audit, require_audit_identity

    who, why = require_audit_identity("clear_write_down", username=username, reason=reason)
    _open_exercise(conn, year)
    row = conn.execute(
        f"SELECT {_WRITE_DOWN_COLUMNS} FROM receivable_write_downs "
        "WHERE document_id = ? AND year = ?",
        (document_id, year),
    ).fetchone()
    if row is None:
        raise ValidationError(f"No write-down decision is recorded for {document_id} in {year}")
    previous = _write_down(row)
    try:
        _drop_entry(conn, previous.entry_id, who, f"write-down decision withdrawn: {why}")
        conn.execute(
            "DELETE FROM receivable_write_downs WHERE document_id = ? AND year = ?",
            (document_id, year),
        )
        log_audit(
            conn,
            who,
            "delete",
            "receivable_write_down",
            document_id,
            {"year": year, "amount": {"old": str(previous.amount), "new": None}, "reason": why},
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def receivables_to_review(conn: Connection, year: int) -> list:
    """The customer invoices the human must look at for the closing date of ``year``.

    Those still open on that date more than :data:`OVERDUE_DAYS` days after they
    fell due (their own date when they state none), and those carrying a write-down
    from an earlier year — to confirm, raise or reverse — with no decision yet for
    ``year``. Returns ``open_items.OpenItem`` rows.
    """
    from komptine.open_items import closing_span, open_items

    _start, closing = closing_span(conn, year)
    day = date.fromisoformat(closing)
    decided = {
        r["document_id"]
        for r in conn.execute(
            "SELECT document_id FROM receivable_write_downs WHERE year = ?", (year,)
        ).fetchall()
    }
    carried = {
        w.document_id for w in write_downs_standing(conn, f"{year - 1}-12-31") if w.amount > _ZERO
    }
    due = []
    for item in open_items(conn, at=closing, include_settled=True):
        if item.document_id in decided or item.document_type != "sale_invoice":
            continue
        since = date.fromisoformat((item.due_date or item.document_date)[:10])
        overdue = item.open > _ZERO and (day - since).days > OVERDUE_DAYS
        if overdue or item.document_id in carried:
            due.append(item)
    return due


# ---------------------------------------------------------------------------
# What the corporate-tax return reads
# ---------------------------------------------------------------------------


def _has_rows(conn: Connection, table: str) -> bool:
    from komptine.db import OperationalError

    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except OperationalError:  # a hand-built schema without the table: nothing recorded
        return False


def taxed_provisions(conn: Connection, as_of: str) -> Decimal:
    """Return code 1009 on ``as_of``: the provisions recorded as taxed, standing then."""
    if not _has_rows(conn, "year_end_answers"):
        return _ZERO.quantize(_CENT)
    standing = provisions_standing(conn, as_of)
    return sum((p.amount for p in standing if p.tax == "taxed"), _ZERO).quantize(_CENT)


def taxed_receivable_write_downs(conn: Connection, as_of: str) -> Decimal:
    """The part of return code 1020 on ``as_of`` that comes from customer invoices."""
    if not _has_rows(conn, "receivable_write_downs"):
        return _ZERO.quantize(_CENT)
    standing = write_downs_standing(conn, as_of)
    return sum((w.amount for w in standing if w.tax_treatment == "taxed"), _ZERO).quantize(_CENT)


def recorded_write_down_entries(conn: Connection) -> frozenset[int]:
    """The entries komptine booked from a recorded decision on a customer invoice."""
    if not _has_rows(conn, "receivable_write_downs"):
        return frozenset()
    return frozenset(
        r["entry_id"]
        for r in conn.execute(
            "SELECT entry_id FROM receivable_write_downs WHERE entry_id IS NOT NULL"
        ).fetchall()
    )
