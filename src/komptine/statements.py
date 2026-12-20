"""Bank statements in two standard forms: CODA, and komptine's statement file.

* **CODA** — the Febelfin "coded statement of account", version 2 — is the format every
  Belgian bank delivers on request. :func:`parse_coda` reads it deterministically.
* **The statement file** (JSON, ``komptine-statement/1``) is how a statement that exists
  only as a PDF — from any bank, with a text layer or scanned — enters komptine: whoever
  reads the PDF (the agent keeping the books) writes the file, and
  :func:`parse_statement_file` checks every field. The format is in
  ``docs/playbook/03-bank.md``.

Both end in the same checks before anything is imported. :func:`check_statements`: each
statement's opening balance plus its movements gives its closing balance to the cent,
and consecutive statements of an account chain — each opens where the previous one
closed, on the same day and at the same balance, and their numbers follow.
:func:`plan_import` then sets the file against what the account already holds: a
statement held already passes only if the file reads it exactly as held (a different
reading is replaced on the human's decision, never silently), the chain continues the
statements imported earlier (``bank_statements``), and a period the account holds from
another export is refused. A misread or missing amount, a missing statement or a
second reading of the same statement cannot pass silently.

Every movement's ``bank_ref`` starts with its statement's key, which ends with ``:``
(``CODA-<closing date>-<statement>[-<coded number>]:``, ``STM-<closing date>[-<number>]:``)
— so the movements held for a statement are those whose reference starts with its key.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path

from komptine.branding import display_name
from komptine.db import Connection, Row
from komptine.exceptions import ValidationError
from komptine.utils import StructuredComm, looks_like_account_number

STATEMENT_FORMATS = ("coda", "statement")
STATEMENT_FILE_FORMAT = "komptine-statement/1"

#: How the ``bank_ref`` of a movement read from each source starts.
CODA_PREFIX = "CODA-"
STATEMENT_FILE_PREFIX = "STM-"

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Movement:
    """One movement of an account, as the statement gives it."""

    tx_date: str
    value_date: str | None
    amount: Decimal
    ref: str
    counterparty_name: str | None = None
    counterparty_account: str | None = None
    structured_comm: str | None = None
    free_comm: str | None = None
    raw: dict = field(default_factory=dict)

    @property
    def content(self) -> tuple:
        """What the movement says — compared with what the account holds under its ref."""
        return (
            self.ref,
            self.tx_date,
            self.value_date or self.tx_date,
            self.amount,
            self.counterparty_name,
            self.counterparty_account,
            self.structured_comm,
            self.free_comm,
        )

    @property
    def line(self) -> str:
        return _describe(self.tx_date, self.amount, self.counterparty_name, self.free_comm)


@dataclass(frozen=True)
class Statement:
    """One statement of one account: its balances and its movements.

    ``key`` names the statement among the account's statements; every movement's
    ``bank_ref`` starts with it. ``sequence`` is the number the next statement of the
    same source must follow (None: the statement carries none to check).
    ``imported_from`` is set on a statement the account holds from an earlier import.
    """

    account: str
    currency: str
    number: str
    opening_date: str
    opening_balance: Decimal
    closing_date: str
    closing_balance: Decimal
    movements: list[Movement]
    key: str
    sequence: int | None = None
    imported_from: str | None = None

    @property
    def source(self) -> str:
        return "coda" if self.key.startswith(CODA_PREFIX) else "statement"

    @property
    def label(self) -> str:
        label = f"statement {self.number} of {self.closing_date}"
        if not self.number:
            label = f"statement of {self.closing_date}"
        if self.imported_from:
            label += f" (held, imported from {self.imported_from})"
        return label

    @property
    def summary(self) -> str:
        return (
            f"{self.label}: {self.opening_balance} → {self.closing_balance},"
            f" {len(self.movements)} movement(s)"
        )

    @property
    def balances(self) -> tuple:
        return (self.opening_date, self.opening_balance, self.closing_date, self.closing_balance)


def _describe(on: str, amount: Decimal, counterparty: str | None, comm: str | None) -> str:
    return " ".join(str(part) for part in (on, amount, counterparty, comm) if part)


def ref_key(bank_ref: str | None) -> str:
    """The key of the statement a movement read from CODA or a statement file belongs to."""
    if not bank_ref or not bank_ref.startswith((CODA_PREFIX, STATEMENT_FILE_PREFIX)):
        return ""
    return bank_ref[: bank_ref.find(":") + 1]


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def normalise_account(value: str) -> str:
    return re.sub(r"\s", "", value).upper()


def iban_is_valid(value: str) -> bool:
    """ISO 13616 check digits: the rearranged number is 1 modulo 97."""
    iban = normalise_account(value)
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", iban):
        return False
    digits = "".join(str(int(ch, 36)) for ch in iban[4:] + iban[:4])
    return int(digits) % 97 == 1


def iban_from_belgian_bban(bban: str) -> str:
    """``BE`` + check digits + a Belgian 12-digit account number."""
    if not re.fullmatch(r"\d{12}", bban):
        raise ValidationError(f"not a Belgian account number: {bban!r}")
    check = 98 - int(bban + "111400") % 97  # B = 11, E = 14, check digits 00
    return f"BE{check:02d}{bban}"


# ---------------------------------------------------------------------------
# The checks every statement passes
# ---------------------------------------------------------------------------


def check_statements(statements: list[Statement], *, allow_gap: bool = False) -> None:
    """Each statement foots to the cent, and consecutive ones of an account chain.

    ``allow_gap`` accepts a missing statement between two of them — the human's
    decision, when it cannot be had. Statements that overlap, or a balance that does not
    carry over from one statement to the next, never pass.
    """
    keys: set[tuple[str, str, str]] = set()
    refs: set[str] = set()
    for st in statements:
        moved = sum((m.amount for m in st.movements), Decimal("0"))
        if st.opening_balance + moved != st.closing_balance:
            raise ValidationError(
                f"{st.account}, {st.label}: opening {st.opening_balance} + movements {moved}"
                f" = {st.opening_balance + moved}, but the closing balance is"
                f" {st.closing_balance} — a movement is missing or misread"
            )
        if (st.account, st.currency, st.key) in keys:
            raise ValidationError(
                f"{st.account}: {st.label} appears twice in the file"
                " (two statements of the same date without a number?)"
            )
        keys.add((st.account, st.currency, st.key))
        for m in st.movements:
            if m.ref in refs:
                raise ValidationError(
                    f"{st.account}: two movements would share the reference {m.ref}"
                    " (two statements of the same date without a number?)"
                )
            refs.add(m.ref)
    by_account: dict[tuple[str, str], list[Statement]] = {}
    for st in statements:
        by_account.setdefault((st.account, st.currency), []).append(st)
    for chain in by_account.values():
        for previous, following in pairwise(sorted(chain, key=_chain_order)):
            check_link(previous, following, allow_gap=allow_gap)


def _chain_order(st: Statement) -> tuple:
    return (st.opening_date, st.closing_date, st.sequence or 0)


def check_link(previous: Statement, following: Statement, *, allow_gap: bool) -> None:
    """``following`` continues ``previous``: it opens on the day ``previous`` closes, at
    the balance it closes at, and its number comes next.

    A statement file may open on the day after (many PDFs print the first day of the
    period as the opening date); CODA opens on the date of the previous balance.
    """
    if following.opening_date < previous.closing_date:
        raise ValidationError(
            f"{following.account}: {following.label} opens on {following.opening_date},"
            f" before {previous.label} closes on {previous.closing_date} — the two"
            " statements cover the same days (the same statement read twice, or numbered"
            " otherwise?). Nothing was imported."
        )
    gap = _gap(previous, following)
    if gap:
        if allow_gap:
            return
        raise ValidationError(
            f"{following.account}: {following.label} does not follow {previous.label}"
            f" ({gap}): a statement is missing between them. Nothing was imported."
            " Import the missing statement first. If it cannot be had, import again with"
            " --allow-gap (API: allow_gap=true); the movements of the missing statement"
            " then have to come from another export."
        )
    if previous.closing_balance != following.opening_balance:
        raise ValidationError(
            f"{following.account}, {following.label} opens at"
            f" {following.opening_balance} but {previous.label} closed at"
            f" {previous.closing_balance}: a statement is missing or misread"
        )


def _gap(previous: Statement, following: Statement) -> str | None:
    """Why ``following`` cannot be the statement after ``previous``, if it cannot."""
    continuations = {previous.closing_date}
    if following.source == "statement":
        day_after = date.fromisoformat(previous.closing_date) + timedelta(days=1)
        continuations.add(day_after.isoformat())
    if following.opening_date not in continuations:
        return (
            f"it opens on {following.opening_date}, the previous one closed on"
            f" {previous.closing_date}"
        )
    numbered = previous.sequence is not None and following.sequence is not None
    if (
        numbered
        and previous.source == following.source
        and following.sequence not in (previous.sequence + 1, 1)
    ):
        return f"it is number {following.sequence}, after number {previous.sequence}"
    return None


# ---------------------------------------------------------------------------
# What the account already holds
# ---------------------------------------------------------------------------

_HELD_COLUMNS = (
    "id, bank_ref, tx_date, booking_date, amount, counterparty_name, counterparty_account,"
    " structured_comm, free_comm, import_batch"
)


def _row_content(row: Row) -> tuple:
    return (
        row["bank_ref"],
        row["tx_date"],
        row["booking_date"],
        Decimal(row["amount"]),
        row["counterparty_name"],
        row["counterparty_account"],
        row["structured_comm"],
        row["free_comm"],
    )


def _row_line(row: Row) -> str:
    return _describe(
        row["tx_date"], Decimal(row["amount"]), row["counterparty_name"], row["free_comm"]
    )


@dataclass
class Holding:
    """What the account holds of one statement of the file."""

    statement: Statement
    record: Statement | None  # as recorded when it was imported
    rows: list[Row]  # its movements held

    @property
    def is_new(self) -> bool:
        return self.record is None and not self.rows

    @property
    def unlisted(self) -> list[Row]:
        """Held movements the file does not read the same."""
        read = {m.ref: m.content for m in self.statement.movements}
        return [r for r in self.rows if read.get(r["bank_ref"]) != _row_content(r)]

    @property
    def unheld(self) -> list[Movement]:
        """Movements of the file the account does not hold as the file reads them."""
        held = {r["bank_ref"]: _row_content(r) for r in self.rows}
        return [m for m in self.statement.movements if held.get(m.ref) != m.content]

    @property
    def differs(self) -> bool:
        if self.is_new:
            return False
        balances_differ = (
            self.record is not None and self.record.balances != self.statement.balances
        )
        return balances_differ or bool(self.unlisted) or bool(self.unheld)

    def explain(self) -> str:
        imported_from = self.record.imported_from if self.record else None
        if imported_from is None and self.rows:
            imported_from = self.rows[0]["import_batch"]
        lines = [
            f"{self.statement.account} already holds {self.statement.label}, imported from"
            f" {imported_from}, and this file reads it otherwise:"
        ]
        if self.record is not None and self.record.balances != self.statement.balances:
            held, read = self.record, self.statement
            lines.append(
                f"  held:      {held.opening_date} {held.opening_balance} →"
                f" {held.closing_date} {held.closing_balance}"
            )
            lines.append(
                f"  this file: {read.opening_date} {read.opening_balance} →"
                f" {read.closing_date} {read.closing_balance}"
            )
        lines += [f"  held:      {_row_line(r)}" for r in self.unlisted]
        lines += [f"  this file: {m.line}" for m in self.unheld]
        return "\n".join(lines)


@dataclass
class ImportPlan:
    """The statements of a file, set against what the account holds."""

    holdings: list[Holding]

    @property
    def replaced(self) -> list[Holding]:
        return [h for h in self.holdings if h.differs]

    @property
    def to_record(self) -> list[Statement]:
        """Statements whose record is written: the new ones and the replaced ones."""
        return [h.statement for h in self.holdings if h.is_new or h.differs]

    def status(self, st: Statement) -> str:
        holding = next(h for h in self.holdings if h.statement is st)
        if holding.is_new:
            return ""
        if holding.differs:
            return f" — replaces the held reading ({len(holding.unlisted)} movement(s) removed)"
        return " — held already, nothing to add"


def held_statements(
    conn: Connection, *, bank_account: str, currency: str, account: str
) -> dict[str, Statement]:
    """The statements of ``bank_account`` imported earlier, by key (movements not loaded)."""
    rows = conn.execute(
        "SELECT statement_key, number, sequence, opening_date, opening_balance,"
        " closing_date, closing_balance, import_batch FROM bank_statements"
        " WHERE bank_account = ? AND currency = ?",
        (bank_account, currency),
    ).fetchall()
    return {
        r["statement_key"]: Statement(
            account=account,
            currency=currency,
            number=r["number"],
            opening_date=r["opening_date"],
            opening_balance=Decimal(r["opening_balance"]),
            closing_date=r["closing_date"],
            closing_balance=Decimal(r["closing_balance"]),
            movements=[],
            key=r["statement_key"],
            sequence=r["sequence"],
            imported_from=r["import_batch"],
        )
        for r in rows
    }


def _held_movements(
    conn: Connection, statements: list[Statement], *, bank_account: str, currency: str
) -> dict[str, list[Row]]:
    """The movements the account holds under each statement's key."""
    by_key: dict[str, list[Row]] = {st.key: [] for st in statements}
    for prefix in (CODA_PREFIX, STATEMENT_FILE_PREFIX):
        days = [
            st.key[len(prefix) : len(prefix) + 10] for st in statements if st.key.startswith(prefix)
        ]
        if not days:
            continue
        # Every key starts with the statement's date: one range of references.
        rows = conn.execute(
            f"SELECT {_HELD_COLUMNS} FROM bank_transactions"
            " WHERE bank_account = ? AND currency = ? AND bank_ref >= ? AND bank_ref <= ?"
            " ORDER BY id",
            (bank_account, currency, prefix + min(days), prefix + max(days) + "~"),
        ).fetchall()
        for row in rows:
            key = ref_key(row["bank_ref"])
            if key in by_key:
                by_key[key].append(row)
    return by_key


def plan_import(
    conn: Connection,
    statements: list[Statement],
    *,
    bank_account: str,
    currency: str,
    allow_gap: bool,
    replace: bool,
) -> ImportPlan:
    """Set the statements of a file against what ``bank_account`` holds, or refuse.

    * A statement the account holds already is skipped when the file reads it exactly
      as held; read otherwise — another movement, amount, date, counterparty or
      communication, other balances — it is refused unless ``replace``, which is the
      human's decision that the file is the right reading.
    * The statements continue the chain of those imported earlier (``check_link``).
    * A period the account holds from another export is refused
      (:func:`check_not_held_elsewhere`).
    """
    account = statements[0].account
    records = held_statements(conn, bank_account=bank_account, currency=currency, account=account)
    held_rows = _held_movements(conn, statements, bank_account=bank_account, currency=currency)
    plan = ImportPlan([Holding(st, records.get(st.key), held_rows[st.key]) for st in statements])
    if plan.replaced and not replace:
        raise ValidationError(
            "\n".join(h.explain() for h in plan.replaced)
            + "\nNothing was imported. A statement is held once. If the held reading is"
            " right, correct the file. If the file is right, import it again with"
            ' --replace --reason "<why>" (API: replace=true and a reason): the held'
            " movements of the statement are replaced by the file's, provided none of"
            " them is booked, matched or annotated yet."
        )

    keys = {st.key for st in statements}
    combined = [(st, True) for st in statements] + [
        (record, False) for key, record in records.items() if key not in keys
    ]
    combined.sort(key=lambda pair: _chain_order(pair[0]))
    for (previous, previous_new), (following, following_new) in pairwise(combined):
        if previous_new or following_new:
            check_link(previous, following, allow_gap=allow_gap)

    check_not_held_elsewhere(
        conn,
        statements,
        known_keys=keys | set(records),
        bank_account=bank_account,
        currency=currency,
    )
    return plan


def check_not_held_elsewhere(
    conn: Connection,
    statements: list[Statement],
    *,
    known_keys: set[str],
    bank_account: str,
    currency: str,
) -> None:
    """Refuse a statement whose period the account already holds from another export.

    A statement lists every movement of its period. A movement the account holds
    strictly inside that period, not read from a statement it knows, comes from another
    export of the same movements — a CSV, the PDFs — and importing would store them
    twice. The first and the last day of a statement are shared with its neighbours:
    there, a movement held from another export is refused only when the file has one
    of the same date and amount (``bank.check_other_exports``).
    """
    held = conn.execute(
        "SELECT bank_ref, tx_date, amount, import_batch FROM bank_transactions"
        " WHERE bank_account = ? AND currency = ? AND tx_date > ? AND tx_date < ?"
        " ORDER BY tx_date, id",
        (
            bank_account,
            currency,
            min(st.opening_date for st in statements),
            max(st.closing_date for st in statements),
        ),
    ).fetchall()
    for row in held:
        if ref_key(row["bank_ref"]) in known_keys:
            continue
        for st in statements:
            if st.opening_date < row["tx_date"] < st.closing_date:
                raise ValidationError(
                    f"{bank_account} already holds a movement of {row['tx_date']}"
                    f" ({row['amount']}, {row['bank_ref']}, from {row['import_batch']})"
                    f" inside the period of {st.label}, which does not list it: it comes"
                    " from another export of the same movements, and importing would store"
                    " them twice. Nothing was imported — import each period from one export."
                )


def record_statements(
    conn: Connection,
    statements: list[Statement],
    *,
    bank_account: str,
    currency: str,
    import_batch: str,
) -> None:
    """Write (or rewrite, for a replaced reading) the record of each statement.

    A hundred statements per INSERT: a year of daily CODA is a few round trips to Turso.
    """
    for start in range(0, len(statements), 100):
        chunk = statements[start : start + 100]
        params: list = []
        for st in chunk:
            params += [
                bank_account,
                currency,
                st.key,
                st.number,
                st.sequence,
                st.opening_date,
                str(st.opening_balance),
                st.closing_date,
                str(st.closing_balance),
                len(st.movements),
                import_batch,
            ]
        conn.execute(
            "INSERT INTO bank_statements (bank_account, currency, statement_key, number,"
            " sequence, opening_date, opening_balance, closing_date, closing_balance,"
            " movements, import_batch) VALUES "
            + ", ".join(["(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"] * len(chunk))
            + " ON CONFLICT (bank_account, currency, statement_key) DO UPDATE SET"
            " number = excluded.number, sequence = excluded.sequence,"
            " opening_date = excluded.opening_date,"
            " opening_balance = excluded.opening_balance,"
            " closing_date = excluded.closing_date,"
            " closing_balance = excluded.closing_balance,"
            " movements = excluded.movements, import_batch = excluded.import_batch",
            params,
        )


def statement_rows(
    statements: list[Statement], *, bank_account: str, import_batch: str
) -> list[dict]:
    """Insert-ready ``bank_transactions`` rows for the movements of ``statements``."""
    rows = []
    for st in statements:
        for m in st.movements:
            rows.append(
                {
                    "bank_account": bank_account,
                    "tx_date": m.tx_date,
                    "booking_date": m.value_date or m.tx_date,
                    "amount": str(m.amount),
                    "currency": st.currency,
                    "counterparty_name": m.counterparty_name,
                    "counterparty_account": m.counterparty_account,
                    "structured_comm": m.structured_comm,
                    "free_comm": m.free_comm,
                    "bank_ref": m.ref,
                    "raw_data": json.dumps(m.raw, ensure_ascii=False, default=str),
                    "import_batch": import_batch,
                }
            )
    return rows


def load_statements(
    path: Path, fmt: str, bank_account: str, currency: str, *, allow_gap: bool = False
) -> list[Statement]:
    """The checked statements of ``bank_account`` in a CODA or statement file."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    if fmt == "coda":
        statements = parse_coda(text)
    elif fmt == "statement":
        statements = parse_statement_file(text)
    else:
        raise ValidationError(f"not a statement format: {fmt!r}")
    wanted = (normalise_account(bank_account), currency)
    selected = [st for st in statements if (st.account, st.currency) == wanted]
    if not selected:
        found = sorted({f"{st.account} ({st.currency})" for st in statements})
        raise ValidationError(
            f"{path.name} holds no statement of {bank_account} ({currency});"
            f" it holds: {', '.join(found)}"
        )
    check_statements(selected, allow_gap=allow_gap)
    return selected


# ---------------------------------------------------------------------------
# CODA (Febelfin, version 2)
# ---------------------------------------------------------------------------


def _coda_date(raw: str, line_no: int) -> str | None:
    if raw in ("000000", "      "):
        return None
    try:
        return datetime.strptime(raw, "%d%m%y").date().isoformat()
    except ValueError as exc:
        raise ValidationError(f"CODA line {line_no}: not a date {raw!r}") from exc


def _coda_amount(sign: str, digits: str, line_no: int) -> Decimal:
    if not digits.isdigit() or sign not in ("0", "1"):
        raise ValidationError(f"CODA line {line_no}: not an amount {sign}{digits!r}")
    value = Decimal(int(digits)) / 1000
    if value != value.quantize(_CENT):
        raise ValidationError(f"CODA line {line_no}: an amount with a third decimal ({value})")
    value = value.quantize(_CENT)
    return -value if sign == "1" else value


def _coda_account(structure: str, field_: str, line_no: int) -> tuple[str, str]:
    """``(account, currency)`` of a record 1, from its positions 6–42."""
    if structure == "0":  # Belgian account number
        try:
            return iban_from_belgian_bban(field_[0:12]), field_[13:16].strip()
        except ValidationError as exc:
            raise ValidationError(f"CODA line {line_no}: {exc}") from exc
    if structure in ("1", "2", "3"):  # foreign account number, Belgian IBAN, foreign IBAN
        width = 16 if structure == "2" else 34
        return normalise_account(field_[0:width]), field_[34:37].strip()
    raise ValidationError(f"CODA line {line_no}: unknown account structure {structure!r}")


def _counterparty_account(field_: str) -> str | None:
    """The counterparty's account of a record 2.3, from its positions 11–47."""
    if field_[12] == " ":  # a Belgian 12-digit account number
        bban = field_[0:12]
        if bban.isdigit() and bban.strip("0"):
            return iban_from_belgian_bban(bban)
        return None
    account = normalise_account(field_[0:34])
    return account if looks_like_account_number(account) else None


def _squash(text: str) -> str | None:
    return " ".join(text.split()) or None


def _globalisation(record: dict) -> int:
    return int(record["glob"]) if record["glob"].isdigit() else 0


@dataclass
class _Total:
    """A record that opens a globalisation: a total, followed by its details."""

    record: dict
    level: int
    details: list = field(default_factory=list)  # records, and the totals of lower levels


def _coda_leaves(group: list[dict]) -> list[dict]:
    """The records of one movement (one sequence number) that move the account.

    A record whose globalisation code is above 0 opens a globalisation of that level: a
    total, followed by its details. The standard (Febelfin CODA, §5.4) repeats the code on
    the last detail, which ends the globalisation; banks that do not end it there end it
    with the movement. A total stands for its details, which must add up to it; a total
    without details, or a plain movement, stands for itself.
    """
    main = group[0]
    if _globalisation(main) == 0:
        return [main]
    root = _Total(main, _globalisation(main))
    open_: list[_Total] = [root]
    for record in group[1:]:
        level = _globalisation(record)
        if not open_:
            raise ValidationError(
                f"CODA line {record['line_no']}: a detail after its globalisation ended"
            )
        if level and any(total.level == level for total in open_):
            open_[-1].details.append(record)  # the last detail: it ends the globalisation
            while open_ and open_[-1].level <= level:
                open_.pop()
        elif level:
            if level >= open_[-1].level:
                raise ValidationError(
                    f"CODA line {record['line_no']}: a globalisation of level {level} inside"
                    f" one of level {open_[-1].level}"
                )
            total = _Total(record, level)
            open_[-1].details.append(total)
            open_.append(total)
        else:
            open_[-1].details.append(record)
    return _expand(root)


def _expand(total: _Total) -> list[dict]:
    if not total.details:
        return [total.record]
    amounts = [d.record["amount"] if isinstance(d, _Total) else d["amount"] for d in total.details]
    added = sum(amounts, Decimal("0"))
    if added != total.record["amount"]:
        raise ValidationError(
            f"CODA line {total.record['line_no']}: the details add up to {added},"
            f" not to the total {total.record['amount']}"
        )
    leaves: list[dict] = []
    for detail in total.details:
        leaves.extend(_expand(detail) if isinstance(detail, _Total) else [detail])
    return leaves


def _coda_movement(r: dict, *, key: str, closing_date: str, paper: str) -> Movement:
    comm = r["comm"] + r.get("comm2", "") + r.get("comm3", "")
    structured = None
    if r["comm_flag"] == "1" and comm[0:3] in ("101", "102") and comm[3:15].isdigit():
        structured = StructuredComm(comm[3:15]).formatted
        free = _squash(comm[15:])
    elif r["comm_flag"] == "1":
        free = _squash(comm[3:])
    else:
        free = _squash(comm)
    name = r.get("cp_name") or None
    if name is None:
        for is_structured, info in r["info"]:
            if is_structured and info.startswith("001"):  # the counterparty's name
                name = _squash(info[3:73])
                break
    ref = f"{key}{r['seq']}"
    if r["detail"] != "0000":
        ref += f"-{r['detail']}"
    return Movement(
        tx_date=r["entry_date"] or r["value_date"] or closing_date,
        value_date=r["value_date"],
        amount=r["amount"],
        ref=ref,
        counterparty_name=name,
        counterparty_account=r.get("cp_account"),
        structured_comm=structured,
        free_comm=free,
        raw={
            "coda": {
                "statement": paper,
                "sequence": r["seq"],
                "detail": r["detail"],
                "bank_reference": r["bank_ref"] or None,
                "transaction_code": r["code"],
                "counterparty_bic": r.get("bic") or None,
                "client_reference": r.get("client_ref") or None,
                "information": [" ".join(text.split()) for _, text in r["info"]] or None,
            }
        },
    )


def _coda_statement(
    current: dict,
    records: list[dict],
    *,
    new_balance: Decimal | None,
    new_date: str | None,
    line_no: int,
) -> Statement:
    """The statement a record 1 opened, ended by its record 8 (or, empty, by the 9)."""
    paper, coded = current["paper"], current["coded"]
    seq_part = f"-{coded}" if coded else ""
    if not records:
        # A statement without movement keeps the date of the previous balance: the next
        # statement opens on it too (the standard, record 1 positions 59–64).
        if current["opening_date"] is None:
            raise ValidationError(f"CODA line {line_no}: a statement without any date")
        opening_date = closing_date = current["opening_date"]
        key = f"{CODA_PREFIX}{opening_date}-{paper}{seq_part}-empty:"
    else:
        if new_date is None:
            raise ValidationError(f"CODA line {line_no}: a new balance without its date")
        closing_date = new_date
        opening_date = current["opening_date"] or closing_date
        key = f"{CODA_PREFIX}{closing_date}-{paper}{seq_part}:"

    groups: list[list[dict]] = []
    for record in records:
        if record["detail"] == "0000":
            groups.append([record])
        elif groups and groups[-1][0]["seq"] == record["seq"]:
            groups[-1].append(record)
        else:
            raise ValidationError(
                f"CODA line {record['line_no']}: detail {record['detail']} without its movement"
            )
    return Statement(
        account=current["account"],
        currency=current["currency"],
        number=paper,
        opening_date=opening_date,
        opening_balance=current["opening_balance"],
        closing_date=closing_date,
        closing_balance=current["opening_balance"] if new_balance is None else new_balance,
        movements=[
            _coda_movement(r, key=key, closing_date=closing_date, paper=paper)
            for group in groups
            for r in _coda_leaves(group)
        ],
        key=key,
        sequence=int(coded) if coded else None,
    )


def _add_statement(statements: list[Statement], statement: Statement) -> None:
    # Unnumbered empty files sent on two days without movement read alike: the old
    # balance and its date do not change until the next movement. They are one statement.
    if not statement.movements and statement in statements:
        return
    statements.append(statement)


def parse_coda(text: str) -> list[Statement]:
    """Every statement of a CODA file (Febelfin version 2), in file order.

    A physical file holds one logical file per account and day: records 0, 1, 2–3, 8
    (4, free messages) and 9. A day without movement may come as an "empty file" of
    records 0, 1 and 9 only: a statement without movement, which still has to chain.
    """
    statements: list[Statement] = []
    current: dict | None = None
    records: list[dict] = []

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        if not raw_line.strip():
            continue
        line = raw_line.ljust(128)
        kind = line[0]
        if kind == "0":
            if line[127] != "2":
                raise ValidationError(
                    f"CODA line {line_no}: version {line[127]!r}; {display_name()} reads CODA"
                    " version 2"
                )
        elif kind == "4":  # a free message
            continue
        elif kind == "9":  # the trailer
            if current is not None:  # an empty file: records 0, 1 and 9
                if records:
                    raise ValidationError(
                        f"CODA line {line_no}: the statement ends without its new balance"
                        " (record 8)"
                    )
                _add_statement(
                    statements,
                    _coda_statement(current, [], new_balance=None, new_date=None, line_no=line_no),
                )
                current = None
        elif kind == "1":
            if current is not None:
                raise ValidationError(
                    f"CODA line {line_no}: a statement starts before the previous one ends"
                )
            account, currency = _coda_account(line[1], line[5:42], line_no)
            paper = line[2:5]
            if not re.fullmatch(r"[0-9 ]{3}", paper):
                raise ValidationError(f"CODA line {line_no}: not a statement number {paper!r}")
            coded = line[125:128]
            current = {
                "account": account,
                "currency": currency,
                "paper": paper,
                # The coded statement's number: +1 for each file, with or without
                # movement, from 001 each year (zeros when the bank does not number).
                "coded": coded if coded.isdigit() and int(coded) else "",
                "opening_balance": _coda_amount(line[42], line[43:58], line_no),
                "opening_date": _coda_date(line[58:64], line_no),
            }
            records = []
        elif current is None:
            raise ValidationError(f"CODA line {line_no}: a record {kind} outside any statement")
        elif kind == "2" and line[1] == "1":
            records.append(
                {
                    "line_no": line_no,
                    "seq": line[2:6],
                    "detail": line[6:10],
                    "bank_ref": line[10:31].strip(),
                    "amount": _coda_amount(line[31], line[32:47], line_no),
                    "value_date": _coda_date(line[47:53], line_no),
                    "code": line[53:61],
                    "comm_flag": line[61],
                    "comm": line[62:115],
                    "entry_date": _coda_date(line[115:121], line_no),
                    "glob": line[124],
                    "info": [],
                }
            )
        elif kind == "2" and line[1] in ("2", "3"):
            if not records or records[-1]["seq"] != line[2:6]:
                raise ValidationError(f"CODA line {line_no}: record 2.{line[1]} without its 2.1")
            if line[1] == "2":
                records[-1].update(
                    comm2=line[10:63], client_ref=line[63:98].strip(), bic=line[98:109].strip()
                )
            else:
                records[-1].update(
                    cp_account=_counterparty_account(line[10:47]),
                    cp_name=line[47:82].strip(),
                    comm3=line[82:125],
                )
        elif kind == "3" and line[1] in ("1", "2", "3"):
            # Information belongs to the last movement of its sequence number (record 3
            # detail numbers continue those of records 2, they do not repeat them).
            target = [r for r in records if r["seq"] == line[2:6]]
            if not target:
                raise ValidationError(f"CODA line {line_no}: information without its movement")
            info = target[-1]["info"]
            if line[1] == "1":
                info.append([line[39] == "1", line[40:113]])
            elif info:
                info[-1][1] += line[10:115] if line[1] == "2" else line[10:100]
        elif kind == "8":
            _add_statement(
                statements,
                _coda_statement(
                    current,
                    records,
                    new_balance=_coda_amount(line[41], line[42:57], line_no),
                    new_date=_coda_date(line[57:63], line_no),
                    line_no=line_no,
                ),
            )
            current = None
        else:
            raise ValidationError(f"CODA line {line_no}: unknown record {line[:2]!r}")

    if current is not None:
        raise ValidationError("CODA file ends inside a statement (no record 8)")
    if not statements:
        raise ValidationError("not a CODA file: no statement found")
    return statements


# ---------------------------------------------------------------------------
# The statement file (any bank's PDF, read into JSON)
# ---------------------------------------------------------------------------

_TOP_KEYS = {"format", "bank", "account", "statements"}
_STATEMENT_KEYS = {"number", "opening", "closing", "transactions"}
_TRANSACTION_KEYS = {
    "date",
    "value_date",
    "amount",
    "counterparty_name",
    "counterparty_iban",
    "structured_comm",
    "communication",
    "reference",
}


def _keys(where: str, obj: object, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(obj, dict):
        raise ValidationError(f"{where}: an object is expected")
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ValidationError(f"{where}: unknown field(s) {', '.join(unknown)}")
    missing = sorted(k for k in required if obj.get(k) in (None, ""))
    if missing:
        raise ValidationError(f"{where}: missing {', '.join(missing)}")
    return obj


def _money(where: str, value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValidationError(f'{where}: an amount like "-1234.56" is expected, not {value!r}')
    text = str(value).strip()
    if "," in text:
        raise ValidationError(f"{where}: {text!r} — write amounts with a dot, without separators")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValidationError(f"{where}: {text!r} is not an amount") from exc
    if not amount.is_finite() or amount != amount.quantize(_CENT):
        raise ValidationError(f"{where}: {text!r} is not an amount with at most two decimals")
    return amount.quantize(_CENT)


def _iso(where: str, value: object) -> str:
    text = str(value)
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError(text)
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValidationError(f"{where}: {value!r} is not a date YYYY-MM-DD") from exc


def _text(value: object) -> str | None:
    if value is None:
        return None
    return " ".join(str(value).split()) or None


def _statement_number(where: str, value: object) -> str:
    """The statement's number as printed, ``001`` and ``1`` alike."""
    number = re.sub(r"\s", "", str(value or ""))
    if ":" in number:
        raise ValidationError(f"{where}: a statement number cannot hold ':' ({value!r})")
    return str(int(number)) if number.isdigit() else number


def _movement_ref(key: str, identity: tuple, occurrence: int) -> str:
    """The reference of a movement read from a statement file: what it says, not where.

    A second reading of the same page gives the same references, whatever the order of
    its lines; ``occurrence`` keeps identical lines of one statement apart.
    """
    digest = hashlib.sha1("|".join(identity).encode("utf-8")).hexdigest()[:16]  # noqa: S324 (ref id, not security)
    return f"{key}{digest}-{occurrence}"


def parse_statement_file(text: str) -> list[Statement]:
    """The statements of a komptine statement file, every field checked."""
    try:
        data = json.loads(text, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"not a statement file (JSON): {exc}") from exc
    _keys("the file", data, _TOP_KEYS, {"format", "account", "statements"})
    if data["format"] != STATEMENT_FILE_FORMAT:
        raise ValidationError(
            f"the file: format {data['format']!r}; {display_name()} reads {STATEMENT_FILE_FORMAT!r}"
        )
    account = _keys("account", data["account"], {"iban", "currency"}, {"iban", "currency"})
    iban = normalise_account(str(account["iban"]))
    if not iban_is_valid(iban):
        raise ValidationError(f"account: {account['iban']!r} is not a valid IBAN")
    currency = str(account["currency"]).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValidationError(f"account: currency {account['currency']!r} is not an ISO code")
    if not isinstance(data["statements"], list) or not data["statements"]:
        raise ValidationError("statements: a non-empty list is expected")

    statements = []
    for s_index, raw_statement in enumerate(data["statements"], 1):
        where = f"statement {s_index}"
        st = _keys(where, raw_statement, _STATEMENT_KEYS, {"opening", "closing"})
        opening = _keys(
            f"{where}, opening", st["opening"], {"date", "balance"}, {"date", "balance"}
        )
        closing = _keys(
            f"{where}, closing", st["closing"], {"date", "balance"}, {"date", "balance"}
        )
        opening_date = _iso(f"{where}, opening date", opening["date"])
        closing_date = _iso(f"{where}, closing date", closing["date"])
        if closing_date < opening_date:
            raise ValidationError(f"{where}: it closes before it opens")
        number = _statement_number(f"{where}, number", st.get("number"))
        key = f"{STATEMENT_FILE_PREFIX}{closing_date}{f'-{number}' if number else ''}:"
        transactions = st.get("transactions") or []
        if not isinstance(transactions, list):
            raise ValidationError(f"{where}, transactions: a list is expected")
        movements = []
        seen: dict[tuple, int] = {}
        for t_index, raw_tx in enumerate(transactions, 1):
            t_where = f"{where}, transaction {t_index}"
            tx = _keys(t_where, raw_tx, _TRANSACTION_KEYS, {"date", "amount"})
            tx_date = _iso(f"{t_where}, date", tx["date"])
            if not opening_date <= tx_date <= closing_date:
                raise ValidationError(
                    f"{t_where}: {tx_date} is outside the statement"
                    f" ({opening_date} → {closing_date})"
                )
            counterparty = None
            if tx.get("counterparty_iban"):
                counterparty = normalise_account(str(tx["counterparty_iban"]))
                if not iban_is_valid(counterparty):
                    raise ValidationError(
                        f"{t_where}: {tx['counterparty_iban']!r} is not a valid IBAN (misread?)"
                    )
            structured = None
            if tx.get("structured_comm"):
                parsed = StructuredComm.parse(str(tx["structured_comm"]))
                if parsed is None or not parsed.is_valid:
                    raise ValidationError(
                        f"{t_where}: {tx['structured_comm']!r} is not a valid structured"
                        " communication (misread?)"
                    )
                structured = parsed.formatted
            value_date = None
            if tx.get("value_date"):
                value_date = _iso(f"{t_where}, value date", tx["value_date"])
            amount = _money(f"{t_where}, amount", tx["amount"])
            name = _text(tx.get("counterparty_name"))
            communication = _text(tx.get("communication"))
            identity = (
                tx_date,
                str(amount),
                name or "",
                counterparty or "",
                structured or "",
                communication or "",
            )
            occurrence = seen.get(identity, 0)
            seen[identity] = occurrence + 1
            movements.append(
                Movement(
                    tx_date=tx_date,
                    value_date=value_date,
                    amount=amount,
                    ref=_movement_ref(key, identity, occurrence),
                    counterparty_name=name,
                    counterparty_account=counterparty,
                    structured_comm=structured,
                    free_comm=communication,
                    raw={
                        "statement_file": {
                            "bank": _text(data.get("bank")),
                            "statement": number or None,
                            "reference": _text(tx.get("reference")),
                        }
                    },
                )
            )
        statements.append(
            Statement(
                account=iban,
                currency=currency,
                number=number,
                opening_date=opening_date,
                opening_balance=_money(f"{where}, opening balance", opening["balance"]),
                closing_date=closing_date,
                closing_balance=_money(f"{where}, closing balance", closing["balance"]),
                movements=movements,
                key=key,
                sequence=int(number) if number.isdigit() and int(number) else None,
            )
        )
    return statements
