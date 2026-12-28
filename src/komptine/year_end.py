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

**An answer is computed from the books as they stand.** Its entry is the difference
between what the human states and what the accounts carry, so an answer a later year
rests on never changes under it: the later answer is withdrawn first, and nothing
changes under a later closed year. The first provisions answer of books that already
carry a provision says how much of it was among the taxed reserves at the start
(:func:`set_provisions`), or what an earlier year taxed would be taxed again.

See ``design/year-end.md``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from komptine.company import is_sole_proprietor
from komptine.db import Connection, sql_money_sum
from komptine.exceptions import ValidationError
from komptine.exercise import load_closing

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

#: When a company's provision is exempt. komptine never judges it: the human states the
#: treatment with its basis, and what asks for it says this.
EXEMPT_PROVISION = (
    "A company's provision is exempt only when it comes from an obligation the company"
    " contracted, or from a legal or regulatory obligation other than accounting law (art."
    " 194 CIR92), meets art. 48 CIR92 and art. 24 to 27 AR/CIR92, and is listed on form"
    " 204.3: a repair that is only planned is not"
)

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
    """The closing date of ``year``, refused when the year or a later one is closed.

    An answer books an entry on the closing date: the balances it leaves are the ones
    every later year starts from, so it never moves under a later closed year.
    """
    from komptine.open_items import closing_span
    from komptine.year_close import check_year_closed, year_lock

    _start, closing = closing_span(conn, year)
    check_year_closed(conn, year)
    later = conn.execute(
        "SELECT year FROM year_snapshots WHERE year > ? AND superseded_at IS NULL ORDER BY year",
        (year,),
    ).fetchall()
    for row in later:
        lock = year_lock(conn, row["year"])
        if lock:
            raise ValidationError(
                f"{row['year']} is {lock} and starts from the balances {year} closes with:"
                f" nothing of the closing of {year} changes until {row['year']} is reopened"
            )
    return closing


def _no_later_answer(conn: Connection, year: int, question: str) -> None:
    """Refuse to change or withdraw an answer a later year's answer was computed from."""
    row = conn.execute(
        "SELECT MIN(year) AS year FROM year_end_answers WHERE question = ? AND year > ?",
        (question, year),
    ).fetchone()
    if row is not None and row["year"] is not None:
        later = row["year"]
        raise ValidationError(
            f"The {question} answer of {later} is on record, and its entry is the difference"
            f" with the books as {year} left them: withdraw it first (komptine year-end clear"
            f" --year {later} --{question}), change {year}, then record {later} again"
        )


def _no_later_decision(conn: Connection, document_id: str, year: int) -> None:
    """The same for one invoice's write-down: a later year's decision rests on this one."""
    row = conn.execute(
        "SELECT MIN(year) AS year FROM receivable_write_downs WHERE document_id = ? AND year > ?",
        (document_id, year),
    ).fetchone()
    if row is not None and row["year"] is not None:
        later = row["year"]
        raise ValidationError(
            f"The write-down of {later} on {document_id} is on record, and its entry is the"
            f" change since {year}: withdraw that decision first (komptine year-end clear --year"
            f" {later} --write-down {document_id}), change {year}, then record {later} again"
        )


def _balance(
    conn: Connection,
    prefixes: tuple[str, ...],
    through: str,
    *,
    credit: bool,
    without: int | None = None,
) -> Decimal:
    """The balance of the accounts under ``prefixes`` on ``through``. ``credit`` gives
    a liability its natural sign; ``without`` leaves one entry out (the one a new
    answer replaces)."""
    plus, minus = ("jel.credit", "jel.debit") if credit else ("jel.debit", "jel.credit")
    like = " OR ".join("jel.account_code LIKE ?" for _ in prefixes)
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum(plus, minus=minus)}, 0) AS balance "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE ({like}) AND je.entry_date <= ? AND je.id IS NOT ?",
        (*(f"{p}%" for p in prefixes), through, without),
    ).fetchone()
    return Decimal(str(row["balance"])).quantize(_CENT)


def _stock_balance(
    conn: Connection, account: str, through: str, *, without: int | None = None
) -> Decimal:
    """The stock of one family on ``through``, its write-down contra (30 9 … 34 9) left out."""
    family = account[:2]
    return _balance(conn, (family,), through, credit=False, without=without) - _balance(
        conn, (family + "9",), through, credit=False, without=without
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
    _no_later_answer(conn, year, question)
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
    eve = _eve(start)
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
        ValidationError: no username or basis, an unknown kind, a stock standing
            in the books that the answer does not mention (give it a count, 0
            included: komptine never empties a stock account unasked), or a later
            year whose stock is on record or whose books are closed.
    """
    from komptine.journal import JournalEntryLine

    who, why = _who_and_basis("recording the stock", username, basis)
    closing = _open_exercise(conn, year)
    _no_later_answer(conn, year, "stock")
    counted = {}
    for kind, value in (counts or {}).items():
        if kind not in STOCK_KINDS:
            raise ValidationError(
                f"Unknown kind of stock {kind!r}: one of {', '.join(STOCK_KINDS)}"
            )
        counted[kind] = _money(value, f"stock of {kind}")
    previous = get_answer(conn, year, "stock")
    replaced = previous.entry_id if previous else None
    for kind, (account, _variation) in STOCK_KINDS.items():
        booked = _stock_balance(conn, account, closing, without=replaced)
        if kind not in counted and booked != _ZERO:
            raise ValidationError(
                f"The books carry {booked} of {kind} (class {account[:2]}) on {closing}:"
                f" give its count, 0 if nothing is left"
            )
    # Only an answer that will be recorded adds its accounts to the chart.
    _ensure_accounts(conn, {a for kind in counted for a in STOCK_KINDS[kind]})
    try:
        _drop_entry(conn, replaced, who, f"stock of {year} recorded again")
        lines = []
        for kind, (account, variation) in STOCK_KINDS.items():
            if kind not in counted:
                continue
            change = counted[kind] - _stock_balance(conn, account, closing)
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


def _text(raw: dict, key: str) -> str:
    """The text ``raw`` gives for ``key``: empty when absent or null, never another type.

    A JSON ``null`` read as text would be the word « None », and pass for a basis.
    """
    value = raw.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValidationError(f"A provision's {key} is text: {value!r} is not text")
    return value.strip()


def _provision(raw: dict, *, books_only: bool) -> Provision:
    kind = _text(raw, "kind")
    if kind not in PROVISION_KINDS:
        raise ValidationError(
            f"Unknown kind of provision {kind!r}: one of {', '.join(PROVISION_KINDS)}"
        )
    label = _text(raw, "label")
    if not label:
        raise ValidationError("A provision needs a label: the risk or charge it covers")
    amount = _money(raw.get("amount"), f"provision « {label} »")
    tax = _text(raw, "tax")
    tax_basis = _text(raw, "tax_basis")
    if books_only:
        if tax or tax_basis:
            raise ValidationError("Omit tax and tax_basis for a sole proprietor's provisions")
        return Provision(kind, label, amount, "", "")
    if amount > _ZERO and (tax not in TAX_TREATMENTS or not tax_basis):
        raise ValidationError(
            f"Provision « {label} »: say how it is taxed (exempt or taxed) and on what basis."
            f" {EXEMPT_PROVISION}; otherwise it is taxed"
        )
    return Provision(kind, label, amount, tax if amount > _ZERO else "", tax_basis)


def provisions_of(answer: Answer | None) -> tuple[Provision, ...]:
    if answer is None:
        return ()
    books_only = answer.answer.get("books_only") is True
    return tuple(_provision(item, books_only=books_only) for item in answer.answer.get("items", ()))


def provisions_opening(conn: Connection, year: int) -> Decimal | None:
    """The provisions the first answer must account for: what the books carried the
    day before the exercise ending in ``year`` began, when no earlier answer covers
    them. None when an earlier answer exists or the books opened with none.

    The opening entry counts whatever its date, as in the return's own opening
    balances (``biztax._booked_balance``).
    """
    from komptine.biztax import _booked_balance
    from komptine.open_items import closing_span

    if _earlier_provisions(conn, year) is not None:
        return None
    start, _closing = closing_span(conn, year)
    eve = _eve(start)
    balance = sum(
        (
            _booked_balance(conn, prefix, eve)
            for _account, prefixes, _charge, _reversal in PROVISION_KINDS.values()
            for prefix in prefixes
        ),
        _ZERO,
    ).quantize(_CENT)
    return balance if balance != _ZERO else None


def _earlier_provisions(conn: Connection, year: int) -> int | None:
    """The latest year before ``year`` whose provisions are on record."""
    row = conn.execute(
        "SELECT MAX(year) AS year FROM year_end_answers WHERE question = 'provisions' AND year < ?",
        (year,),
    ).fetchone()
    return row["year"] if row is not None else None


def _opening_statement(conn: Connection, year: int, taxed, basis: str | None) -> dict | None:
    """What the answer of ``year`` records about the provisions the books opened with."""
    why = (basis or "").strip()
    given = taxed is not None or bool(why)
    earlier = _earlier_provisions(conn, year)
    if earlier is not None and given:
        raise ValidationError(
            f"The provisions answer of {earlier} is on record: the exercise ending in {year}"
            " starts from it and takes no opening statement"
        )
    balance = provisions_opening(conn, year)
    if balance is None:
        if given:
            raise ValidationError(
                f"The books open the exercise ending in {year} with no provision: there is"
                " nothing to state about its opening"
            )
        return None
    if taxed is None:
        raise ValidationError(
            f"The books open the exercise ending in {year} with provisions of {balance} that"
            " no earlier answer covers: say how much of them stood among the taxed reserves"
            " on that day (--opening-taxed: the code 1009 of the last return filed; 0 when"
            " they were exempt, form 204.3) and what that rests on (--opening-basis)."
            " Without it, a provision taxed the year it was booked would be taxed again"
        )
    amount = _money(taxed, "the taxed part of the opening provisions")
    if not why:
        raise ValidationError(
            "The taxed part of the opening provisions needs its basis (--opening-basis): the"
            " return or the form 204.3 it is read from"
        )
    if amount > balance:
        raise ValidationError(
            f"The taxed part ({amount}) exceeds the provisions the books open with ({balance})"
        )
    return {"balance": str(balance), "taxed": str(amount), "basis": why}


def set_provisions(
    conn: Connection,
    year: int,
    *,
    items: list[dict] | None,
    basis: str,
    username: str,
    opening_taxed: Decimal | None = None,
    opening_basis: str | None = None,
) -> Answer:
    """Record the provisions standing on the closing date of ``year`` and book them.

    ``items`` lists every provision still needed (kind, label, amount, tax,
    tax_basis), the ones carried over from earlier years included; ``None`` states
    that none is needed. Each provision account is brought to the total of its
    kind by one entry on the closing date: an addition through 6350 / 6360 / 6370
    / 6380, a use or reversal through 6351 / 6361 / 6371 / 6381. A new answer for
    the same year replaces the previous one and its entry.

    **Books that already carry a provision.** The first answer of books that open
    the exercise with a provision (:func:`provisions_opening`) states how much of it
    stood among the taxed reserves that day (``opening_taxed``, 0 when it was
    exempt) and what that rests on (``opening_basis``). It is where the taxed
    reserve starts: without it a provision taxed the year it was booked would enter
    the base again, and its reversal would never give that tax back.

    A sole proprietor records the same accounting amounts without a tax decision
    on either the opening or the closing provisions.

    Raises:
        ValidationError: no username or basis, an item without label, amount, tax
            treatment or tax basis, a provision standing in the books that the
            answer does not mention (give that kind an amount, 0 to reverse it), an
            opening statement missing, beyond the opening balance or given where
            none is due, or a later year whose provisions are on record or whose
            books are closed.
    """
    from komptine.journal import JournalEntryLine

    who, why = _who_and_basis("recording the provisions", username, basis)
    closing = _open_exercise(conn, year)
    _no_later_answer(conn, year, "provisions")
    books_only = is_sole_proprietor(conn)
    listed = [_provision(item, books_only=books_only) for item in (items or [])]
    totals: dict[str, Decimal] = {}
    for item in listed:
        totals[item.kind] = totals.get(item.kind, _ZERO) + item.amount
    needed = set()
    for kind in totals:
        account, _prefixes, charge, reversal = PROVISION_KINDS[kind]
        needed |= {account, charge, reversal}
    previous = get_answer(conn, year, "provisions")
    replaced = previous.entry_id if previous else None
    for kind, (account, prefixes, _charge, _reversal) in PROVISION_KINDS.items():
        booked = _balance(conn, prefixes, closing, credit=True, without=replaced)
        if kind not in totals and booked != _ZERO:
            raise ValidationError(
                f"The books carry a provision of {booked} for {kind} ({account}) on"
                f" {closing}: list it with its amount, 0 if it is no longer needed"
            )
    if books_only:
        if opening_taxed is not None or opening_basis:
            raise ValidationError("Omit the opening tax statement for a sole proprietor")
        opening = None
    else:
        opening = _opening_statement(conn, year, opening_taxed, opening_basis)
    # Only an answer that will be recorded adds its accounts to the chart.
    _ensure_accounts(conn, needed)
    try:
        _drop_entry(conn, replaced, who, f"provisions of {year} recorded again")
        lines = []
        for kind, (account, prefixes, charge, reversal) in PROVISION_KINDS.items():
            if kind not in totals:
                continue
            change = totals[kind] - _balance(conn, prefixes, closing, credit=True)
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
        if opening is not None:
            answer["opening"] = opening
        # "None" with no opening provision needs no tax decision in either
        # mode. Keep that answer usable after a legal form correction.
        if books_only and (listed or provisions_opening(conn, year) is not None):
            answer["books_only"] = True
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
        (_closed_through(conn, as_of),),
    ).fetchone()
    if row is None or row["year"] is None:
        return ()
    return provisions_of(get_answer(conn, row["year"], "provisions"))


def provisions_at(
    conn: Connection, as_of: str, *, opening: bool = False
) -> tuple[Decimal, Decimal] | None:
    """(total, taxed part) of the provisions on record on ``as_of``; None without a record.

    From the latest answer whose closing date is on or before that day. ``opening``
    asks for the position an exercise *starts* from: on the eve of the first answered
    exercise, and on that day only, it is what that answer states the books opened
    with. The same day read as the *end* of the exercise before, and every earlier
    day, has no record: nothing says how the provisions moved before the first
    answer, so no earlier year shows one or sees its tax base move when the first
    answer is recorded.
    """
    if not _has_rows(conn, "year_end_answers"):
        return None
    standing = provisions_standing(conn, as_of)
    covered = conn.execute(
        "SELECT 1 FROM year_end_answers WHERE question = 'provisions' AND year <= ? LIMIT 1",
        (_closed_through(conn, as_of),),
    ).fetchone()
    if covered is not None:
        return (
            sum((p.amount for p in standing), _ZERO).quantize(_CENT),
            sum((p.amount for p in standing if p.tax == "taxed"), _ZERO).quantize(_CENT),
        )
    if not opening:
        return None
    first = conn.execute(
        "SELECT MIN(year) AS year FROM year_end_answers WHERE question = 'provisions'"
    ).fetchone()
    if first is None or first["year"] is None:
        return None
    from komptine.open_items import closing_span

    start, _closing = closing_span(conn, first["year"])
    if as_of[:10] != _eve(start):
        return None
    stated = get_answer(conn, first["year"], "provisions").answer.get("opening")
    if stated is None:
        return None
    return Decimal(stated["balance"]), Decimal(stated["taxed"])


def _eve(start: str) -> str:
    """The day before the exercise that starts on ``start``: the previous closing date."""
    return (date.fromisoformat(start) - timedelta(days=1)).isoformat()


def _closed_through(conn: Connection, as_of: str) -> int:
    """The last exercise whose closing date is on or before ``as_of``."""
    closing = load_closing(conn)
    year = closing.year_of(as_of[:10])
    return year if closing.end(year) == as_of[:10] else year - 1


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
        (_closed_through(conn, as_of),),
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
    amount needs its tax treatment (``exempt`` or ``taxed``) and its basis, except
    for a sole proprietor, who records the amount and reason alone.

    Raises:
        ValidationError: no username or reason, the invoice is not a customer
            invoice booked unpaid, the amount exceeds what was open at the closing
            date, a positive amount comes without tax treatment and basis, or a
            later year holds a decision on this invoice or is closed.
    """
    from komptine.audit import log_audit
    from komptine.journal import JournalEntryLine, create_journal_entry
    from komptine.open_items import open_items

    who, why = _who_and_basis("recording a write-down", username, reason)
    closing = _open_exercise(conn, year)
    _no_later_decision(conn, document_id, year)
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
    if is_sole_proprietor(conn):
        if treatment or tax_why:
            raise ValidationError("Omit the tax treatment and its basis for a sole proprietor")
        treatment = "none"
    elif standing > _ZERO and (treatment not in TAX_TREATMENTS or not tax_why):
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
    _no_later_decision(conn, document_id, year)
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
        w.document_id
        for w in write_downs_standing(conn, load_closing(conn).end(year - 1))
        if w.amount > _ZERO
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


def recorded_entry_hold(conn: Connection, entry_id: int) -> str | None:
    """Why entry ``entry_id`` is not deleted or rewritten by hand, when an answer owns it.

    The entry was booked from a recorded answer. Deleted alone, the answer would
    stand: a taxed provision or write-down still added to the tax base, a stock
    still answered, with nothing in the books. The answer is recorded again or
    withdrawn, and its entry follows.
    """
    from komptine.db import OperationalError

    try:
        answer = conn.execute(
            "SELECT year, question FROM year_end_answers WHERE entry_id = ?", (entry_id,)
        ).fetchone()
        decision = conn.execute(
            "SELECT document_id, year FROM receivable_write_downs WHERE entry_id = ?",
            (entry_id,),
        ).fetchone()
    except OperationalError:  # a hand-built schema without the tables: nothing recorded
        return None
    if answer is not None:
        year, question = answer["year"], answer["question"]
        return (
            f"Entry {entry_id} was booked from the {question} answer of {year}: record that"
            f" answer again (komptine year-end set-{question} --year {year}) or withdraw it"
            f" (komptine year-end clear --year {year} --{question}), and its entry follows"
        )
    if decision is not None:
        year, document_id = decision["year"], decision["document_id"]
        return (
            f"Entry {entry_id} was booked from the write-down decision of {year} on document"
            f" {document_id}: record it again (komptine year-end write-down {document_id}"
            f" --year {year}) or withdraw it (komptine year-end clear --year {year}"
            f" --write-down {document_id}), and its entry follows"
        )
    return None


def require_corporate_answers(conn: Connection) -> None:
    """A form correction must never turn an absent tax decision into an exemption."""
    provisions = conn.execute(
        "SELECT year FROM year_end_answers WHERE question = 'provisions' "
        "AND json_extract(answer, '$.books_only') = 1 ORDER BY year DESC LIMIT 1"
    ).fetchone()
    if provisions:
        raise ValidationError(
            f"The {provisions['year']} provisions were recorded without corporate tax decisions."
            " Use komptine year-end clear --provisions before switching from PP, then record"
            " the provisions again with their tax treatment."
        )
    for row in conn.execute(
        "SELECT year, document_id, amount FROM receivable_write_downs "
        "WHERE tax_treatment = 'none' ORDER BY year DESC"
    ):
        if Decimal(row["amount"]) > _ZERO:
            raise ValidationError(
                f"The {row['year']} write-down on {row['document_id']} has no tax treatment."
                " Use komptine year-end clear --write-down before switching from PP, then"
                " record the write-down again with its tax treatment."
            )


def taxed_provisions(conn: Connection, as_of: str, *, opening: bool = False) -> Decimal:
    """Return code 1009 on ``as_of``: the provisions recorded as taxed, standing then.

    ``opening``: the day is read as the start of an exercise (:func:`provisions_at`).
    """
    recorded = provisions_at(conn, as_of, opening=opening)
    return (recorded[1] if recorded else _ZERO).quantize(_CENT)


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
