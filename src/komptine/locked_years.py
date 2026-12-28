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

It costs two integrity checks for each year it watches, so a writer on a busy path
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
from komptine.db import Connection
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


def _judged_now(conn: Connection, watched: dict[int, str], action: str) -> dict[int, dict]:
    """The differences of each watched year that can be judged, before the write.

    A locked year with no snapshot (a deposit recorded for a year never closed here)
    has nothing to be compared with. A year whose figures cannot be computed now
    cannot be judged either, and refusing every write for it would also refuse the
    one that repairs it: it is left out, and logged, as its integrity check already
    shows the cause.
    """
    snapshots = {
        row[0]
        for row in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    before = {}
    for year in sorted(watched):
        if year not in snapshots:
            continue
        try:
            before[year] = _differences(conn, year)
        except KomptineError as exc:
            logger.warning(
                "%s: %s year %s cannot be compared with its snapshot (%s); not judged",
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
    if outer is not None and outer.judges(frozenset(watched)):
        yield conn
        return
    before = _judged_now(conn, watched, action) if watched else {}
    if not before:
        yield conn
        return

    savepoint = f"locked_years_{next(_SAVEPOINTS)}"
    conn.execute(f"SAVEPOINT {savepoint}")
    held = _Held(conn, frozenset(watched), every=frozenset(watched) == frozenset(locked))
    try:
        yield held
        if held._rolled_back:
            raise KomptineError(
                f"{action}: the write rolled its transaction back and went on, so "
                f"{display_name()} cannot tell what it left in a closed year. Nothing was kept."
            )
        _judge(conn, before, action, filed_way_out)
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
