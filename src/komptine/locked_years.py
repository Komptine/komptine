"""A locked year keeps the figures of its snapshot: the one judge its writers share.

A year closed or BNB-filed is the record of its accounts. Most of what its figures
read carries a date in that year, and a guard on that date. The rest reaches it
sideways: the VAT of an invoice through the entry of a later payment, the shares of
a payment booked on several accounts, a setting or a tax decision the provision is
computed from. Each of those was once found by its own bug.

This module does not list the paths. :func:`hold` asks the integrity check, before
and after a write, what differs between a locked year and its snapshot, and undoes
the write when it added or changed a difference. A write that only removes
differences passes: it brings the year back to its snapshot.

A filed ISoc return is judged too, by its own figures: a deposited year whose provision
is recorded (``filed_provision``) keeps its accounts whatever its tax computation does, so
the snapshot cannot see its return change. For each exercise among the watched years whose
return is filed, the official codes of its fill sheet are read before and after the write
(:func:`_return_figures`), and a write that moves one is undone and refused the same way,
with the way out: withdraw that return first, the later returns before the earlier ones.
A return the write itself withdrew is no longer filed, and is not judged.

It costs two integrity checks for each year it watches, and two fill sheets for each filed
return among them, so a writer on a busy path
names the years its rows can reach (:func:`years_read_through`): the hold then runs
only when one of them, or a later year, is locked. A year's balances open the next:
what reaches a year reaches every locked year after it. A writer of a setting watches
every locked year.
"""

from __future__ import annotations

import functools
import itertools
import json
import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager

from komptine.branding import display_name
from komptine.db import Connection, OperationalError
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import load_closing

logger = logging.getLogger("komptine.locked_years")

_SAVEPOINTS = itertools.count(1)

#: What a refused tax decision on a deposited year is told: the deposit keeps its own
#: provision once it is recorded, and the difference then goes to a later exercise.
FILED_PROVISION_WAY_OUT = (
    "Record the provision the deposited accounts carry first "
    "(`komptine biztax set-filed-provision`): the exercise then keeps it, and the "
    "difference goes to the first exercise not filed. Or withdraw the BNB filing."
)


class _Held:
    """The connection a held write uses: its commits wait for the judge."""

    def __init__(self, conn: Connection, years: frozenset[int], *, every: bool) -> None:
        self._conn = conn
        self._years = years
        self._every = every
        self._live = True
        self._commit_asked = False
        self._rolled_back = False

    def commit(self) -> None:
        if self._live:
            self._commit_asked = True
        else:
            self._conn.commit()

    def rollback(self) -> None:
        if self._live:
            self._rolled_back = True  # the savepoint is gone with the transaction
        self._conn.rollback()

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def judges(self, years: frozenset[int] | None) -> bool:
        """Whether this hold already judges ``years`` (``None``: every locked year)."""
        if not self._live or self._rolled_back:
            return False
        return self._every or (years is not None and years <= self._years)


_DATES_READ_SQL = """
WITH tx(id) AS (
    SELECT value FROM json_each(?)
    UNION SELECT bank_transaction_id FROM journal_entries
        WHERE id IN (SELECT value FROM json_each(?)) AND bank_transaction_id IS NOT NULL
    UNION SELECT bank_transaction_id FROM allocations
        WHERE document_id IN (SELECT value FROM json_each(?))
), entry(id) AS (
    SELECT value FROM json_each(?)
    UNION SELECT entry_id FROM entry_document_links
        WHERE document_id IN (SELECT value FROM json_each(?))
    UNION SELECT id FROM journal_entries WHERE bank_transaction_id IN (SELECT id FROM tx)
)
SELECT document_date AS day FROM documents
    WHERE id IN (SELECT value FROM json_each(?))
UNION SELECT entry_date FROM journal_entries WHERE id IN (SELECT id FROM entry)
UNION SELECT vat_date FROM entry_document_links
    WHERE entry_id IN (SELECT id FROM entry)
UNION SELECT d.document_date FROM allocations a
    JOIN documents d ON d.id = a.document_id AND d.is_void = 0
    WHERE a.bank_transaction_id IN (SELECT id FROM tx)
UNION SELECT je.entry_date FROM bank_transaction_implied_vat iv
    JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id
    WHERE iv.source_bank_transaction_id IN (SELECT id FROM tx)
"""


def years_read_through(
    conn: Connection,
    *,
    bank_tx_ids: Iterable[int] = (),
    entry_ids: Iterable[int] = (),
    document_ids: Iterable[str] = (),
) -> frozenset[int]:
    """Every year whose figures read the entries these rows sit on, in one query.

    An entry is read by its own year, by the year of each document allocated to its
    bank transaction (the document's date), by the year of each of its direct links
    (``vat_date``), and by the year of each entry that takes implied VAT from its
    bank transaction. A document is read by its own year too, and through every
    entry it is attached to. Locked or not: the caller hands the result to
    :func:`hold`, which watches the locked years from the earliest of them on.
    """
    transactions = json.dumps(sorted(set(bank_tx_ids)))
    entries = json.dumps(sorted(set(entry_ids)))
    documents = json.dumps(sorted(set(document_ids)))
    rows = conn.execute(
        _DATES_READ_SQL, (transactions, entries, documents, entries, documents, documents)
    ).fetchall()
    closing = load_closing(conn)
    return frozenset(closing.year_of(r[0]) for r in rows if r[0] and str(r[0])[:4].isdigit())


def _differences(conn: Connection, year: int) -> dict:
    """What differs now between ``year`` and its snapshot, by section and account or grid.

    Waived or not. A waiver the integrity check lists for the record, with no
    difference under it today, is left out: it holds the figures of the day it was
    written, and counting it would let a write bring that very difference back.
    """
    from komptine.year_close import integrity_check

    result = integrity_check(conn, year)
    live = (*result["diffs"], *(d for d in result["waived_diffs"] if d["live"]))
    return {
        (d["section"], d["account_or_grid"]): (str(d["computed_value"]), str(d["snapshot_value"]))
        for d in live
    }


def _deposited_exercises(conn: Connection) -> dict[int, tuple[int, ...]]:
    """Each BNB-filed exercise, by the year its deposit is recorded under: its years."""
    from komptine.biztax import _pnl_year_group_map

    groups = _pnl_year_group_map(conn)
    return {
        int(r["year"]): groups.get(int(r["year"]), (int(r["year"]),))
        for r in conn.execute("SELECT year FROM annual_filings WHERE bnb_filed_at IS NOT NULL")
    }


def _judge_deposits(conn: Connection, before: dict[int, tuple[int, ...]], action: str) -> None:
    """A deposit that still stands keeps the years it was deposited with.

    A long first exercise is read through ``pnl_year_groups``: taking a year out of it,
    or adding one, changes the deposited accounts while no year's own snapshot moves,
    and a year taken out is no longer locked, so it reads as if the write had reopened
    it (after depositing 2023-2024, removing the grouping took 2023's sales out of the
    deposited turnover, the integrity check clean).
    """
    now = _deposited_exercises(conn)
    for year, members in sorted(before.items()):
        if year in now and now[year] != members:
            was = "-".join(str(y) for y in (members[0], members[-1])) if members else str(year)
            raise ValidationError(
                f"{action} would change the years of the exercise deposited under {year} "
                f"({was}): a deposit keeps the years it was filed with. Withdraw the BNB "
                "filing first."
            )


class _Unfrozen(dict):
    """A locked year read as its figures are before the write, not as its differences
    from a snapshot: one with no snapshot of its own, or one whose VAT cannot be
    computed now (``with_vat`` false), judged by its accounts."""

    def __init__(self, figures: dict, *, with_vat: bool = True) -> None:
        super().__init__(figures)
        self.with_vat = with_vat


def _year_figures(conn: Connection, year: int, *, with_vat: bool = True) -> dict:
    """``year``'s figures as they read now: its result by account, its balance sheet at
    its end, the grids of its quarters' VAT returns (``with_vat``).

    What a locked year with no snapshot of its own is judged by: a year of a long
    first exercise, whose deposit and snapshot are its last year's. That snapshot
    does not hold the earlier year's own lines (moving 100 from 700 to 740 in it
    changes the deposited turnover) nor its quarters (a document of the earlier year
    reads in its own quarter).
    """
    from komptine.reports import balance_sheet, profit_and_loss
    from komptine.vat import compute_vat_return

    closing = load_closing(conn)
    start, end = closing.bounds(year)
    pnl = profit_and_loss(conn, start, end)
    figures = {("pnl", row.account_code): str(row.amount) for row in pnl.rows}
    figures[("pnl", "result before tax")] = str(pnl.result_before_tax)
    bs = balance_sheet(conn, end)
    for row in (*bs.assets, *bs.liabilities_equity):
        figures[("balance_sheet", row.account_code or str(row.account_label))] = str(row.balance)
    for vat_year, quarter in closing.quarters_ending_in(year) if with_vat else ():
        for grid, value in compute_vat_return(conn, vat_year, quarter).grids.items():
            figures[(f"vat_{vat_year}_Q{quarter}", f"grid_{grid}")] = str(value)
    return figures


def _judged_now(conn: Connection, watched: dict[int, str], action: str) -> dict[int, dict]:
    """The differences of each watched year that can be judged, before the write.

    A year of a long first exercise with no snapshot of its own, whose exercise was
    closed here on its last year, is judged by its own figures, which must read the same
    after the write (:func:`_year_figures`). A deposit recorded for a year never closed
    here has nothing to be compared with.

    A year whose VAT cannot be computed now (a VAT setting no release can read) is
    still judged by what can be: its result by account and its balance sheet, which
    must read the same after the write, the VAT left out before and after, so the write
    that repairs the setting goes through. One whose accounts cannot be computed either
    cannot be judged: it is left out, and logged, as its integrity check already shows
    the cause.
    """
    snapshots = {
        row[0]
        for row in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    from komptine.biztax import _pnl_year_group_map

    groups = _pnl_year_group_map(conn) if any(y not in snapshots for y in watched) else {}
    before = {}
    for year in sorted(watched):
        closed_with = groups.get(year, ())
        if year not in snapshots and not (closed_with and max(closed_with) in snapshots):
            continue
        try:
            before[year] = (
                _differences(conn, year)
                if year in snapshots
                else _Unfrozen(_year_figures(conn, year))
            )
        except KomptineError as exc:
            try:
                before[year] = _Unfrozen(_year_figures(conn, year, with_vat=False), with_vat=False)
            except KomptineError:
                logger.warning(
                    "%s: %s year %s cannot be compared with its snapshot (%s); not judged",
                    action,
                    watched[year],
                    year,
                    exc,
                )
                continue
            logger.warning(
                "%s: %s year %s cannot be compared with its snapshot (%s); judged by its accounts",
                action,
                watched[year],
                year,
                exc,
            )
    return before


def _telling_first(figure: tuple[str, str]) -> tuple[int, str, str]:
    """Order the figures that moved: the one a reader recognises names the refusal.

    A VAT grid, then an account of the result, then the tax charge, then the totals
    and the balances that only follow from them.
    """
    section, key = figure
    if section.startswith("vat_"):
        rank = 0
    elif section == "pnl" and key.isdigit():
        rank = 2 if key == "670" else 1
    elif section == "trial_balance":
        rank = 3
    else:
        rank = 4
    return rank, section, key


def _figure(section: str, key: str) -> str:
    if section.startswith("vat_"):
        return f"{key.replace('_', ' ')} of the VAT return {section[4:].replace('_', ' ')}"
    if section == "pnl":
        return f"account {key} of the result" if key.isdigit() else f"the result's {key}"
    return f"{section.replace('_', ' ')} {key}"


def frozen_differences(conn: Connection) -> dict[int, dict]:
    """What differs now between each locked year and its snapshot, where it can be read.

    The ``before`` of :func:`refuse_unless_as_frozen`; a year whose figures cannot be
    computed now is left out.
    """
    from komptine.year_close import locked_years

    snapshots = {
        row[0]
        for row in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    before = {}
    for year in sorted(locked_years(conn)):
        if year in snapshots:
            try:
                before[year] = _differences(conn, year)
            except KomptineError:
                continue
    return before


def refuse_unless_as_frozen(
    conn: Connection, action: str, *, before: dict[int, dict] | None = None
) -> None:
    """Refuse (``ValidationError``) when a locked year no longer reads as it did.

    :func:`hold` compares a year before and after a write, and leaves out a year whose
    figures cannot be computed before it: refusing every write for it would refuse the one
    that repairs it. Such a repair is judged here instead, once written. A year whose
    figures were read before (``before``, :func:`frozen_differences`) must differ from its
    snapshot as it did then, no more: a difference already there holds nothing up. Any
    other year with a snapshot must be clean, its waived differences apart
    (``year_close.integrity_check``). A locked year with no snapshot
    of its own (a year of a long exercise deposited with its last, a deposit recorded for a
    year never closed here) has nothing that shows what it was filed with: one that holds any
    books refuses, since the repair could move it unseen (a 2023 sale of a 2023–2024
    exercise left its quarter, 54 from 21.00 to 0, with 2024's snapshot clean). The caller
    undoes its write.
    """
    from komptine.year_close import integrity_check, locked_years

    snapshots = {
        row[0]
        for row in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    closing = load_closing(conn)
    for year, lock in sorted(locked_years(conn).items()):
        if year not in snapshots:
            start, end = closing.bounds(year)
            books = conn.execute(
                "SELECT 1 FROM journal_entries WHERE entry_date BETWEEN ? AND ?"
                " UNION ALL SELECT 1 FROM documents WHERE is_void = 0"
                " AND document_date BETWEEN ? AND ?"
                " UNION ALL SELECT 1 FROM bank_transactions WHERE tx_date BETWEEN ? AND ?"
                " LIMIT 1",
                (start, end, start, end, start, end),
            ).fetchone()
            if books is not None:
                raise ValidationError(
                    f"{action}: {lock} year {year} has no snapshot of its own, so nothing shows"
                    " the figures it was filed with, and this change could move them unseen."
                    f" {_way_out(lock, year, None)} Then repair, close {year} and file again,"
                    " checking its figures against the deposit."
                )
            continue
        try:
            if before is not None and year in before:
                now = _differences(conn, year)
                was = before[year]
                keys = sorted((k for k, v in now.items() if was.get(k) != v), key=_telling_first)
                moved = [
                    {
                        "section": k[0],
                        "account_or_grid": k[1],
                        "computed_value": now[k][0],
                        "snapshot_value": now[k][1],
                    }
                    for k in keys
                ]
            else:
                moved = sorted(
                    integrity_check(conn, year)["diffs"],
                    key=lambda d: _telling_first((d["section"], d["account_or_grid"])),
                )
        except KomptineError as exc:
            raise ValidationError(
                f"{action} would leave {lock} year {year} with figures that cannot be "
                f"computed ({exc}). {_way_out(lock, year, None)}"
            ) from exc
        if not moved:
            continue
        first = moved[0]
        more = f" ({len(moved) - 1} more figures move with it)" if len(moved) > 1 else ""
        raise ValidationError(
            f"{action} would change {lock} year {year}:"
            f" {_figure(first['section'], first['account_or_grid'])} would read"
            f" {first['computed_value']} where its snapshot has {first['snapshot_value']}{more}."
            f" {_way_out(lock, year, None)}"
        )


def _way_out(lock: str, year: int, filed_way_out: str | None) -> str:
    from komptine.year_close import lock_way_out

    if lock == "BNB-filed" and filed_way_out is not None:
        return filed_way_out
    return lock_way_out(lock, year)


def _watched(
    locked: dict[int, str],
    years: Iterable[int] | Callable[[], Iterable[int] | None] | None,
    exempt: Iterable[int] | Callable[[], Iterable[int]],
) -> dict[int, str]:
    """The locked years a write must leave alone, given the years it can reach."""
    reach = years() if callable(years) else years
    if reach is None:
        within = dict(locked)
    else:
        reached = frozenset(reach)
        if not reached:
            return {}
        first = min(reached)  # a year's balances open the next, and every year after
        within = {year: lock for year, lock in locked.items() if year >= first}
    if not within:
        return {}
    spared = frozenset(exempt() if callable(exempt) else exempt)
    return {year: lock for year, lock in within.items() if year not in spared}


#: The way out of a refusal to move a filed ISoc return.
RETURN_WAY_OUT = (
    "Withdraw that return first (POST /fiscal-periods/biztax/mark-unfiled), the later returns"
    " before the earlier ones, and file it again once the change is made."
)


def _filed_returns(conn: Connection) -> frozenset[int]:
    """The end years of the exercises whose ISoc return is filed (``annual_filings``)."""
    try:
        rows = conn.execute(
            "SELECT year FROM annual_filings WHERE biztax_filed_at IS NOT NULL"
        ).fetchall()
    except OperationalError:  # a hand-built schema without the table files nothing
        return frozenset()
    return frozenset(int(r["year"]) for r in rows)


def _return_figures(conn: Connection, year: int) -> dict:
    """What the filed return of the exercise ending in ``year`` declares: each official
    code of its fill sheet, by tab, with its amount, its opening amount and its answer.

    The fill sheet and not the fiscal computation alone: the computation gives the tax, but
    not the codes its figures are declared on (1205 or 1239 for one DNA, the reserves by
    account, the 275U columns), and it leaves out the provision, which a recorded
    ``filed_provision`` moves on 1080 and 1240 without moving the tax.
    """
    from komptine.biztax_fillsheet import compute_fill_sheet

    sheet = compute_fill_sheet(conn, year, linked_conn=None)
    return {
        (section.tab, line.code): (line.amount, line.start, line.answer)
        for section in sheet.sections
        for line in section.lines
    }


def _returns_now(conn: Connection, years: frozenset[int], action: str) -> dict[int, dict]:
    """The figures of each filed return among ``years``, before the write.

    A return whose fill sheet cannot be computed now cannot be judged: it is left out and
    logged, as the accounting judge leaves out a year it cannot compare.
    """
    before = {}
    for year in sorted(_filed_returns(conn) & years):
        try:
            before[year] = _return_figures(conn, year)
        except (ValueError, KomptineError) as exc:
            logger.warning(
                "%s: the filed ISoc return of %s cannot be read (%s); not judged", action, year, exc
            )
    return before


def _judge_returns(conn: Connection, before: dict[int, dict], action: str) -> None:
    still_filed = _filed_returns(conn)
    for year, was in sorted(before.items()):
        if year not in still_filed:
            continue  # withdrawn by this write: an open return moves freely
        try:
            now = _return_figures(conn, year)
        except (ValueError, KomptineError) as exc:
            raise ValidationError(
                f"{action} would leave the filed ISoc return of {year} with figures that cannot"
                f" be computed ({exc}). {RETURN_WAY_OUT}"
            ) from exc
        moved = [key for key in sorted(set(was) | set(now)) if was.get(key) != now.get(key)]
        if not moved:
            continue
        tab, code = moved[0]
        filed, computed = (_shown(was.get(moved[0])), _shown(now.get(moved[0])))
        more = f" ({len(moved) - 1} more codes move with it)" if len(moved) > 1 else ""
        raise ValidationError(
            f"{action} would change the filed ISoc return of {year}: code {code} ({tab}) would"
            f" read {computed} where the return was filed with {filed}{more}. {RETURN_WAY_OUT}"
        )


def _shown(figure: tuple | None) -> str:
    """A code's figure in a refusal: its amount, or its answer, or nothing."""
    if figure is None:
        return "nothing"
    amount, start, answer = figure
    if amount is not None:
        return str(amount) if start is None else f"{amount} (start {start})"
    return str(answer) if answer is not None else "nothing"


@contextmanager
def hold(
    conn: Connection,
    action: str,
    years: Iterable[int] | Callable[[], Iterable[int] | None] | None = None,
    *,
    exempt: Iterable[int] | Callable[[], Iterable[int]] = (),
    filed_way_out: str | None = None,
) -> Iterator[Connection]:
    """Run a write that must leave every locked year as its snapshot has it.

    ``years`` names the years the write can reach (:func:`years_read_through`), or
    is a function that returns them, called only when a year is locked at all;
    ``None`` watches every locked year. A year reached carries into every year
    after it (the closing balances, the result brought forward, the losses and
    deductions carried over): the locked years from the earliest one named are
    watched. With none of them locked the block runs on ``conn`` itself, at the
    cost of that one question. Otherwise it runs on a connection whose commits
    wait: the block's writes are judged first, undone and refused
    (``ValidationError``) when a watched year reads differently, and committed
    afterwards only if the block asked for it. A year the block itself reopened is
    no longer locked and is not judged.

    ``exempt`` names the years the caller answers for itself and that are not
    watched: the document's own year under the filed-year override. The years after
    it stay watched. A function is called only when a year would be watched.

    ``action`` opens the refusal (« Unlinking this document would change closed
    year 2024: … »). ``filed_way_out`` replaces what a BNB-filed year's refusal tells
    its reader to do first.

    A block that is not asked to commit leaves its savepoint to the caller's
    commit or rollback. Releasing it here would commit the writes whenever the
    savepoint had opened the transaction itself, which is the caller's decision.
    """
    from komptine.year_close import locked_years

    outer = conn if isinstance(conn, _Held) else None
    if outer is not None and outer.judges(None):
        yield conn  # an outer hold judges every locked year once its own block ends
        return
    locked = locked_years(conn)
    if not locked:
        yield conn
        return
    watched = _watched(locked, years, exempt)
    # A filed return is judged by its own figures, exempt or not: the exemption is the
    # caller's answer for a year's accounts, not for the return filed from them.
    returns = frozenset(_watched(locked, years, ()))
    if outer is not None and outer.judges(frozenset(watched) | returns):
        yield conn
        return
    before = _judged_now(conn, watched, action) if watched else {}
    returns_before = _returns_now(conn, returns, action) if returns else {}
    # Read apart from the figures: a deposit's years hold even where none can be computed.
    deposited = _deposited_exercises(conn)
    if not before and not returns_before and not deposited:
        yield conn
        return

    savepoint = f"locked_years_{next(_SAVEPOINTS)}"
    conn.execute(f"SAVEPOINT {savepoint}")
    everything = frozenset(watched) == frozenset(locked)  # the accounts of every locked year
    held = _Held(conn, frozenset(watched) | returns, every=everything)
    try:
        yield held
        if held._rolled_back:
            raise KomptineError(
                f"{action}: the write rolled its transaction back and went on, so "
                f"{display_name()} cannot tell what it left in a closed year. Nothing was kept."
            )
        _judge_deposits(conn, deposited, action)
        _judge(conn, before, action, filed_way_out)
        _judge_returns(conn, returns_before, action)
    except BaseException:
        if held._rolled_back:
            conn.rollback()
        else:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        raise
    finally:
        held._live = False
    if held._commit_asked:
        conn.commit()


def _judge(conn: Connection, before: dict, action: str, filed_way_out: str | None) -> None:
    from komptine.year_close import locked_years

    still_locked = locked_years(conn)
    for year, was in sorted(before.items()):
        lock = still_locked.get(year)
        if lock is None:
            continue  # reopened by this write: the year is open, and moves freely
        way_out = _way_out(lock, year, filed_way_out)
        if isinstance(was, _Unfrozen):
            now = _year_figures(conn, year, with_vat=was.with_vat)
            moved = sorted(
                (key for key in set(now) | set(was) if now.get(key) != was.get(key)),
                key=_telling_first,
            )
            if moved:
                more = f" ({len(moved) - 1} more figures move with it)" if len(moved) > 1 else ""
                raise ValidationError(
                    f"{action} would change {lock} year {year}: {_figure(*moved[0])} would "
                    f"read {now.get(moved[0], '0')} where it reads {was.get(moved[0], '0')}"
                    f"{more}. {way_out}"
                )
            continue
        try:
            now = _differences(conn, year)
        except KomptineError as exc:
            raise ValidationError(
                f"{action} would leave {lock} year {year} with figures that cannot be "
                f"computed ({exc}). {way_out}"
            ) from exc
        moved = sorted(
            (key for key, value in now.items() if was.get(key) != value), key=_telling_first
        )
        if not moved:
            continue
        computed, snapshot = now[moved[0]]
        more = f" ({len(moved) - 1} more figures move with it)" if len(moved) > 1 else ""
        raise ValidationError(
            f"{action} would change {lock} year {year}: {_figure(*moved[0])} would read "
            f"{computed} where its snapshot has {snapshot}{more}. {way_out}"
        )


def holds(
    action: str,
    *,
    years: Callable[..., Iterable[int] | None] | None = None,
    exempt: Callable[..., Iterable[int]] | None = None,
    filed_way_out: str | None = None,
):
    """Decorate a writer whose first argument is the connection with :func:`hold`.

    ``years`` receives the writer's own arguments and returns the years it can
    reach, an empty set when it can reach none, or ``None`` for every locked year
    (the default without ``years``). ``exempt`` receives them too and returns the
    years the writer answers for itself.
    """

    def decorate(writer):
        @functools.wraps(writer)
        def held_writer(conn, *args, **kwargs):
            reach = None if years is None else (lambda: years(conn, *args, **kwargs))
            spared = () if exempt is None else (lambda: exempt(conn, *args, **kwargs))
            with hold(conn, action, reach, exempt=spared, filed_way_out=filed_way_out) as inner:
                return writer(inner, *args, **kwargs)

        return held_writer

    return decorate
