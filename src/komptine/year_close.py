"""Year-end workflow: accruals/deferrals, snapshot, and integrity checks."""

from __future__ import annotations

import datetime
import json
import logging
from dataclasses import dataclass, fields
from decimal import Decimal

from komptine.company import require_corporate
from komptine.db import Connection, OperationalError, sql_money_sum
from komptine.exceptions import KomptineError, ValidationError, YearClosedError
from komptine.exercise import exercise_of, load_closing
from komptine.i18n import M_, Message
from komptine.locked_years import FILED_PROVISION_WAY_OUT, holds

logger = logging.getLogger("komptine.year_close")


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _decimal_default(obj: object) -> str:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Not JSON serializable: {type(obj)}")


def _serialize_dataclass(obj: object) -> dict | list | str:
    """Recursively convert a dataclass to a JSON-safe dict."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (list, tuple)):
        return [_serialize_dataclass(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _serialize_dataclass(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        result = {}
        for f in fields(obj):
            result[f.name] = _serialize_dataclass(getattr(obj, f.name))
        return result
    return obj


def _exception_text(exc: Exception) -> str:
    """``str(exc)``, kept the :class:`~komptine.i18n.Message` it was raised with, if any,
    so a page that shows it translates it."""
    if (
        len(exc.args) == 1
        and isinstance(exc.args[0], Message)
        and type(exc).__str__ is BaseException.__str__
    ):
        return exc.args[0]
    return str(exc)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_READINESS_ERROR_CHECKS = {
    "unbooked_bank_txs",
    "balanced_entries",
    "internal_transfers",
    "voided_doc_allocs",
    "fixed_asset_coverage",
    # A drifted accrual defers an amount that no longer matches the cost it
    # defers, so the cut-off it implements is wrong in both years it touches.
    # Freezing that into a snapshot is exactly what a close must not do — and
    # the fix (delete + recreate) is mechanical, so this blocks rather than warns.
    "accrual_drift",
}

_READINESS_WARNING_CHECKS = {
    "docs_without_entity",
    "partial_bank_txs",
    "partial_documents",
    "unmapped_suppliers",
}

_READINESS_GLOBAL_ERROR_CHECKS = {
    "orphaned_lines",
    "orphaned_allocations",
    "valid_accounts",
    "balance_sheet_equation",
    # A close records the form in force, read from the snapshots: not while one is unknown.
    "vat_before_books_form",
}

READINESS_CHECKS = (
    _READINESS_ERROR_CHECKS | _READINESS_WARNING_CHECKS | _READINESS_GLOBAL_ERROR_CHECKS
)


def readiness_check(conn: Connection, year: int) -> dict:
    """Run pre-close readiness checks for a fiscal year.

    Returns a dict with ``ready`` (bool), ``errors`` (list), and ``warnings`` (list).
    Errors must be fixed before closing; warnings can be overridden.
    """
    from komptine.audit import AuditCheck, run_audit

    result = run_audit(conn, year=year)

    errors: list[dict] = []
    warnings: list[dict] = []

    def _as_dict(c: AuditCheck) -> dict:
        return {"name": c.name, "details": c.details, "description": c.description}

    # Keyed on the name run_audit runs each check under, never on its display
    # name: renaming a check's label must not take it out of the gate.
    for check in result.checks:
        if check.passed:
            continue
        if check.key in _READINESS_ERROR_CHECKS or check.key in _READINESS_GLOBAL_ERROR_CHECKS:
            errors.append(_as_dict(check))
        elif check.key in _READINESS_WARNING_CHECKS:
            warnings.append(_as_dict(check))

    return {
        "year": year,
        "ready": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
    }


#: ``year_snapshots.metadata_json["bs_presentation"]`` of a snapshot that froze
#: the balance sheet as filed (``reports.filed_balance_sheet``). Absent on the
#: snapshots frozen with the raw ``balance_sheet()``.
BS_PRESENTATION_FILED = "filed"


def snapshot_bs_presentation(row) -> str:
    """``"filed"`` or ``"raw"``: which balance sheet a snapshot row froze."""
    meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
    return meta.get("bs_presentation", "raw")


#: The metadata key of how a snapshot's figures counted the VAT of a document dated
#: before the books (issue #64): ``"document"``, at the document's own date, outside every
#: year of the books; ``"payment"``, on the date of the entry that pays or links it
#: (``journal.vat_books_start``); ``"first_day"``, on the books' first day, the form #109
#: merged with, which recorded ``true`` for it and ``false`` for the document's date;
#: ``"any"``, a snapshot whose figures read the same in every form
#: (:func:`settle_vat_before_books_form`), which decides nothing.
VAT_BEFORE_BOOKS_KEY = "vat_before_books"

#: When the payment's date reached ``master`` (#106), in UTC. A snapshot that records no
#: form was frozen by a release before #109, and reads as the document's date, the form
#: every release had before #106. One closed after this moment may have been frozen by
#: #106 with the payment's date, or by an older release still running: its time cannot
#: tell, so its form is settled from its own figures (:func:`settle_vat_before_books_form`)
#: wherever documents dated before the books make the forms differ.
VAT_BEFORE_BOOKS_PAYMENT_SINCE = "2027-01-02T14:30:51+00:00"

VAT_BEFORE_BOOKS_FORMS = ("document", "payment")

_RECORDED_FORMS = {True: "first_day", False: "document"}

#: The metadata key of how a snapshot rounded a reverse charge dated before the books and
#: paid on several days (``journal._reverse_charge_shares``): ``"day"``, the running total
#: day by day. A snapshot that counted that VAT on the payment's date without this record
#: was frozen by #110, which took it instalment by instalment: ``"instalment"``.
VAT_REVERSE_CHARGE_ROUNDING_KEY = "reverse_charge_rounding"


@dataclass(frozen=True)
class CurrentSnapshot:
    """A current snapshot as the VAT atom resolver reads it."""

    year: int
    metadata: dict
    closed_at: str | None


def current_snapshots(conn: Connection) -> list[CurrentSnapshot]:
    """Every current snapshot, in one read.

    The VAT atom resolver asks two questions of the same rows on every call
    (:func:`legacy_credit_note_years`, :func:`vat_before_books_forms`).
    """
    rows = conn.execute(
        "SELECT year, closed_at, metadata_json FROM year_snapshots WHERE superseded_at IS NULL"
    ).fetchall()
    return [
        CurrentSnapshot(int(r["year"]), json.loads(r["metadata_json"] or "{}"), r["closed_at"])
        for r in rows
    ]


def _closed_moment(snapshot: CurrentSnapshot) -> datetime.datetime | None:
    try:
        return _utc(snapshot.closed_at).replace(microsecond=0) if snapshot.closed_at else None
    except ValueError:
        return None  # a time that cannot be read cannot tell the order either


def vat_before_books_form(snapshot: CurrentSnapshot) -> str:
    """The form a snapshot counted the VAT of a document dated before the books in."""
    recorded = snapshot.metadata.get(VAT_BEFORE_BOOKS_KEY)
    if isinstance(recorded, bool):
        return _RECORDED_FORMS[recorded]
    if recorded is not None:
        return str(recorded)
    return "document"


def vat_reverse_charge_rounding(snapshot: CurrentSnapshot) -> str:
    """How a snapshot rounded a reverse charge dated before the books, paid on several days.

    Recorded from this release on: ``"day"``. Before it, the release tells. #110
    recorded the payment's date and rounded the line instalment by instalment:
    ``"instalment"``. #106 recorded nothing, counted that VAT on the payment's date and
    rounded each year's instalments on their own: ``"year"``, which settling records
    with the payment's date (:func:`settle_vat_before_books_form`); until then such a
    snapshot reads as the document's date. Only the payment's date puts such a line's
    instalments on different days: under another form every instalment has one day,
    and the roundings read alike.
    """
    recorded = snapshot.metadata.get(VAT_REVERSE_CHARGE_ROUNDING_KEY)
    if recorded is not None:
        return str(recorded)
    return "instalment" if snapshot.metadata.get(VAT_BEFORE_BOOKS_KEY) == "payment" else "day"


#: The rounding a snapshot that records nothing was frozen with on the payment's date: #106's.
_UNRECORDED_PAYMENT_ROUNDING = "year"


def _unrecorded_sql() -> str:
    """A snapshot's metadata records neither the form nor the rounding."""
    meta = "COALESCE(metadata_json, '{}')"
    return (
        f"json_extract({meta}, '$.{VAT_BEFORE_BOOKS_KEY}') IS NULL "
        f"AND json_extract({meta}, '$.{VAT_REVERSE_CHARGE_ROUNDING_KEY}') IS NULL"
    )


def _closed_iso(snapshot: CurrentSnapshot) -> str | None:
    closed = _closed_moment(snapshot)
    return closed.isoformat() if closed else None


def _closed_after_the_payment_date(snapshot: CurrentSnapshot) -> bool:
    closed = _closed_moment(snapshot)
    return closed is not None and closed > _utc(VAT_BEFORE_BOOKS_PAYMENT_SINCE)


def vat_before_books_forms(snapshots: list[CurrentSnapshot]) -> list[dict]:
    """Each current snapshot's year and form, oldest close first (``rank``).

    What the resolver's query reads to choose the form in force
    (``journal._vat_expansion_rows``); a close whose time cannot be read ranks first.
    """
    floor = datetime.datetime.min.replace(tzinfo=datetime.UTC)
    ordered = sorted(snapshots, key=lambda s: (_closed_moment(s) or floor, s.year))
    forms = [(s, vat_before_books_form(s)) for s in ordered]
    return [
        {
            "year": s.year,
            "form": form,
            "rounding": vat_reverse_charge_rounding(s),
            "closed_at": _closed_iso(s),
            "rank": rank,
        }
        for rank, (s, form) in enumerate(forms)
        if form != "any"
    ]


def vat_before_books_in_force(
    conn: Connection, *, snapshots: list[CurrentSnapshot] | None = None
) -> str:
    """The form the VAT of a document dated before the books is counted in now.

    ``"payment"``, unless a current snapshot of a year of the books was frozen with
    another: moving that VAT changes the year it is counted in and, through the result
    brought forward, every year after it, so the form cannot differ between years, and
    the books keep the form of their snapshots. Should they differ, the one closed last
    decides, and the others read with differences. A snapshot of a year before the books
    holds none of that VAT in any form and decides nothing. Reopening supersedes the
    snapshot, and the next close records the form in force.
    ``journal._vat_expansion_rows`` asks the same in its query.
    """
    snapshots = current_snapshots(conn) if snapshots is None else snapshots
    if not snapshots:
        return "payment"
    first = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()["d"]
    if first is None:
        return "payment"
    first_year = exercise_of(conn, first)
    forms = [f for f in vat_before_books_forms(snapshots) if f["year"] >= first_year]
    return forms[-1]["form"] if forms else "payment"


def _dated_before_the_books(conn: Connection) -> bool:
    """Whether a document dated before the books' first exercise is read through an entry.

    Only then do the forms of :data:`VAT_BEFORE_BOOKS_KEY` give different figures. A
    document the VAT reads (not void, an invoice or assimilated) that holds some VAT:
    a VAT amount, or a grid of the return, whose base or derived VAT moves with it
    (``vat.document_is_vat_neutral`` is the same test).
    """
    from komptine.vat import NON_VAT_GRIDS

    closing = load_closing(conn)
    first = f"(SELECT {closing.sql_year('MIN(entry_date)')} FROM journal_entries)"
    outside = ", ".join("?" for _ in NON_VAT_GRIDS)
    holds_vat = (
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND EXISTS (SELECT 1 FROM document_vat_lines v WHERE v.document_id = d.id "
        "AND (CAST(COALESCE(v.vat_amount, '0') AS REAL) != 0 "
        f"OR (v.vat_grid_code IS NOT NULL AND v.vat_grid_code NOT IN ({outside}))))"
    )
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM allocations a "
        f"JOIN documents d ON d.id = a.document_id {holds_vat} "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        f"WHERE {closing.sql_year('d.document_date')} < {first}) "
        "OR EXISTS (SELECT 1 FROM entry_document_links edl "
        f"JOIN documents d ON d.id = edl.document_id {holds_vat} "
        f"WHERE {closing.sql_year('edl.vat_date')} < {first}) AS found",
        [*sorted(NON_VAT_GRIDS), *sorted(NON_VAT_GRIDS)],
    ).fetchone()
    return bool(row["found"])


def vat_before_books_unsettled(
    conn: Connection, *, snapshots: list[CurrentSnapshot] | None = None
) -> list[int]:
    """The years whose snapshot's form of that VAT is not known, and matters.

    A snapshot that records no form and was closed after #106 reached ``master``
    (:data:`VAT_BEFORE_BOOKS_PAYMENT_SINCE`), of a year of the books, while a document
    dated before the books is read through an entry. It reads as the document's date
    until :func:`settle_vat_before_books_form` records what it holds.
    """
    snapshots = current_snapshots(conn) if snapshots is None else snapshots
    doubtful = [
        s
        for s in snapshots
        if VAT_BEFORE_BOOKS_KEY not in s.metadata and _closed_after_the_payment_date(s)
    ]
    if not doubtful or not _dated_before_the_books(conn):
        return []
    first = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()["d"]
    first_year = exercise_of(conn, first)
    return sorted(s.year for s in doubtful if s.year >= first_year)


def _current_differences(conn: Connection, year: int) -> frozenset:
    """What ``year`` differs by from its snapshot now, waived or not.

    A waiver hides a difference from the integrity check, not from the form: a year whose
    differences in one form were waived still reads otherwise in that form. A waiver with
    no difference under it today is left out, as ``locked_years._differences`` does.
    """
    result = integrity_check(conn, year)
    live = (*result["diffs"], *(d for d in result["waived_diffs"] if d["live"]))
    return frozenset((d["section"], d["account_or_grid"], str(d["computed_value"])) for d in live)


def _differences_in(conn: Connection, year: int, form: str) -> frozenset:
    """What ``year`` differs by from its snapshot, every current snapshot read in ``form``,
    nothing kept (:func:`_current_differences`)."""
    conn.execute("SAVEPOINT vat_before_books_form")
    try:
        if form == "payment":  # one that records nothing was #106's, with its rounding
            conn.execute(
                "UPDATE year_snapshots SET metadata_json = "
                "json_set(COALESCE(metadata_json, '{}'), '$.' || ?, ?) "
                f"WHERE superseded_at IS NULL AND {_unrecorded_sql()}",
                (VAT_REVERSE_CHARGE_ROUNDING_KEY, _UNRECORDED_PAYMENT_ROUNDING),
            )
        conn.execute(
            "UPDATE year_snapshots SET metadata_json = "
            "json_set(COALESCE(metadata_json, '{}'), '$.' || ?, ?) WHERE superseded_at IS NULL",
            (VAT_BEFORE_BOOKS_KEY, form),
        )
        return _current_differences(conn, year)
    finally:
        conn.execute("ROLLBACK TO vat_before_books_form")
        conn.execute("RELEASE vat_before_books_form")


def vat_before_books_conflicts(
    conn: Connection, *, snapshots: list[CurrentSnapshot] | None = None
) -> list[tuple[int, str]]:
    """The current snapshots of the books, with their forms, when those forms disagree.

    The books read one form, the last close's (:func:`vat_before_books_in_force`): a
    snapshot frozen with another reads with differences. Empty when they agree, or when
    no document dated before the books makes the forms differ; a snapshot recorded
    ``"any"`` agrees with every form.
    """
    snapshots = current_snapshots(conn) if snapshots is None else snapshots
    if len(snapshots) < 2:
        return []
    first = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()["d"]
    if first is None:
        return []
    first_year = exercise_of(conn, first)
    decided = [
        (s.year, vat_before_books_form(s))
        for s in snapshots
        if s.year >= first_year and vat_before_books_form(s) != "any"
    ]
    if len({form for _y, form in decided}) < 2 or not _dated_before_the_books(conn):
        return []
    return sorted(decided)


def _record_vat_before_books_form(
    conn: Connection, year: int, form: str, *, username: str, basis: str, old: object
) -> None:
    from komptine.audit import log_audit

    changes: dict = {VAT_BEFORE_BOOKS_KEY: {"old": old, "new": form}, "basis": {"new": basis}}
    if form == "payment":
        # #106 recorded nothing: its payment's date came with its rounding, kept with it.
        unrecorded = conn.execute(
            "SELECT 1 FROM year_snapshots WHERE year = ? AND superseded_at IS NULL "
            f"AND {_unrecorded_sql()}",
            (year,),
        ).fetchone()
        if unrecorded:
            conn.execute(
                "UPDATE year_snapshots SET metadata_json = "
                "json_set(COALESCE(metadata_json, '{}'), '$.' || ?, ?) "
                "WHERE year = ? AND superseded_at IS NULL",
                (VAT_REVERSE_CHARGE_ROUNDING_KEY, _UNRECORDED_PAYMENT_ROUNDING, year),
            )
            changes[VAT_REVERSE_CHARGE_ROUNDING_KEY] = {
                "old": None,
                "new": _UNRECORDED_PAYMENT_ROUNDING,
            }
    conn.execute(
        "UPDATE year_snapshots SET metadata_json = "
        "json_set(COALESCE(metadata_json, '{}'), '$.' || ?, ?) "
        "WHERE year = ? AND superseded_at IS NULL",
        (VAT_BEFORE_BOOKS_KEY, form, year),
    )
    log_audit(conn, username, "set_vat_before_books_form", "year_snapshot", year, changes)


def _told_by_figures(conn: Connection, year: int) -> str | None:
    """The form ``year``'s own figures read: the one that adds no difference, ``"any"``
    when both read alike, ``None`` when neither can be told apart that way."""
    document = _differences_in(conn, year, "document")
    payment = _differences_in(conn, year, "payment")
    if document == payment:
        return "any"
    if document < payment:
        return "document"
    if payment < document:
        return "payment"
    return None


def settle_vat_before_books_form(
    conn: Connection,
    year: int,
    *,
    username: str,
    form: str | None = None,
    basis: str | None = None,
) -> str:
    """Record the form year ``year``'s snapshot counted the VAT of a document dated before
    the books in (:data:`VAT_BEFORE_BOOKS_KEY`); audited; the caller commits.

    Only a snapshot whose form is to settle: one :func:`vat_before_books_unsettled`
    lists, or one whose form disagrees with another's
    (:func:`vat_before_books_conflicts`). Its own figures decide: the year is computed
    in each form, every current snapshot read in it, inside a savepoint undone after,
    and compared with its snapshot. The form that adds no difference is recorded;
    ``"any"`` when both read alike, as the year holds none of that VAT. ``form``, with
    a ``basis``, is for a year whose figures cannot tell: the human states what it was
    closed with. A stated form the figures contradict is refused.

    The books read one form, so the other current snapshots must hold with it, and are
    settled with it. One whose form is not known either is read from its own figures:
    it is recorded in the same form, or ``"any"``. One frozen with another form that
    reads alike in this one holds none of that VAT: it is recorded ``"any"``. Any other
    cannot hold with this year: nothing is recorded, and the refusal names it. Nothing
    is recorded either if a current snapshot would read with a difference it does not
    have now, or a filed ISoc return of a year with no snapshot would move. No figure
    of a closed year changes; a year read in the wrong form reads as it was frozen.
    """
    from komptine.audit import require_audit_identity
    from komptine.locked_years import _filed_returns, _judge_returns, _returns_now

    snapshots = current_snapshots(conn)
    target = next((s for s in snapshots if s.year == year), None)
    if target is None:
        raise ValidationError(f"Year {year} has no current snapshot")
    unsettled = set(vat_before_books_unsettled(conn, snapshots=snapshots))
    if year not in unsettled | {
        y for y, _f in vat_before_books_conflicts(conn, snapshots=snapshots)
    }:
        if VAT_BEFORE_BOOKS_KEY in target.metadata:
            raise ValidationError(
                f"The snapshot of {year} already records how it counted the VAT of a"
                " document dated before the books"
            )
        raise ValidationError(
            f"The snapshot of {year} has no form of the VAT of a document dated before the"
            " books to settle: its form is known, and the other snapshots agree with it"
        )
    if form is not None:
        if form not in VAT_BEFORE_BOOKS_FORMS:
            raise ValidationError(f"form must be one of {', '.join(VAT_BEFORE_BOOKS_FORMS)}")
        username, basis = require_audit_identity(
            "settle_vat_before_books_form", username=username, reason=basis
        )
    elif not (username or "").strip():
        raise ValidationError("settle_vat_before_books_form requires a username")
    username = username.strip()
    told = _told_by_figures(conn, year)
    if form is None:
        if told is None:
            raise ValidationError(
                f"The snapshot of {year} reads like neither form of the VAT of a document"
                " dated before the books: state the form it was closed with (--form) and"
                " why (--basis)"
            )
        form, basis = told, "read from the snapshot's figures"
    elif told is not None and told != form:
        raise ValidationError(
            f"The snapshot of {year}'s own figures read the {told} form of the VAT of a"
            " document dated before the books: they decide, and a stated form only where"
            " they cannot tell"
        )

    settled = {year: (form, basis)}
    if form != "any":
        first = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()["d"]
        first_year = exercise_of(conn, first)
        for other in snapshots:
            if other.year == year or other.year < first_year:
                continue
            theirs = vat_before_books_form(other)
            if other.year in unsettled:
                read = _told_by_figures(conn, other.year)
                if read in ("any", form):
                    settled[other.year] = (
                        read,
                        f"read from the snapshot's figures, settled with {year}",
                    )
                    continue
            elif theirs in ("any", form):
                continue
            elif _differences_in(conn, other.year, form) == _differences_in(
                conn, other.year, theirs
            ):
                settled[other.year] = (
                    "any",
                    f"reads alike in the {form} form of the snapshot of {year}",
                )
                continue
            held = (
                "a form its figures cannot tell"
                if other.year in unsettled
                else f"the {theirs} form"
            )
            raise ValidationError(
                f"The snapshot of {other.year} holds {held} and reads otherwise in the"
                f" {form} form of {year}'s: the books read one form, and the two snapshots"
                " cannot both hold. Nothing was recorded; settle or reopen one of the two"
                " years"
            )

    action = f"Settling the VAT of a document dated before the books of {year}"
    before = {s.year: _current_differences(conn, s.year) for s in snapshots}
    returns_before = _returns_now(conn, _filed_returns(conn) - {s.year for s in snapshots}, action)
    conn.execute("SAVEPOINT settle_vat_before_books")
    try:
        for settled_year, (settled_form, settled_basis) in sorted(settled.items()):
            snapshot = next(s for s in snapshots if s.year == settled_year)
            _record_vat_before_books_form(
                conn,
                settled_year,
                settled_form,
                username=username,
                basis=settled_basis,
                old=snapshot.metadata.get(VAT_BEFORE_BOOKS_KEY),
            )
        for snapshot_year, was in sorted(before.items()):
            added = _current_differences(conn, snapshot_year) - was
            if added:
                section, key, value = sorted(added)[0]
                raise ValidationError(
                    f"{action} would give the snapshot of {snapshot_year} a difference it"
                    f" does not have: {section} {key} would read {value}. Nothing was"
                    " recorded"
                )
        _judge_returns(conn, returns_before, action)
    except BaseException:
        conn.execute("ROLLBACK TO settle_vat_before_books")
        conn.execute("RELEASE settle_vat_before_books")
        raise
    # Left to the caller's commit or rollback: releasing it would commit the records
    # whenever the savepoint opened the transaction itself (as ``locked_years.hold``).
    return form


def legacy_credit_note_years(
    conn: Connection, *, snapshots: list[CurrentSnapshot] | None = None
) -> frozenset[int]:
    """Calendar years closed before credit and charge legs were reported separately.

    The snapshot records the rules used to compute it. A later BNB filing
    cannot change those rules. Reopening supersedes the snapshot, so the next
    close uses the new calculation. An older long exercise also protects its
    member years if they have no snapshot of their own.
    """
    snapshots = current_snapshots(conn) if snapshots is None else snapshots
    if not snapshots:
        return frozenset()
    closed = {s.year: s.metadata.get("mixed_credit_notes") for s in snapshots}
    legacy = {year for year, current in closed.items() if not current}
    if legacy:
        from komptine.biztax import _pnl_year_group_map

        groups = _pnl_year_group_map(conn)
        for year in tuple(legacy):
            legacy.update(y for y in groups.get(year, ()) if y < year and y not in closed)
    return frozenset(legacy)


def close_year(
    conn: Connection,
    year: int,
    closed_by: str | None = None,
    force_warnings: bool = False,
) -> dict:
    """Close a fiscal year: compute and snapshot BS/IS/TB/VAT.

    Runs readiness checks first. Raises KomptineError for errors, unresolved sale
    duplicates on an invoice-basis return, or warnings when ``force_warnings`` is False.
    """
    from komptine.company import preserve_legacy_vat_policy
    from komptine.reports import filed_balance_sheet, profit_and_loss, trial_balance
    from komptine.vat import compute_vat_return

    # A BNB-filed year is locked: its annual accounts are deposited at the Banque
    # Nationale and the current snapshot must keep matching the filed XBRL.
    # Block (re-)closing it — symmetric with reopen_year — so the filed snapshot
    # can never be silently replaced by a fresh close. Withdraw the BNB filing
    # first to make changes. (The reopen guard already blocks the usual
    # reopen→reclose path; this is defence in depth for any direct close.)
    check_bnb_not_filed(conn, year)

    existing = conn.execute(
        "SELECT id FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
        (year,),
    ).fetchone()
    if existing:
        raise KomptineError(f"Year {year} is already closed")

    readiness = readiness_check(conn, year)
    if readiness["errors"]:
        names = "; ".join(e["name"] + ": " + e["details"] for e in readiness["errors"])
        n = len(readiness["errors"])
        raise KomptineError(f"Year {year} cannot be closed — {n} error(s): {names}")
    if readiness["warnings"] and not force_warnings:
        names = "; ".join(w["name"] + ": " + w["details"] for w in readiness["warnings"])
        raise KomptineError(
            f"Year {year} has {len(readiness['warnings'])} warning(s): {names}. "
            f"Set force_warnings=true to close anyway."
        )

    # Compute reports. The balance sheet is frozen AS FILED (non-compensation):
    # a snapshot is the record of the accounts, and komptine shows no other.
    closing = load_closing(conn)
    start, end = closing.bounds(year)
    bs = filed_balance_sheet(conn, end)
    pnl = profit_and_loss(conn, start, end)
    tb = trial_balance(conn, from_date=start, to_date=end)

    # VAT follows the calendar: the quarters closing inside the exercise (one shared
    # deductibility map for all four)
    vat_snapshots = []
    vat_cache: dict = {}
    for vat_year, quarter in closing.quarters_ending_in(year):
        vat = compute_vat_return(
            conn, vat_year, quarter, "quarter", _cache=vat_cache, _for_year_close=True
        )
        vat_snapshots.append(_serialize_dataclass(vat))

    now = datetime.datetime.now(datetime.UTC).isoformat()

    preserve_legacy_vat_policy(conn, username=closed_by or "year-close")
    conn.execute(
        "INSERT INTO year_snapshots "
        "(year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            year,
            now,
            closed_by,
            json.dumps(_serialize_dataclass(bs), default=_decimal_default),
            json.dumps(_serialize_dataclass(pnl), default=_decimal_default),
            json.dumps([_serialize_dataclass(r) for r in tb], default=_decimal_default),
            json.dumps(vat_snapshots, default=_decimal_default),
            json.dumps(
                {
                    "closed_at_utc": now,
                    "bs_presentation": BS_PRESENTATION_FILED,
                    "mixed_credit_notes": True,
                    # The form these figures were computed with.
                    VAT_BEFORE_BOOKS_KEY: vat_before_books_in_force(conn),
                    VAT_REVERSE_CHARGE_ROUNDING_KEY: "day",
                    "rules": sorted(SNAPSHOT_RULES),
                }
            ),
        ),
    )

    snapshot_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    conn.commit()

    logger.info("close_year: year=%d closed_by=%s snapshot_id=%s", year, closed_by, snapshot_id)
    return {
        "year": year,
        "snapshot_id": snapshot_id,
        "closed_at": now,
        "total_assets": str(bs.total_assets),
        "total_liabilities_equity": str(bs.total_liabilities_equity),
        "net_result": str(pnl.net_result),
    }


def _waiver_amount_matches(diff_delta, waiver_delta, tolerance: Decimal) -> bool:
    """Whether a diff's delta matches the amount a waiver was created for.

    Waivers are amount-aware: they accept one specific discrepancy, not the
    account in perpetuity.  A waiver suppresses a diff only when the current
    delta equals the waived delta within ``tolerance``; if the account later
    drifts to a different amount, the new difference re-surfaces.
    """
    if waiver_delta is None:
        return False
    try:
        return abs(Decimal(str(diff_delta)) - Decimal(str(waiver_delta))) <= tolerance
    except (ArithmeticError, ValueError, TypeError):
        return False


def integrity_check(conn: Connection, year: int, snapshot_id: int | None = None) -> dict:
    """Re-compute BS/IS/TB/VAT for a year and diff against a snapshot.

    By default compares against the current (non-superseded) snapshot. Pass
    ``snapshot_id`` to diff against a specific historical snapshot of the year.

    Returns a dict with is_clean, diffs, and summary.
    """
    from komptine.reports import (
        balance_sheet,
        filed_balance_sheet,
        profit_and_loss,
        trial_balance,
    )
    from komptine.vat import compute_vat_return

    if snapshot_id is not None:
        row = conn.execute(
            "SELECT * FROM year_snapshots WHERE id = ? AND year = ?",
            (snapshot_id, year),
        ).fetchone()
        if row is None:
            raise KomptineError(f"Year {year} has no snapshot with id {snapshot_id}")
    else:
        row = conn.execute(
            "SELECT * FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
            (year,),
        ).fetchone()
        if row is None:
            raise KomptineError(f"Year {year} has no snapshot (not closed)")

    snap_bs = json.loads(row["balance_sheet_json"])
    snap_pnl = json.loads(row["pnl_json"])
    snap_tb = json.loads(row["trial_balance_json"])
    snap_vat = json.loads(row["vat_snapshots_json"])

    # Recompute, in the presentation the snapshot was frozen in: snapshots
    # frozen with the raw balance_sheet() hold a wrong-side balance netted
    # inside its side; the others hold the filed one. Diffing
    # across the two would report every wrong-side row as a change.
    closing = load_closing(conn)
    start, end = closing.bounds(year)
    if snapshot_bs_presentation(row) == BS_PRESENTATION_FILED:
        bs = _serialize_dataclass(filed_balance_sheet(conn, end))
    else:
        bs = _serialize_dataclass(balance_sheet(conn, end))
    pnl = _serialize_dataclass(profit_and_loss(conn, start, end))
    tb = [_serialize_dataclass(r) for r in trial_balance(conn, from_date=start, to_date=end)]

    vat_now = []
    vat_cache: dict = {}
    for vat_year, quarter in closing.quarters_ending_in(year):
        vat_now.append(
            _serialize_dataclass(
                compute_vat_return(conn, vat_year, quarter, "quarter", _cache=vat_cache)
            )
        )

    diffs: list[dict] = []
    tolerance = Decimal("0.01")

    # --- Balance sheet diffs ---
    _diff_decimal(
        diffs,
        "balance_sheet",
        "total_assets",
        snap_bs.get("total_assets"),
        bs.get("total_assets"),
        tolerance,
    )
    _diff_decimal(
        diffs,
        "balance_sheet",
        "total_liabilities_equity",
        snap_bs.get("total_liabilities_equity"),
        bs.get("total_liabilities_equity"),
        tolerance,
    )
    _diff_rows(diffs, "balance_sheet", snap_bs.get("assets", []), bs.get("assets", []), tolerance)
    _diff_rows(
        diffs,
        "balance_sheet",
        snap_bs.get("liabilities_equity", []),
        bs.get("liabilities_equity", []),
        tolerance,
    )

    # --- P&L diffs ---
    for field in ("total_income", "total_expenses", "net_result"):
        _diff_decimal(diffs, "pnl", field, snap_pnl.get(field), pnl.get(field), tolerance)
    _diff_rows(diffs, "pnl", snap_pnl.get("rows", []), pnl.get("rows", []), tolerance)

    # --- Trial balance diffs ---
    # Non-EUR accounts are shown by ``trial_balance`` in their native currency
    # (the position register / balance sheet hold the EUR view).  That native
    # figure is representation-unstable across snapshots taken before vs after
    # the FX-join removal: an older snapshot stored e.g. a
    # foreign-currency loan at its EUR carrying, while the recompute returns
    # the nominal amount — a spurious "diff" of pure currency representation.  Their EUR
    # value is already validated by the balance-sheet section above, so exclude
    # them from the native trial-balance diff to keep the comparison
    # EUR-consistent (works for both EUR-stored and native-stored snapshots).
    non_eur_accounts = {
        r["account_code"]
        for r in conn.execute(
            "SELECT DISTINCT account_code FROM positions "
            "WHERE currency != 'EUR' AND is_void = 0 "
            "UNION "
            "SELECT DISTINCT account_code FROM journal_entry_lines "
            "WHERE original_currency IS NOT NULL AND original_currency != 'EUR'"
        ).fetchall()
    }
    # Position-derived P&L accounts (651/655/752/…) carry read-time trial-
    # balance rows — the same representation-stability
    # argument applies: an older snapshot has no TB row for them while the
    # recompute does, and their EUR value is already validated by the P&L
    # section above.
    from komptine.positions import position_pnl_breakdown

    non_eur_accounts |= set(position_pnl_breakdown(conn, start, end))
    _diff_tb(diffs, snap_tb, tb, tolerance, non_eur_accounts)

    # --- VAT diffs ---
    _diff_vat(diffs, snap_vat, vat_now, tolerance)

    bs_assets_delta = _safe_delta(snap_bs.get("total_assets"), bs.get("total_assets"))
    bs_le_delta = _safe_delta(
        snap_bs.get("total_liabilities_equity"),
        bs.get("total_liabilities_equity"),
    )
    pnl_delta = _safe_delta(snap_pnl.get("net_result"), pnl.get("net_result"))

    # Split diffs into active (unwaived) and waived
    waivers = list_integrity_waivers(conn, year)
    waiver_keys = {(w["section"], w["account_or_grid"]): w for w in waivers}
    matched_waiver_keys: set[tuple[str, str]] = set()

    active_diffs: list[dict] = []
    waived_diffs: list[dict] = []
    for d in diffs:
        key = (d["section"], d["account_or_grid"])
        w = waiver_keys.get(key)
        # A waiver only suppresses a diff when it was waived for the SAME amount
        # (within tolerance).  If the account drifts to a *different* delta, the
        # new difference re-surfaces as active even though a waiver exists for
        # the key — so a later code/data change to a previously-waived account
        # is never silently masked.
        if w is not None and _waiver_amount_matches(d["delta"], w["delta"], tolerance):
            d["waiver_id"] = w["id"]
            d["waiver_type"] = w["waiver_type"]
            d["waiver_reason"] = w["reason"]
            d["waiver_by"] = w["waived_by"]
            d["waiver_at"] = w["waived_at"]
            d["live"] = True
            waived_diffs.append(d)
            matched_waiver_keys.add(key)
        else:
            active_diffs.append(d)

    active_keys = {(d["section"], d["account_or_grid"]) for d in active_diffs}

    # Include informational waivers that document corrections (no active diff).
    # A waiver whose key now has an *active* diff (amount drifted) is NOT added
    # here — the active diff already surfaces it.
    for w in waivers:
        key = (w["section"], w["account_or_grid"])
        if key not in matched_waiver_keys and key not in active_keys:
            waived_diffs.append(
                {
                    "section": w["section"],
                    "account_or_grid": w["account_or_grid"],
                    "snapshot_value": w["snapshot_value"],
                    "computed_value": w["computed_value"],
                    "delta": w["delta"],
                    "waiver_id": w["id"],
                    "waiver_type": w["waiver_type"],
                    "waiver_reason": w["reason"],
                    "waiver_by": w["waived_by"],
                    "waiver_at": w["waived_at"],
                    "live": False,  # the figures of the day it was written
                }
            )

    return {
        "year": year,
        "snapshot_id": row["id"],
        "snapshot_date": row["closed_at"],
        "is_clean": len(active_diffs) == 0,
        "diff_count": len(active_diffs),
        "diffs": active_diffs,
        "waived_count": len(waived_diffs),
        "waived_diffs": waived_diffs,
        "summary": {
            "bs_total_assets_delta": str(bs_assets_delta),
            "bs_total_le_delta": str(bs_le_delta),
            "pnl_net_result_delta": str(pnl_delta),
        },
    }


def reopen_year(
    conn: Connection, year: int, *, reopened_by: str | None, reason: str | None
) -> dict:
    """Reopen a closed fiscal year, and every closed year after it. Caller commits.

    A later year's opening carries this year's closing, so it reopens too; a year
    before it is untouched. Refused when this year or any later one is BNB-filed:
    a filed year never moves (withdraw its filing first). Who and why are
    mandatory and audited per year (action ``reopen``).

    Each snapshot row is NOT deleted: it is marked superseded (retaining the
    full published reference), so the reopen is auditable and recoverable and a
    subsequent reclose appends a new snapshot alongside the historical ones.
    """
    from komptine.audit import log_audit, require_audit_identity

    reopened_by, reason = require_audit_identity("reopen_year", username=reopened_by, reason=reason)
    rows = conn.execute(
        "SELECT id, year FROM year_snapshots WHERE year >= ? AND superseded_at IS NULL "
        "ORDER BY year",
        (year,),
    ).fetchall()
    if not rows or rows[0]["year"] != year:
        raise KomptineError(f"Year {year} has no snapshot (not closed)")
    # A filed year is locked downstream of the accounting close — the BNB filing
    # (and, before it, any ISoc filing) must be withdrawn before the books can be
    # reopened. check_bnb_not_filed is sufficient: the ISoc cannot be filed
    # unless the BNB is, and the BNB cannot be withdrawn while the ISoc stands.
    check_bnb_not_filed(conn, year)
    later_filed = [
        r["year"]
        for r in conn.execute(
            "SELECT year FROM annual_filings WHERE year > ? AND bnb_filed_at IS NOT NULL "
            "ORDER BY year",
            (year,),
        ).fetchall()
    ]
    if later_filed:
        raise KomptineError(
            f"Reopening {year} would change the figures of BNB-filed year(s) "
            f"{', '.join(map(str, later_filed))}: their opening carries {year}'s "
            f"closing. Withdraw those filings first."
        )

    now = datetime.datetime.now(datetime.UTC).isoformat()
    for row in rows:
        conn.execute(
            "UPDATE year_snapshots SET superseded_at = ?, superseded_by = ? WHERE id = ?",
            (now, reopened_by, row["id"]),
        )
        log_audit(
            conn,
            reopened_by,
            "reopen",
            "fiscal_year",
            row["year"],
            {
                "snapshot_id": {"old": row["id"], "new": None},
                "reopened_with": year,
                "reason": reason,
            },
        )

    logger.info(
        "reopen_year: years=%s superseded snapshot_ids=%s by=%s",
        [r["year"] for r in rows],
        [r["id"] for r in rows],
        reopened_by,
    )
    return {
        "year": year,
        "status": "reopened",
        "reopened_years": [r["year"] for r in rows],
        "superseded_snapshot_id": rows[0]["id"],
        "superseded_at": now,
    }


# ---------------------------------------------------------------------------
# Filing status — two independent, sequential stages
#
# The accounting close (year_snapshots) freezes the books. Filing is a distinct,
# downstream milestone with two stages tracked by ``annual_filings``:
#
#   1. BNB — the annual accounts are deposited at the Banque Nationale. Filing
#      the BNB creates the row (bnb_filed_at set), locks the BNB filing data,
#      and blocks reopening the year.
#   2. BizTax — the ISoc corporate tax return is filed afterwards. It can only
#      be filed once the BNB is filed, and locks only the BizTax filing data.
#
# BizTax stays open (editable) after the BNB is filed, until it is explicitly
# filed. Withdrawing is the reverse order: the BizTax filing must be withdrawn
# before the BNB filing. The year is "fully filed" only when both stages are set.
# ---------------------------------------------------------------------------


def is_bnb_filed(conn: Connection, year: int) -> bool:
    """Whether the BNB annual accounts have been filed for the year."""
    row = conn.execute("SELECT bnb_filed_at FROM annual_filings WHERE year = ?", (year,)).fetchone()
    return row is not None and row["bnb_filed_at"] is not None


def _filed_calendar_years(
    conn: Connection, stage_column: str, *, filed_before: str | None
) -> frozenset[int]:
    """Every calendar year of an exercise whose ``stage_column`` filing is set.

    A long first exercise (``pnl_year_groups``) is filed once, on its end year,
    and all its member years are filed with it. ``filed_before`` (an ISO date)
    keeps only the filings dated before that day — the date part of the
    recorded timestamp; ``None`` keeps every filing. Empty when nothing is
    filed — and when the table is absent, so a hand-built test schema behaves
    like a database with no filing.
    """
    if stage_column not in ("bnb_filed_at", "biztax_filed_at"):
        raise ValueError(f"unknown filing stage column {stage_column!r}")
    columns = "year" if filed_before is None else f"year, {stage_column} AS filed_at"
    try:
        rows = conn.execute(
            f"SELECT {columns} FROM annual_filings WHERE {stage_column} IS NOT NULL"
        ).fetchall()
    except Exception:
        return frozenset()
    if filed_before is not None:
        rows = [r for r in rows if str(r["filed_at"])[:10] < filed_before]
    if not rows:
        return frozenset()
    from komptine.biztax import _pnl_year_group_map

    groups = _pnl_year_group_map(conn)  # one read for every filed year
    years: set[int] = set()
    for r in rows:
        year = int(r["year"])
        years.update(groups.get(year, (year,)))
    return frozenset(years)


def bnb_filed_calendar_years(
    conn: Connection, *, filed_before: str | None = None
) -> frozenset[int]:
    """Every calendar year that belongs to a BNB-filed exercise.

    A long first exercise (``pnl_year_groups``) is filed once, on its end year,
    and all its member years are filed with it. A computation rule changed
    after a deposit keeps its old form for these years, so a filed year keeps
    the figures it was deposited with (see ``design/core-principles.md``).
    Empty when nothing is filed — and when the table is absent, so a
    hand-built test schema behaves like a database with no deposit.
    ``filed_before`` (an ISO date) keeps only the deposits made before that
    day: a rule introduced on a given day keeps its old form for the exercises
    deposited without it (``vat.vat_line_rules_legacy_years``).
    """
    return _filed_calendar_years(conn, "bnb_filed_at", filed_before=filed_before)


#: The rules a BNB-filed exercise reads in the form it was frozen with, and when each took
#: effect on ``master`` (UTC; ``design/core-principles.md``, « A rule changed after a deposit
#: keeps its old form »). A snapshot records the ones it was frozen with
#: (``metadata_json["rules"]``). One from before that record is read by what it holds where
#: it can tell (:data:`_SNAPSHOT_EVIDENCE`), else by its ``closed_at`` against these times.
SNAPSHOT_RULES: dict[str, str] = {
    # classes 69/79 stay out of the result (``reports._appropriation_split``)
    "appropriation_outside_result": "2026-10-29T13:35:21+00:00",
    # the wrong-side rule follows ``accounts.is_contra_account`` (``reports.filed_wrong_side_rule``)
    "wrong_side_contra": "2026-10-29T13:35:21+00:00",
    # note 6.1.3 reads the 28x9 write-downs (``bnb.compute_annual_accounts``)
    "note_613_write_downs": "2026-10-29T13:35:21+00:00",
    # rubric 19 inside 10/15, shown positive (``bnb._advances_as_deposited``)
    "rubric_19_in_equity": "2026-10-29T16:22:39+00:00",
    # rubrics 66A/66B/76A/76B follow the legal chart (``bnb._non_recurring_split``)
    "non_recurring_legal_chart": "2026-12-24T17:40:22+00:00",
    # realised gains and losses 752/652 shown gross (``reports._pretax_pnl``)
    "realised_gains_gross": "2026-12-24T17:40:22+00:00",
}


def _realised_gross(pnl: dict, trial_balance: list) -> bool | None:
    """Whether a snapshot's P&L shows 752/652 in the gross form; None when it cannot tell.

    The frozen trial balance is always gross, and gives each account's signed amount for the
    year: the gross form shows each of them on its own account (652 at -90 for a reversal of
    90 credited there), the net form their difference on the side of its sign (+90 on 752).
    The frozen P&L is matched against both: 300.00 on 752 and 100.00 on 652 read 200.00 on
    752 netted, a reversal of 90 on 652 reads 90 on 752 netted. Where both forms give the
    same lines (one account with a positive amount, or none), the year alone does not tell:
    both forms read it the same, but not a long exercise whose window nets its years
    together (:func:`old_form_years`). A P&L that matches neither is read by its own lines:
    752 and 652 side by side, or a line below zero, are the gross form.
    """
    cent = Decimal("0.01")

    def period(code: str) -> Decimal:
        return sum(
            (
                Decimal(str(r.get("period_credit") or "0"))
                - Decimal(str(r.get("period_debit") or "0"))
                for r in trial_balance
                if str(r.get("account_code")) == code
            ),
            Decimal("0"),
        )

    gain, loss = period("752"), -period("652")
    gross = {code: v.quantize(cent) for code, v in (("752", gain), ("652", loss)) if v}
    total = (gain - loss).quantize(cent)
    net = {"752": total} if total > 0 else ({"652": -total} if total < 0 else {})
    rows = [r for r in pnl.get("rows") or () if str(r.get("account_code")) in ("752", "652")]
    shown = {
        str(r["account_code"]): Decimal(str(r.get("amount") or "0")).quantize(cent)
        for r in rows
        if Decimal(str(r.get("amount") or "0"))
    }
    if gross != net:
        if shown == gross:
            return True
        if shown == net:
            return False
    if {"752", "652"} <= {str(r["account_code"]) for r in rows}:
        return True
    if any(Decimal(str(r.get("amount") or "0")) < 0 for r in rows):
        return True
    return None


#: What a snapshot's own P&L says of the two rules that change it, for a snapshot frozen
#: before it recorded its rules. ``appropriation_rows`` came with the 69/79 rule.
_SNAPSHOT_EVIDENCE = {
    "appropriation_outside_result": lambda pnl, _trial_balance: "appropriation_rows" in pnl,
    "realised_gains_gross": _realised_gross,
}


def _utc(stamp: str) -> datetime.datetime:
    moment = datetime.datetime.fromisoformat(str(stamp).strip().replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.UTC)


def _closed_after(rule: str, row) -> bool:
    """Whether the snapshot ``row`` was closed once ``rule`` was on ``master``."""
    if not row["closed_at"]:
        return False
    return _utc(row["closed_at"]) >= _utc(SNAPSHOT_RULES[rule])


def _frozen_with(rule: str, row) -> bool | None:
    """Whether the snapshot ``row`` was frozen with ``rule``; None when its P&L cannot tell."""
    rules = json.loads(row["metadata_json"] or "{}").get("rules")
    if rules is not None:
        return rule in rules
    evidence = _SNAPSHOT_EVIDENCE.get(rule)
    if evidence is not None:
        return evidence(
            json.loads(row["pnl_json"] or "{}"), json.loads(row["trial_balance_json"] or "[]")
        )
    return _closed_after(rule, row)


def old_form_years(conn: Connection, rule: str) -> frozenset[int]:
    """Calendar years of the BNB-filed exercises whose snapshot was frozen without ``rule``.

    Such a year keeps the form it was deposited with. One frozen with the rule keeps the
    rule, so recording its filing moves none of its figures. A snapshot whose own figures
    cannot tell (a P&L both forms read the same, a trial balance without the lines the
    positions derive) is read by when it was closed: before the rule no P&L was shown in
    its form, after it every one was, until snapshots recorded their rules. That matters
    beyond the year: a window over several filed years nets them together when all of them
    keep the old form (300.00 on 752 in 2024 and 100.00 on 652 in 2025 read 200.00 on 752),
    and a long first exercise is one deposit. A filed year with no snapshot of its own
    reads the latest snapshot of its exercise; with none at all it keeps the old form.
    """
    if rule not in SNAPSHOT_RULES:
        raise ValueError(f"unknown rule {rule!r}")
    filed = bnb_filed_calendar_years(conn)
    if not filed:
        return frozenset()
    snapshots = {
        int(row["year"]): row
        for row in conn.execute(
            "SELECT year, closed_at, metadata_json, pnl_json, trial_balance_json"
            " FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    frozen_with = {}
    for year, row in snapshots.items():
        told = _frozen_with(rule, row)
        frozen_with[year] = _closed_after(rule, row) if told is None else told
    from komptine.biztax import _pnl_year_group_map

    groups = _pnl_year_group_map(conn)
    old = set()
    for year in filed:
        if year in frozen_with:
            with_rule = frozen_with[year]
        else:
            members = [y for y in groups.get(year, (year,)) if y in frozen_with]
            with_rule = frozen_with[max(members)] if members else False
        if not with_rule:
            old.add(year)
    return frozenset(old)


#: The ISoc computation rules an ISoc return records when it is marked filed
#: (:func:`mark_biztax_filed`, ``annual_filings.biztax_rules``), and what each one changes.
#: A filed return lacking one keeps the form it was filed with — every return recorded
#: before this record, whatever its date (:func:`biztax_old_form_years`): a date says when
#: a return was marked filed, not which computation it was filed from. Withdrawn and filed
#: again, a return records the rules in force then.
BIZTAX_RULES: dict[str, str] = {
    # one art. 66 rate for every year of a taxable period (``vehicles.period_start_year``)
    "car_rate_by_period": "a car's rate goes by the year its taxable period begins in",
    # a shared vehicle account: each car's share at its own rate (``vehicles.car_cost_shares``)
    "car_costs_shared_by_car": "a shared car account adds back what each car's share does",
}


def biztax_old_form_years(conn: Connection, rule: str) -> frozenset[int]:
    """Calendar years of the exercises whose ISoc return is filed without ``rule``.

    Such a return keeps the form it was filed with: its record (``biztax_rules``) lacks the
    rule, or it has none — recorded before the record existed. Exercise-aware like
    :func:`biztax_filed_calendar_years`: the member years of a long first exercise are
    filed with its end year. A return not filed gets every rule.
    """
    if rule not in BIZTAX_RULES:
        raise ValueError(f"unknown ISoc rule {rule!r}")
    try:
        rows = conn.execute(
            "SELECT year, biztax_rules FROM annual_filings WHERE biztax_filed_at IS NOT NULL"
        ).fetchall()
    except OperationalError:
        # A database the migration has not reached records no rules: every filed return
        # lacks them (and a hand-built schema without the table has none filed).
        return biztax_filed_calendar_years(conn, filed_before=None)
    lacking = [
        int(r["year"])
        for r in rows
        if r["biztax_rules"] is None or rule not in json.loads(r["biztax_rules"])
    ]
    if not lacking:
        return frozenset()
    from komptine.biztax import _pnl_year_group_map

    groups = _pnl_year_group_map(conn)
    return frozenset(y for year in lacking for y in groups.get(year, (year,)))


def snapshot_tax_provision(conn: Connection, year: int) -> Decimal | None:
    """The 670/450 provision the current snapshot of ``year`` froze for its own exercise.

    The snapshot's whole tax charge less the prior-period catch-up it carried (a snapshot
    frozen before the catch-up existed carries none). None without a snapshot, or one that
    holds no provision. Read-time only: what a deposited exercise carried, for the fill
    sheet to name when the provision komptine computes for it now differs and nothing
    records the deposited one (``biztax.filed_provision``).
    """
    row = conn.execute(
        "SELECT pnl_json FROM year_snapshots WHERE year = ? AND superseded_at IS NULL", (year,)
    ).fetchone()
    if row is None:
        return None
    pnl = json.loads(row["pnl_json"] or "{}")
    if "tax_provision" not in pnl:
        return None
    catchup = Decimal(str(pnl["tax_catchup"])) if "tax_catchup" in pnl else Decimal("0")
    return (Decimal(str(pnl["tax_provision"])) - catchup).quantize(Decimal("0.01"))


def biztax_filed_calendar_years(conn: Connection, *, filed_before: str | None) -> frozenset[int]:
    """Every calendar year that belongs to an exercise whose ISoc return is filed.

    The BizTax sibling of :func:`bnb_filed_calendar_years`, exercise-aware the
    same way. ``filed_before`` (an ISO date) keeps only the returns filed
    before that day, ``None`` every filed return: a tax rule introduced on a
    given day keeps its old form for the returns filed before it — they were
    filed without it — while a return filed on or after that day was filed
    with it and keeps it (``komptine.write_downs.rule_applies``). A BNB deposit
    alone does not put a year here: its return is still to be filed.
    """
    return _filed_calendar_years(conn, "biztax_filed_at", filed_before=filed_before)


def is_biztax_filed(conn: Connection, year: int) -> bool:
    """Whether the ISoc/BizTax return has been filed for the year."""
    row = conn.execute(
        "SELECT biztax_filed_at FROM annual_filings WHERE year = ?", (year,)
    ).fetchone()
    return row is not None and row["biztax_filed_at"] is not None


def is_year_filed(conn: Connection, year: int) -> bool:
    """Whether BOTH stages — BNB annual accounts and ISoc — have been filed."""
    return is_bnb_filed(conn, year) and is_biztax_filed(conn, year)


def no_deposit_approval(conn: Connection, year: int) -> dict | None:
    """What stage 1 of ``year`` stands for when no deposit is due, or None.

    A partnership's recorded « no deposit » decision (art. 3:9 CSA,
    ``bnb.load_no_deposit``) makes stage 1 the partners' approval of the annual
    accounts instead of a deposit: ``{ground, limb, basis, approved_on}``, the
    date being the year's own approval date (None until recorded). Derived at
    read time; the decision cannot be cleared while stage 1 stands, so a year
    never changes from approved to deposited behind its row.
    """
    from komptine.bnb import load_filing_data, load_no_deposit

    decision = load_no_deposit(conn, year)
    if decision is None:
        return None
    identification = load_filing_data(conn, year, "identification") or {}
    return {
        "ground": decision.ground,
        "limb": decision.limb,
        "basis": decision.basis,
        "approved_on": identification.get("approval_date"),
    }


def get_filing_info(conn: Connection, year: int) -> dict | None:
    """Filing metadata for a year, or None if neither stage is filed.

    Returns a dict with two nested stages, each ``None`` until that stage is
    filed: ``bnb`` ({filed_at, filed_by, reference, no_deposit}) and ``biztax``
    ({filed_at, filed_by, reference, rules}), plus a shared ``notes`` field.
    ``bnb.no_deposit`` is None for a deposit and :func:`no_deposit_approval`'s
    dict for a partnership's year approved without one. ``biztax.rules`` lists the
    ISoc rules the return was filed with (:data:`BIZTAX_RULES`), ``[]`` for a return
    recorded before they were.
    """
    row = conn.execute("SELECT * FROM annual_filings WHERE year = ?", (year,)).fetchone()
    if row is None:
        return None
    return {
        "year": row["year"],
        "bnb": {
            "filed_at": row["bnb_filed_at"],
            "filed_by": row["bnb_filed_by"],
            "reference": row["bnb_reference"],
            "no_deposit": no_deposit_approval(conn, year),
        }
        if row["bnb_filed_at"]
        else None,
        "biztax": {
            "filed_at": row["biztax_filed_at"],
            "filed_by": row["biztax_filed_by"],
            "reference": row["biztax_reference"],
            # A database the migration has not reached records none.
            "rules": json.loads(row["biztax_rules"] or "[]")
            if "biztax_rules" in row.keys()  # noqa: SIM118 - a Row's `in` reads its values
            else [],
        }
        if row["biztax_filed_at"]
        else None,
        "notes": row["notes"],
    }


def mark_bnb_filed(
    conn: Connection,
    year: int,
    filed_by: str,
    *,
    reference: str | None = None,
    notes: str | None = None,
) -> dict:
    """Record that the BNB annual accounts are filed (stage 1).

    Requires the year to be closed (accounting close precedes filing) and the
    BNB not already filed. Locks the BNB filing data and blocks reopening until
    withdrawn via :func:`withdraw_bnb_filing`.

    For a partnership's year with a recorded « no deposit » decision (art. 3:9
    CSA) the same row records that the partners approved the annual accounts:
    it needs their approval date (the year's own ``approval_date``), and the
    result says ``approved`` instead of ``filed``. Every guard keyed on stage 1
    then protects the year as it protects a deposited one.
    """
    require_corporate(conn)
    approval = no_deposit_approval(conn, year)
    if approval is not None:
        return _mark_approved_without_deposit(
            conn, year, filed_by, approval, reference=reference, notes=notes
        )
    if not is_year_closed(conn, year):
        raise KomptineError(
            f"Year {year} must be closed before the BNB annual accounts can be filed"
        )
    if is_bnb_filed(conn, year):
        raise KomptineError(f"Year {year} BNB annual accounts are already filed")

    now = datetime.datetime.now(datetime.UTC).isoformat()
    conn.execute(
        "INSERT INTO annual_filings "
        "(year, bnb_filed_at, bnb_filed_by, bnb_reference, notes) "
        "VALUES (?, ?, ?, ?, ?)",
        (year, now, filed_by, reference, notes),
    )
    conn.commit()
    logger.info("mark_bnb_filed: year=%d by=%s", year, filed_by)
    return {
        "year": year,
        "stage": "bnb",
        "status": "filed",
        "filed_at": now,
        "filed_by": filed_by,
    }


def _mark_approved_without_deposit(
    conn: Connection,
    year: int,
    recorded_by: str,
    approval: dict,
    *,
    reference: str | None,
    notes: str | None,
) -> dict:
    """Stage 1 of a year that owes no deposit: the partners' approval, recorded."""
    from komptine.bnb import no_deposit_contradiction

    if not is_year_closed(conn, year):
        raise KomptineError(
            f"Year {year} must be closed before the approval of its annual accounts is recorded"
        )
    if is_bnb_filed(conn, year):
        raise KomptineError(f"Year {year} annual accounts are already recorded as approved")
    contradiction = no_deposit_contradiction(conn, year, approval["ground"])
    if contradiction:
        raise KomptineError(
            f"Year {year}: {contradiction} — correct one of the two decisions first"
        )
    if not approval["approved_on"]:
        raise KomptineError(
            f"Year {year}: record the date the partners approved the annual accounts first"
            f" (komptine bnb identity set --year {year} --approval-date YYYY-MM-DD"
            " --username <you>)"
        )

    now = datetime.datetime.now(datetime.UTC).isoformat()
    conn.execute(
        "INSERT INTO annual_filings "
        "(year, bnb_filed_at, bnb_filed_by, bnb_reference, notes) "
        "VALUES (?, ?, ?, ?, ?)",
        (year, now, recorded_by, reference, notes),
    )
    conn.commit()
    logger.info("mark_bnb_filed: year=%d by=%s (approved, no deposit)", year, recorded_by)
    return {
        "year": year,
        "stage": "bnb",
        "status": "approved",
        "filed_at": now,
        "filed_by": recorded_by,
        "approved_on": approval["approved_on"],
        "no_deposit": approval["limb"],
    }


@holds("Filing this ISoc return")
def mark_biztax_filed(
    conn: Connection,
    year: int,
    filed_by: str,
    *,
    reference: str | None = None,
    notes: str | None = None,
) -> dict:
    """Record that the ISoc/BizTax return is filed (stage 2).

    Requires the BNB annual accounts to be filed first and the ISoc not already
    filed. Locks the BizTax filing data until withdrawn via
    :func:`withdraw_biztax_filing`. Judged like any write on a locked year
    (``locked_years.hold``): filed with the rules in force, the return changes how a later
    filed return reads this year, and that is refused until the later return is withdrawn.

    A year whose stage 1 is the partners' approval (no deposit, art. 3:9 CSA) has
    its ground read again here (``bnb.no_deposit_contradiction``): the size
    decision and the year's identification stay open after stage 1, and a year
    that turns out to owe its deposit is not finished without it.
    """
    require_corporate(conn)
    approval = no_deposit_approval(conn, year)
    if not is_bnb_filed(conn, year):
        if approval is not None:
            raise KomptineError(
                f"Year {year}: the partners' approval of the annual accounts must be recorded"
                " before the ISoc return"
            )
        raise KomptineError(f"Year {year} BNB annual accounts must be filed before the ISoc return")
    if is_biztax_filed(conn, year):
        raise KomptineError(f"Year {year} ISoc return is already filed")
    if approval is not None:
        from komptine.bnb import no_deposit_contradiction

        contradiction = no_deposit_contradiction(conn, year, approval["ground"])
        if contradiction:
            raise KomptineError(
                f"Year {year}: {contradiction} — correct one of the two decisions first; if"
                " the deposit is due after all, withdraw the record of the partners' approval"
                " and the « no deposit » decision, and deposit the annual accounts"
            )

    now = datetime.datetime.now(datetime.UTC).isoformat()
    # The rules the return was computed with: it keeps them once filed (BIZTAX_RULES).
    rules = json.dumps(sorted(BIZTAX_RULES))
    if notes is not None:
        conn.execute(
            "UPDATE annual_filings SET biztax_filed_at = ?, biztax_filed_by = ?, "
            "biztax_reference = ?, biztax_rules = ?, notes = ? WHERE year = ?",
            (now, filed_by, reference, rules, notes, year),
        )
    else:
        conn.execute(
            "UPDATE annual_filings SET biztax_filed_at = ?, biztax_filed_by = ?, "
            "biztax_reference = ?, biztax_rules = ? WHERE year = ?",
            (now, filed_by, reference, rules, year),
        )
    conn.commit()
    logger.info("mark_biztax_filed: year=%d by=%s", year, filed_by)
    return {
        "year": year,
        "stage": "biztax",
        "status": "filed",
        "filed_at": now,
        "filed_by": filed_by,
    }


def withdraw_bnb_filing(conn: Connection, year: int, withdrawn_by: str) -> dict:
    """Withdraw the BNB filing (stage 1), unlocking its data and reopening.

    The ISoc return must be withdrawn first (filing order is BNB then BizTax, so
    withdrawal is the reverse). Removes the row entirely.
    """
    require_corporate(conn)
    if not is_bnb_filed(conn, year):
        raise KomptineError(f"Year {year} BNB annual accounts are not filed")
    if is_biztax_filed(conn, year):
        if no_deposit_approval(conn, year) is not None:
            raise KomptineError(
                f"Year {year} ISoc return must be withdrawn before the record of the partners'"
                " approval"
            )
        raise KomptineError(f"Year {year} ISoc return must be withdrawn before the BNB filing")

    conn.execute("DELETE FROM annual_filings WHERE year = ?", (year,))
    conn.commit()
    logger.info("withdraw_bnb_filing: year=%d by=%s", year, withdrawn_by)
    return {"year": year, "stage": "bnb", "status": "withdrawn"}


@holds("Withdrawing this ISoc return", filed_way_out=FILED_PROVISION_WAY_OUT)
def withdraw_biztax_filing(conn: Connection, year: int, withdrawn_by: str) -> dict:
    """Withdraw the ISoc/BizTax filing (stage 2), unlocking its data.

    Leaves the BNB filing in place; the row remains (BizTax fields cleared), and so does
    the rules record (``biztax_rules``) clear: the return open again reads the rules in
    force. A return filed without one of them then computes another provision, which a
    deposited exercise must not take silently: the withdrawal is judged like any write on
    a locked year (``locked_years.hold``) and refused until the deposited provision is
    recorded (``biztax.save_filed_provision``, allowed while the return is filed).
    """
    require_corporate(conn)
    if not is_biztax_filed(conn, year):
        raise KomptineError(f"Year {year} ISoc return is not filed")

    conn.execute(
        "UPDATE annual_filings SET biztax_filed_at = NULL, biztax_filed_by = NULL, "
        "biztax_reference = NULL, biztax_rules = NULL WHERE year = ?",
        (year,),
    )
    conn.commit()
    logger.info("withdraw_biztax_filing: year=%d by=%s", year, withdrawn_by)
    return {"year": year, "stage": "biztax", "status": "withdrawn"}


def check_bnb_not_filed(conn: Connection, year: int) -> None:
    """Raise if the BNB annual accounts are filed (BNB data / reopen locked)."""
    if is_bnb_filed(conn, year):
        if no_deposit_approval(conn, year) is not None:
            raise KomptineError(
                f"Year {year} annual accounts are recorded as approved by the partners (no"
                " deposit, art. 3:9 CSA) — withdraw that record before modifying its data or"
                " reopening the year"
            )
        raise KomptineError(
            f"Year {year} BNB annual accounts are filed — withdraw the BNB "
            f"filing before modifying its data or reopening the year"
        )


def check_biztax_not_filed(conn: Connection, year: int) -> None:
    """BizTax writers require an applicable ISoc return that has yet to be filed."""
    require_corporate(conn)
    if is_biztax_filed(conn, year):
        raise KomptineError(
            f"Year {year} ISoc return is filed — withdraw the ISoc filing before modifying its data"
        )


def is_year_closed(conn: Connection, year: int) -> bool:
    """Check whether a year has a current (non-superseded) snapshot."""
    row = conn.execute(
        "SELECT 1 FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
        (year,),
    ).fetchone()
    return row is not None


def _closed_year_correction_active(conn: Connection) -> bool:
    """Whether a sanctioned closed-year correction override is currently held.

    ``post_closed_year_correction`` holds the ``closed_year_correction_active``
    marker for the duration of its writes so the DB-level safety triggers stand
    down.  This lets the *application-level* guard stand down in the same window
    — so a sanctioned correction context may also rebook / re-allocate (not only
    insert OD entries), matching the trigger behaviour.  The marker is only ever
    held transiently inside such a context (and always cleared in a ``finally``).
    """
    return (
        conn.execute("SELECT 1 FROM closed_year_correction_active LIMIT 1").fetchone() is not None
    )


def check_year_closed(conn: Connection, year: int) -> None:
    """Raise YearClosedError if the given year is closed.

    Stands down while a sanctioned closed-year correction is active (see
    ``_closed_year_correction_active``), mirroring the DB safety triggers.
    """
    if is_year_closed(conn, year) and not _closed_year_correction_active(conn):
        raise YearClosedError(year)


def check_year_closed_for_date(conn: Connection, date: str) -> None:
    """Raise YearClosedError if the year of the given date is closed."""
    check_year_closed(conn, exercise_of(conn, date))


def date_lock(conn: Connection, date: str | None) -> tuple[int, str] | None:
    """``(year, lock)`` when the exercise ``date`` falls in is locked (:func:`year_lock`).

    None for an unlocked exercise, and for a missing or malformed date.
    """
    if not date or not date[:4].isdigit():
        return None
    year = exercise_of(conn, date)
    lock = year_lock(conn, year)
    return None if lock is None else (year, lock)


def year_lock(conn: Connection, year: int) -> str | None:
    """Why a year's figures must not move now: ``"BNB-filed"``, ``"closed"`` or None.

    A filed year reads as filed (it is closed too), and so does every year of a
    long first exercise, deposited once on its end year
    (:func:`bnb_filed_calendar_years`). A closed year stands down while a
    sanctioned closed-year correction is active, as :func:`check_year_closed` does.
    """
    if year in bnb_filed_calendar_years(conn):
        return M_("BNB-filed", ctx="year_lock")
    if is_year_closed(conn, year) and not _closed_year_correction_active(conn):
        return M_("closed", ctx="year_lock")
    return None


def locked_years(conn: Connection) -> dict[int, str]:
    """Every year :func:`year_lock` locks now, with its lock, in one query.

    The same rule as :func:`year_lock`, for a caller that asks about every year at
    once (``locked_years.hold``): a filed year reads as filed, with every year of
    its exercise, a closed one as closed unless a sanctioned closed-year correction
    is active.
    """
    rows = conn.execute(
        "SELECT year, 'filed' AS state FROM annual_filings WHERE bnb_filed_at IS NOT NULL "
        "UNION ALL SELECT year, 'closed' FROM year_snapshots WHERE superseded_at IS NULL "
        "UNION ALL SELECT NULL, 'correcting' "
        "WHERE EXISTS (SELECT 1 FROM closed_year_correction_active)"
    ).fetchall()
    states = {(r["state"], r["year"]) for r in rows}
    filed = {year for state, year in states if state == "filed"}
    if filed:  # a long exercise is deposited once, under its last year
        from komptine.biztax import _pnl_year_group_map

        groups = _pnl_year_group_map(conn)
        filed = {member for year in filed for member in groups.get(year, (year,))}
    closed = {year for state, year in states if state == "closed"} - filed
    if ("correcting", None) in states:
        closed = set()
    locks = {year: M_("BNB-filed", ctx="year_lock") for year in filed}
    locks.update({year: M_("closed", ctx="year_lock") for year in closed})
    return locks


def lock_way_out(lock: str, year: int) -> str:
    """What a refusal on a :func:`year_lock` tells its reader to do first."""
    if lock == "BNB-filed":
        return "Withdraw the BNB filing first."
    return f"A superuser reopens year {year} first."


def get_snapshot_info(conn: Connection, year: int) -> dict | None:
    """Get current-snapshot metadata for a year, or None if not closed.

    Includes ``history_count`` = total snapshots on record for the year
    (current + superseded), so callers can surface that prior closes exist.
    """
    row = conn.execute(
        "SELECT id, year, closed_at, closed_by FROM year_snapshots "
        "WHERE year = ? AND superseded_at IS NULL",
        (year,),
    ).fetchone()
    if row is None:
        return None
    history_count = conn.execute(
        "SELECT COUNT(*) AS n FROM year_snapshots WHERE year = ?", (year,)
    ).fetchone()["n"]
    return {
        "snapshot_id": row["id"],
        "year": row["year"],
        "closed_at": row["closed_at"],
        "closed_by": row["closed_by"],
        "history_count": history_count,
    }


def list_snapshots(conn: Connection, year: int) -> list[dict]:
    """List all snapshots for a year, newest first (current row first).

    The current snapshot has ``superseded_at`` None; superseded rows record
    when and by whom they were reopened. Heavy JSON payloads are omitted.
    """
    rows = conn.execute(
        "SELECT id, year, closed_at, closed_by, superseded_at, superseded_by "
        "FROM year_snapshots WHERE year = ? "
        "ORDER BY (superseded_at IS NULL) DESC, closed_at DESC",
        (year,),
    ).fetchall()
    return [
        {
            "snapshot_id": r["id"],
            "year": r["year"],
            "closed_at": r["closed_at"],
            "closed_by": r["closed_by"],
            "superseded_at": r["superseded_at"],
            "superseded_by": r["superseded_by"],
            "is_current": r["superseded_at"] is None,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Accruals / deferrals (comptes de régularisation, 490-493)
# ---------------------------------------------------------------------------

_ACCRUAL_ACCOUNT = {
    # (is_expense, direction) → PCMN account
    (True, "forward"): "490",  # Charges à reporter (prepaid expense)
    (True, "backward"): "492",  # Charges à imputer (accrued expense)
    (False, "forward"): "493",  # Produits à reporter (deferred income)
    (False, "backward"): "491",  # Produits acquis (accrued income)
}


def _resolve_pnl_account(conn: Connection, bank_tx_id: int) -> tuple[str, str]:
    """Find the P&L account and bank account for a booked bank transaction.

    Returns (pnl_account_code, bank_account_code).
    """
    row = conn.execute(
        "SELECT je.id, bt.account_code "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "WHERE je.bank_transaction_id = ?",
        (bank_tx_id,),
    ).fetchone()
    if row is None:
        raise KomptineError(
            f"Bank transaction {bank_tx_id} has no journal entry (must be booked first)"
        )
    entry_id = row["id"]
    bank_account = row["account_code"]

    lines = conn.execute(
        "SELECT account_code FROM journal_entry_lines WHERE entry_id = ? AND account_code != ?",
        (entry_id, bank_account),
    ).fetchall()
    if len(lines) == 0:
        raise KomptineError(
            f"Journal entry {entry_id} has no non-bank line — cannot determine P&L account"
        )
    if len(lines) > 1:
        codes = ", ".join(r["account_code"] for r in lines)
        raise KomptineError(
            f"Journal entry {entry_id} has multiple non-bank lines ({codes}). "
            f"Specify pnl_account explicitly."
        )
    return lines[0]["account_code"], bank_account


def _net_pnl_base_for_tx(conn: Connection, bank_transaction_id: int, pnl_account: str) -> Decimal:
    """Return the VAT-expanded net amount the bank entry books to *pnl_account*.

    The stored bank entry is 2-line gross (bank ↔ expense/income), but after
    VAT expansion the P&L line carries the *net* base — gross minus recoverable
    VAT, which is split to 411/451. Accruals must defer this net P&L amount, not
    the gross bank amount: the VAT is a 411/451 receivable/payable that belongs
    to its own VAT-return period and must not ride along in a P&L accrual.

    Falls back to the gross line amount when there is no recoverable VAT
    (undocumented txs, autoliquidation, fully non-deductible VAT) — in those
    cases ``expand_entry_vat`` returns the entry unchanged, so net == gross.
    """
    from komptine.journal import expand_entry_vat, get_journal_entry

    row = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?",
        (bank_transaction_id,),
    ).fetchone()
    if row is None:
        # Shown as the drift's error on the year-end page (accrual_drift_audit).
        raise KomptineError(
            M_(
                "Bank transaction {id} has no journal entry (must be booked first)",
                id=bank_transaction_id,
            )
        )
    entry = get_journal_entry(conn, row["id"])
    expanded = expand_entry_vat(conn, entry)
    net = sum(
        (line.debit - line.credit for line in expanded.lines if line.account_code == pnl_account),
        Decimal("0"),
    )
    return abs(net)


def preview_accrual(
    conn: Connection,
    bank_transaction_id: int,
    direction: str,
    percentage: Decimal,
    pnl_account: str | None = None,
) -> dict:
    """Return a preview of what create_accrual would produce, without writing."""
    if direction not in ("forward", "backward"):
        raise KomptineError(f"Invalid direction: {direction!r} (must be 'forward' or 'backward')")

    tx = conn.execute(
        "SELECT bt.id, bt.amount, bt.tx_date, bt.account_code, "
        "       bt.counterparty_name, e.name AS entity_name "
        "FROM bank_transactions bt "
        "LEFT JOIN entities e ON e.id = bt.entity_id "
        "WHERE bt.id = ?",
        (bank_transaction_id,),
    ).fetchone()
    if tx is None:
        raise KomptineError(f"Bank transaction {bank_transaction_id} not found")

    existing = conn.execute(
        "SELECT id FROM accruals WHERE bank_transaction_id = ? AND direction = ?",
        (bank_transaction_id, direction),
    ).fetchone()
    if existing:
        raise KomptineError(
            f"An accrual already exists for bank transaction {bank_transaction_id} "
            f"with direction '{direction}' (accrual id={existing['id']})"
        )

    tx_amount = Decimal(tx["amount"])
    closing = load_closing(conn)
    tx_year = closing.year_of(tx["tx_date"])
    is_expense = tx_amount < 0

    if pnl_account is None:
        pnl_account, _ = _resolve_pnl_account(conn, bank_transaction_id)

    accrual_account = _ACCRUAL_ACCOUNT[(is_expense, direction)]
    net_base = _net_pnl_base_for_tx(conn, bank_transaction_id, pnl_account)
    deferred_amount = (net_base * percentage / Decimal("100")).quantize(Decimal("0.01"))
    target_year = tx_year + 1 if direction == "forward" else tx_year - 1

    if direction == "forward":
        source_date = closing.end(tx_year)
        target_date = closing.start(target_year)
    else:
        source_date = closing.start(tx_year)
        target_date = closing.end(target_year)

    entity_label = tx["entity_name"] or tx["counterparty_name"] or f"TX #{bank_transaction_id}"

    return {
        "dry_run": True,
        "bank_transaction_id": bank_transaction_id,
        "entity": entity_label,
        "tx_date": tx["tx_date"],
        "tx_amount": str(tx_amount),
        "direction": direction,
        "percentage": str(percentage),
        "net_base": str(net_base),
        "deferred_amount": str(deferred_amount),
        "pnl_account": pnl_account,
        "accrual_account": accrual_account,
        "source_date": source_date,
        "target_date": target_date,
    }


def create_accrual(
    conn: Connection,
    bank_transaction_id: int,
    direction: str,
    percentage: Decimal,
    pnl_account: str | None = None,
    *,
    username: str,
    reason: str,
) -> dict:
    """Create an accrual/deferral for a bank transaction.

    Creates two OD journal entries: one in the source year (bank TX year) to
    reverse the P&L portion, one in the target year to recognize it. The
    accrual moves profit between two years and its percentage is a judgment
    (the share of a premium that covers the next year, say), so ``username``
    and ``reason`` are mandatory and an audit row on the accrual records the
    pair with them.

    Returns a dict with the accrual id and both entry ids.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.journal import JournalEntryLine, create_journal_entry

    username, reason = require_audit_identity("create_accrual", username=username, reason=reason)
    if direction not in ("forward", "backward"):
        raise KomptineError(f"Invalid direction: {direction!r} (must be 'forward' or 'backward')")
    if percentage <= 0 or percentage > Decimal("100"):
        raise KomptineError(
            f"Percentage must be between 0 (exclusive) and 100 (inclusive), got {percentage}"
        )

    tx = conn.execute(
        "SELECT bt.id, bt.amount, bt.tx_date, bt.account_code, "
        "       bt.counterparty_name, e.name AS entity_name "
        "FROM bank_transactions bt "
        "LEFT JOIN entities e ON e.id = bt.entity_id "
        "WHERE bt.id = ?",
        (bank_transaction_id,),
    ).fetchone()
    if tx is None:
        raise KomptineError(f"Bank transaction {bank_transaction_id} not found")

    closing = load_closing(conn)
    tx_year = closing.year_of(tx["tx_date"])
    target_year = tx_year + 1 if direction == "forward" else tx_year - 1
    check_year_closed(conn, tx_year)
    check_year_closed(conn, target_year)

    existing = conn.execute(
        "SELECT id FROM accruals WHERE bank_transaction_id = ? AND direction = ?",
        (bank_transaction_id, direction),
    ).fetchone()
    if existing:
        raise KomptineError(
            f"An accrual already exists for bank transaction {bank_transaction_id} "
            f"with direction '{direction}' (accrual id={existing['id']})"
        )

    tx_amount = Decimal(tx["amount"])
    is_expense = tx_amount < 0

    if pnl_account is None:
        pnl_account, _ = _resolve_pnl_account(conn, bank_transaction_id)

    acct = conn.execute(
        "SELECT code FROM accounts WHERE code = ? AND is_active = 1",
        (pnl_account,),
    ).fetchone()
    if acct is None:
        raise KomptineError(f"P&L account {pnl_account!r} not found or inactive")

    accrual_account = _ACCRUAL_ACCOUNT[(is_expense, direction)]

    acct49 = conn.execute("SELECT code FROM accounts WHERE code = ?", (accrual_account,)).fetchone()
    if acct49 is None:
        raise KomptineError(
            f"Accrual account {accrual_account} does not exist in the chart of accounts. "
            f"Create it before using accruals."
        )

    net_base = _net_pnl_base_for_tx(conn, bank_transaction_id, pnl_account)
    deferred_amount = (net_base * percentage / Decimal("100")).quantize(Decimal("0.01"))

    if direction == "forward":
        source_date = closing.end(tx_year)
        target_date = closing.start(target_year)
    else:
        source_date = closing.start(tx_year)
        target_date = closing.end(target_year)

    kind = "Deferral" if direction == "forward" else "Accrual"
    entity_label = tx["entity_name"] or tx["counterparty_name"] or f"TX #{bank_transaction_id}"

    # Source entry: remove % from P&L in bank TX year
    zero = Decimal(0)
    if is_expense:
        source_lines = [
            JournalEntryLine(account_code=accrual_account, debit=deferred_amount, credit=zero),
            JournalEntryLine(account_code=pnl_account, debit=zero, credit=deferred_amount),
        ]
    else:
        source_lines = [
            JournalEntryLine(account_code=pnl_account, debit=deferred_amount, credit=zero),
            JournalEntryLine(account_code=accrual_account, debit=zero, credit=deferred_amount),
        ]

    # Target entry: recognize % in P&L in other year (mirror of source)
    target_lines = [
        JournalEntryLine(
            account_code=source_lines[1].account_code,
            debit=deferred_amount,
            credit=zero,
        ),
        JournalEntryLine(
            account_code=source_lines[0].account_code,
            debit=zero,
            credit=deferred_amount,
        ),
    ]

    source_desc = f"{kind} {percentage}% — {entity_label} ({pnl_account} → {accrual_account})"
    target_desc = (
        f"{kind} reversal {percentage}% — {entity_label} ({accrual_account} → {pnl_account})"
    )
    source_entry_id = create_journal_entry(
        conn,
        source_date,
        "OD",
        source_desc,
        source_lines,
    )
    target_entry_id = create_journal_entry(
        conn,
        target_date,
        "OD",
        target_desc,
        target_lines,
    )

    conn.execute(
        "INSERT INTO accruals "
        "(bank_transaction_id, direction, percentage, amount, "
        "accrual_account, pnl_account, entry_id_source, entry_id_target) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            bank_transaction_id,
            direction,
            str(percentage),
            str(deferred_amount),
            accrual_account,
            pnl_account,
            source_entry_id,
            target_entry_id,
        ),
    )
    accrual_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    created = {
        "bank_transaction_id": bank_transaction_id,
        "direction": direction,
        "percentage": str(percentage),
        "amount": str(deferred_amount),
        "accrual_account": accrual_account,
        "pnl_account": pnl_account,
        "entry_id_source": source_entry_id,
        "entry_id_target": target_entry_id,
    }
    log_audit(
        conn,
        username,
        "create",
        "accrual",
        accrual_id,
        {"accrual": {"old": None, "new": created}, "reason": reason},
    )
    conn.commit()

    logger.info(
        "create_accrual: id=%d bank_tx=%d dir=%s pct=%s amt=%s acct=%s",
        accrual_id,
        bank_transaction_id,
        direction,
        percentage,
        deferred_amount,
        accrual_account,
    )
    return {
        "id": accrual_id,
        "bank_transaction_id": bank_transaction_id,
        "direction": direction,
        "percentage": str(percentage),
        "amount": str(deferred_amount),
        "accrual_account": accrual_account,
        "pnl_account": pnl_account,
        "entry_id_source": source_entry_id,
        "entry_id_target": target_entry_id,
    }


def list_accruals(conn: Connection, year: int) -> list[dict]:
    """List accruals whose source or target year matches the given year."""
    closing = load_closing(conn)
    rows = conn.execute(
        "SELECT a.*, "
        "  bt.tx_date, bt.amount AS tx_amount, bt.counterparty_name, "
        "  je_s.entry_date AS source_date, je_t.entry_date AS target_date "
        "FROM accruals a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN journal_entries je_s ON je_s.id = a.entry_id_source "
        "JOIN journal_entries je_t ON je_t.id = a.entry_id_target "
        f"WHERE {closing.sql_year('je_s.entry_date')} = ? "
        f"   OR {closing.sql_year('je_t.entry_date')} = ? "
        "ORDER BY a.created_at DESC",
        (year, year),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "bank_transaction_id": r["bank_transaction_id"],
            "direction": r["direction"],
            "percentage": r["percentage"],
            "amount": r["amount"],
            "accrual_account": r["accrual_account"],
            "pnl_account": r["pnl_account"],
            "entry_id_source": r["entry_id_source"],
            "entry_id_target": r["entry_id_target"],
            "tx_date": r["tx_date"],
            "tx_amount": r["tx_amount"],
            "counterparty_name": r["counterparty_name"],
            "source_date": r["source_date"],
            "target_date": r["target_date"],
        }
        for r in rows
    ]


def accrual_drift_audit(conn: Connection, year: int) -> list[dict]:
    """Flag accruals whose deferred amount no longer matches the underlying tx.

    Accrual OD entries freeze ``net_base × percentage`` at creation time (see
    ``_net_pnl_base_for_tx``). The bank entry's own P&L line, by contrast, is
    VAT-expanded at read time, so it tracks documentation changes live. When a
    document is matched or unmatched on an accrued transaction *after* the
    accrual was created, the frozen amount drifts from the current net base —
    re-stranding recoverable VAT (undocumented → documented) or under-deferring
    (documented → undocumented). Recreating the accrual clears the drift.

    Returns one entry per drifted accrual (empty list when all are consistent),
    scoped to accruals whose source or target year matches *year*. An accrual
    whose bank entry has gone missing is reported with ``error`` set.
    """
    drifted: list[dict] = []
    for a in list_accruals(conn, year):
        base = {
            "id": a["id"],
            "bank_transaction_id": a["bank_transaction_id"],
            "counterparty_name": a["counterparty_name"],
            "tx_date": a["tx_date"],
            "direction": a["direction"],
            "percentage": a["percentage"],
            "pnl_account": a["pnl_account"],
            "stored_amount": a["amount"],
        }
        try:
            net = _net_pnl_base_for_tx(conn, a["bank_transaction_id"], a["pnl_account"])
        except KomptineError as exc:
            drifted.append(
                {
                    **base,
                    "current_net_base": None,
                    "expected_amount": None,
                    "delta": None,
                    "error": _exception_text(exc),
                }
            )
            continue
        pct = Decimal(a["percentage"])
        expected = (net * pct / Decimal("100")).quantize(Decimal("0.01"))
        stored = Decimal(a["amount"])
        if expected != stored:
            drifted.append(
                {
                    **base,
                    "current_net_base": str(net),
                    "expected_amount": str(expected),
                    "delta": str((stored - expected).quantize(Decimal("0.01"))),
                    "error": None,
                }
            )
    return drifted


def delete_accrual(conn: Connection, accrual_id: int, *, username: str, reason: str) -> dict:
    """Delete an accrual and its two journal entries.

    ``username`` and ``reason`` are mandatory: both entries land in
    ``entry_deletions`` with them, and an audit row on the accrual keeps the
    deleted pair.
    """
    from komptine.audit import log_audit, require_audit_identity
    from komptine.journal import delete_journal_entry

    username, reason = require_audit_identity("delete_accrual", username=username, reason=reason)
    row = conn.execute("SELECT * FROM accruals WHERE id = ?", (accrual_id,)).fetchone()
    if row is None:
        raise KomptineError(f"Accrual {accrual_id} not found")

    entry_id_source = row["entry_id_source"]
    entry_id_target = row["entry_id_target"]

    for eid in (entry_id_source, entry_id_target):
        entry_row = conn.execute(
            "SELECT entry_date FROM journal_entries WHERE id = ?", (eid,)
        ).fetchone()
        if entry_row:
            check_year_closed_for_date(conn, entry_row["entry_date"])

    conn.execute("DELETE FROM accruals WHERE id = ?", (accrual_id,))
    entry_reason = f"Accrual {accrual_id} deleted: {reason}"
    delete_journal_entry(conn, entry_id_target, reason=entry_reason, deleted_by=username)
    delete_journal_entry(conn, entry_id_source, reason=entry_reason, deleted_by=username)
    deleted = {
        key: row[key]
        for key in (
            "bank_transaction_id",
            "direction",
            "percentage",
            "amount",
            "accrual_account",
            "pnl_account",
            "entry_id_source",
            "entry_id_target",
        )
    }
    log_audit(
        conn,
        username,
        "delete",
        "accrual",
        accrual_id,
        {"accrual": {"old": deleted, "new": None}, "reason": reason},
    )
    conn.commit()

    logger.info("delete_accrual: id=%d entries=%d,%d", accrual_id, entry_id_source, entry_id_target)
    return {"id": accrual_id, "status": "deleted"}


# ---------------------------------------------------------------------------
# Wage redistribution (ventilation rémunérations)
# ---------------------------------------------------------------------------


def _class62_balance(conn: Connection, from_date: str, to_date: str) -> Decimal:
    """Effective GL balance on account 62 including VAT expansion adjustments."""
    from komptine.journal import vat_expansion_adjustments

    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.debit')}, 0) - "
        f"       COALESCE({sql_money_sum('jel.credit')}, 0) "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.account_code = '62' "
        "AND je.entry_date >= ? AND je.entry_date <= ?",
        (from_date, to_date),
    ).fetchone()
    stored = Decimal(str(row[0])).quantize(Decimal("0.01"))

    adj = vat_expansion_adjustments(
        conn,
        from_date=from_date,
        to_date=to_date,
        exclude_ouv=True,
    )[0]
    vat_adj = adj.get("62", (Decimal("0"), Decimal("0")))
    vat_net = vat_adj[0] - vat_adj[1]

    return (stored + vat_net).quantize(Decimal("0.01"))


_WAGE_VAT_INPUT_GRIDS = ("81", "82", "83")


def create_wage_redistribution(
    conn: Connection,
    year: int,
    lines: list[dict],
    from_date: str | None = None,
    vat_lines: list[dict] | None = None,
) -> dict:
    """Create an OD entry redistributing class 62 into sub-accounts.

    ``lines`` is a list of ``{"account": str, "amount": str}`` dicts.
    Positive amounts are debits to the target account.  Negative amounts
    are credits (e.g. for withholding-tax dispensation reductions).

    ``vat_lines`` is an optional list of
    ``{"vat_grid_code": str, "base_amount": str, "vat_amount": str}`` dicts
    describing the management-fee VAT bundled in the payroll payments (e.g.
    frais de gestion secrétariat social).  For each VAT line the entry books a
    real debit to **411** (TVA à récupérer) for the VAT amount, and the line is
    persisted so it flows into the VAT return (grid 81/82/83 base + grid 59
    deductible), recognized in this entry's period.  The caller therefore enters
    the corresponding expense lines **net** of VAT (see
    design/payroll-reconciliation.md).

    **Document-driven (no balancing plug).** The lines are derived from the
    payroll-entity documents (pay slips, Jaarsynthese, fee invoices) — they
    are the source of truth.  The entry credits account 62 for the
    **documented total** (sum of debit lines + VAT − credit lines), NOT for
    whatever happens to sit on 62.  After booking, the remaining balance on
    62 for the period is computed and returned as ``residual_62``; a nonzero
    residual is a *finding* that must be investigated via
    ``wage_reconciliation()`` and explained item-by-item with user-validated
    waivers — it must never be absorbed by adjusting the lines to fit.

    Credit lines (negative amounts) are allowed for liabilities settled
    outside the 62 cash pool (e.g. 453 précompte paid directly to the tax
    authority, 459 dispensation reductions).

    Returns the redistribution id, entry id, the 62 credit booked
    (``credit_62``) and the post-entry period residual (``residual_62``).
    """
    from komptine.journal import JournalEntryLine, create_journal_entry

    check_year_closed(conn, year)

    existing = conn.execute(
        "SELECT id FROM wage_redistributions WHERE year = ?", (year,)
    ).fetchone()
    if existing:
        raise KomptineError(
            f"Wage redistribution already exists for {year} (id={existing['id']}). Delete it first."
        )

    zero = Decimal("0")
    vat_lines = vat_lines or []
    total_vat = Decimal("0")
    for vl in vat_lines:
        grid = vl["vat_grid_code"]
        base = Decimal(vl["base_amount"])
        vat = Decimal(vl["vat_amount"])
        if grid not in _WAGE_VAT_INPUT_GRIDS:
            raise KomptineError(
                f"Wage redistribution VAT grid must be a purchase input grid "
                f"(81/82/83), got {grid!r}."
            )
        if base <= zero or vat <= zero:
            raise KomptineError(
                f"Wage redistribution VAT base and amount must be positive "
                f"(grid {grid}: base={base}, vat={vat})."
            )
        total_vat += vat

    closing = load_closing(conn)
    start = from_date or closing.start(year)
    end = closing.end(year)

    if total_vat > zero:
        from komptine.vat import load_company_vat_policy

        if not load_company_vat_policy(conn).deductible_on(end):
            raise ValidationError(
                f"Cannot book recoverable payroll VAT (411) for {year}: the company has 0% "
                f"input VAT deductibility on {end} (art. 45 §1 / art. 56bis §4 CTVA, "
                "art. 3:14 AR/CSA). Include the VAT in the gross management-fee expense line "
                "and omit vat_lines."
            )

    je_lines: list[JournalEntryLine] = []
    total_debit = Decimal("0")
    total_credit = Decimal("0")

    for ln in lines:
        acct = ln["account"]
        amount = Decimal(ln["amount"])
        if amount > 0:
            je_lines.append(JournalEntryLine(account_code=acct, debit=amount, credit=zero))
            total_debit += amount
        elif amount < 0:
            je_lines.append(JournalEntryLine(account_code=acct, debit=zero, credit=abs(amount)))
            total_credit += abs(amount)

    # Recover the management-fee VAT into 411 (a real, auditable entry in the VAT
    # B/S account). The expense lines above are entered net, so this debit makes
    # up the difference against the gross 62 balance.
    if total_vat > zero:
        je_lines.append(JournalEntryLine(account_code="411", debit=total_vat, credit=zero))
        total_debit += total_vat

    # Credit 62 for the DOCUMENTED total — never for "whatever is on 62".
    credit_62 = total_debit - total_credit
    if credit_62 <= zero:
        raise KomptineError(
            f"Documented wage lines must net to a positive 62 credit "
            f"(debits={total_debit}, credits={total_credit})."
        )
    je_lines.append(JournalEntryLine(account_code="62", debit=zero, credit=credit_62))

    ventilation_desc = f"Ventilation rémunérations {start[:4]}–{year}"
    entry_id = create_journal_entry(
        conn,
        end,
        "OD",
        ventilation_desc,
        je_lines,
    )

    conn.execute(
        "INSERT INTO wage_redistributions (year, entry_id) VALUES (?, ?)",
        (year, entry_id),
    )
    redist_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    for vl in vat_lines:
        conn.execute(
            "INSERT INTO wage_redistribution_vat "
            "(redistribution_id, vat_grid_code, base_amount, vat_amount) "
            "VALUES (?, ?, ?, ?)",
            (
                redist_id,
                vl["vat_grid_code"],
                str(Decimal(vl["base_amount"])),
                str(Decimal(vl["vat_amount"])),
            ),
        )
    conn.commit()

    # The residual is a FINDING, not something to absorb: cash that flowed
    # through 62 but is not covered by the documented breakdown (or vice
    # versa). It must be investigated via wage_reconciliation() and each
    # item explained + validated by the user.
    residual_62 = _class62_balance(conn, start, end)
    if residual_62 != zero:
        logger.warning(
            "create_wage_redistribution: year=%d residual on 62 for %s–%s is %s "
            "— documented total does not match cash through 62; run "
            "wage_reconciliation(year=%d) and have each discrepancy validated",
            year,
            start,
            end,
            residual_62,
            year,
        )

    logger.info(
        "create_wage_redistribution: year=%d entry=%d credit_62=%s residual_62=%s "
        "lines=%d vat_lines=%d total_vat=%s",
        year,
        entry_id,
        credit_62,
        residual_62,
        len(lines),
        len(vat_lines),
        total_vat,
    )
    return {
        "id": redist_id,
        "year": year,
        "entry_id": entry_id,
        "credit_62": str(credit_62),
        "residual_62": str(residual_62),
        "management_fee_vat": str(total_vat),
    }


def get_wage_redistribution(conn: Connection, year: int) -> dict | None:
    """Get the wage redistribution for a year, or None."""
    row = conn.execute(
        "SELECT wr.id, wr.year, wr.entry_id, wr.created_at, "
        "       je.entry_date "
        "FROM wage_redistributions wr "
        "JOIN journal_entries je ON je.id = wr.entry_id "
        "WHERE wr.year = ?",
        (year,),
    ).fetchone()
    if row is None:
        return None

    lines = conn.execute(
        "SELECT jel.account_code, a.label, "
        "       CAST(jel.debit AS TEXT) AS debit, "
        "       CAST(jel.credit AS TEXT) AS credit "
        "FROM journal_entry_lines jel "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE jel.entry_id = ? "
        "ORDER BY jel.id",
        (row["entry_id"],),
    ).fetchall()

    vat_rows = conn.execute(
        "SELECT vat_grid_code, base_amount, vat_amount "
        "FROM wage_redistribution_vat WHERE redistribution_id = ? ORDER BY id",
        (row["id"],),
    ).fetchall()

    return {
        "id": row["id"],
        "year": row["year"],
        "entry_id": row["entry_id"],
        "entry_date": row["entry_date"],
        "created_at": row["created_at"],
        "lines": [
            {
                "account": ln["account_code"],
                "label": ln["label"],
                "debit": ln["debit"],
                "credit": ln["credit"],
            }
            for ln in lines
        ],
        "vat_lines": [
            {
                "vat_grid_code": vr["vat_grid_code"],
                "base_amount": vr["base_amount"],
                "vat_amount": vr["vat_amount"],
            }
            for vr in vat_rows
        ],
    }


def delete_wage_redistribution(conn: Connection, year: int) -> dict:
    """Delete the wage redistribution for a year and its journal entry."""
    from komptine.journal import delete_journal_entry

    check_year_closed(conn, year)

    row = conn.execute(
        "SELECT id, entry_id FROM wage_redistributions WHERE year = ?", (year,)
    ).fetchone()
    if row is None:
        raise KomptineError(f"No wage redistribution found for {year}")

    entry_id = row["entry_id"]
    redist_id = row["id"]

    conn.execute("DELETE FROM wage_redistribution_vat WHERE redistribution_id = ?", (redist_id,))
    conn.execute("DELETE FROM wage_redistributions WHERE id = ?", (redist_id,))
    delete_journal_entry(conn, entry_id, reason=f"Wage redistribution {redist_id} deleted")
    conn.commit()

    logger.info("delete_wage_redistribution: year=%d id=%d entry=%d", year, redist_id, entry_id)
    return {"id": redist_id, "year": year, "status": "deleted"}


# ---------------------------------------------------------------------------
# Wage reconciliation (document-driven)
# ---------------------------------------------------------------------------

_PAY_SLIP_KEYWORDS = (
    "loonbrief",
    "loonfiche",
    "salaire",
    "salaris",
    "wedde",
    "eindejaarspremie",
    "vakantiegeld",
    "pécule",
    "pay slip",
    "payslip",
)

#: The user's answer to "did this company pay wages in <year>?".  Stored as a
#: wage-reconciliation waiver so that, like every other payroll gap, it carries
#: an explanation and a validator instead of being guessed from the books.
NO_PAYROLL_ITEM_TYPE = "no_payroll"
NO_PAYROLL_REF_ID = "62"

_WAGE_WAIVER_ITEM_TYPES = ("document", "bank_tx", "residual", NO_PAYROLL_ITEM_TYPE)


def _no_payroll_cover(declarations: list[dict]) -> dict:
    """The explanation a 62 residual gets from its year(s) being declared payroll-free.

    One declaration is returned as-is (it is already a waiver row, so it carries
    the id/explanation/validator the reader expects).  A merged exercise can
    carry one per member year — those are combined rather than picking the
    first, which would silently drop the other years' stated reasons.  The
    combined form has ``id`` ``None``: it is a view over several rows, not a row,
    and must not offer a single-row revoke.
    """
    if len(declarations) == 1:
        return declarations[0]
    return {
        "id": None,
        "item_type": NO_PAYROLL_ITEM_TYPE,
        "ref_id": NO_PAYROLL_REF_ID,
        "explanation": " · ".join(
            f"{d['year']}: {d['explanation']}"
            for d in sorted(declarations, key=lambda x: x["year"])
        ),
        "validated_by": ", ".join(sorted({d["validated_by"] for d in declarations})),
        "validated_at": max(d["validated_at"] for d in declarations),
    }


def wage_reconciliation(conn: Connection, year: int, from_date: str | None = None) -> dict:
    """Confront the payroll-entity DOCUMENTS with the cash that actually moved.

    The documents are the source of truth for wage costs; the books are
    checked against them — never the other way around. This function balances
    nothing and absorbs nothing. It itemizes every discrepancy so the user
    can investigate, explain, and validate each one:

    - ``pay_slips`` / ``fee_invoices`` / ``other_documents``: all
      payroll-entity documents dated in the period, classified. Each pay slip
      is amount-matched (±0.01, window −60/+240 days) against bank
      transactions of ANY entity — so a wage paid under a wrong entity or to
      a wrong account is still found. Match status per slip:
      ``matched_62`` (cash found, booked on 62), ``matched_outside_62``
      (cash found, booked elsewhere — likely misbooked), ``unmatched``
      (no cash found — unpaid, or paid in a way that cannot be seen).
    - ``payroll_cash_outside_62``: payroll-entity bank transactions booked to
      an account other than 62 (a social secretariat's payment booked on 6130, say).
    - ``residual_62``: the period balance left on account 62 (nonzero means
      the booked breakdown does not cover the cash that flowed, or covers
      cash that never flowed).

    Items lacking a validated waiver (``wage_reconciliation_waivers``) are
    returned in ``unexplained``; waived items appear in ``explained`` with
    their validated explanation. The redistribution must be built from the
    documents; this report is how gaps get investigated — booking a plug to
    silence it is prohibited by design.

    The window is the **fiscal exercise** ``year`` belongs to, not the calendar
    year (``biztax.exercise_for_year`` / ``company_info.pnl_year_groups``), and
    waivers are keyed to the exercise's END year. The ventilation is a single
    year-end entry covering the whole exercise, so a merged long first exercise
    reconciled per calendar year yields, by construction, equal-and-opposite
    residuals on its halves — the first half's residual exactly the opposite
    of the second's, one artefact reported as two findings, with the
    explanation for a first-year transaction filed under the second year
    because that is the half whose page surfaced it. Both halves now answer
    identically, out of one waiver namespace. ``from_date`` still overrides
    the start for a partial view; a single-year exercise is unaffected.
    """
    from komptine.biztax import exercise_for_year
    from komptine.journal import _payroll_entity_id

    payroll_id = _payroll_entity_id(conn)
    if payroll_id is None:
        raise KomptineError(
            "No payroll entity configured (company_info key 'payroll_entity_id') "
            "— wage reconciliation needs to know which entity is the social "
            "secretariat."
        )

    exercise = exercise_for_year(conn, year)
    waiver_year = exercise[-1]
    closing = load_closing(conn)
    start = from_date or closing.start(exercise[0])
    end = closing.end(exercise[-1])
    zero = Decimal("0")
    tol = Decimal("0.01")

    # --- 1. Documents (source of truth) -----------------------------------
    doc_rows = conn.execute(
        "SELECT d.id, d.document_date, CAST(d.amount_incl_vat AS TEXT) AS amount, "
        "       d.description, "
        f"       COALESCE((SELECT {sql_money_sum('dvl.vat_amount')} "
        "                 FROM document_vat_lines dvl WHERE dvl.document_id = d.id), 0) "
        "           AS vat_total "
        "FROM documents d "
        "WHERE d.entity_id = ? AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.document_date >= ? AND d.document_date <= ? "
        "ORDER BY d.document_date",
        (payroll_id, start, end),
    ).fetchall()

    pay_slips: list[dict] = []
    fee_invoices: list[dict] = []
    other_documents: list[dict] = []
    for row in doc_rows:
        desc = (row["description"] or "").lower()
        doc = {
            "document_id": row["id"],
            "document_date": row["document_date"],
            "amount": row["amount"],
            "description": row["description"],
        }
        if any(kw in desc for kw in _PAY_SLIP_KEYWORDS):
            pay_slips.append(doc)
        elif Decimal(str(row["vat_total"])) != zero:
            fee_invoices.append(doc)
        else:
            other_documents.append(doc)

    # --- 2. Match each pay slip to cash (any entity, any account) ---------
    for slip in pay_slips:
        net = abs(Decimal(slip["amount"]))
        slip_date = datetime.date.fromisoformat(slip["document_date"])
        lo = (slip_date - datetime.timedelta(days=60)).isoformat()
        hi = (slip_date + datetime.timedelta(days=240)).isoformat()
        # REAL range pre-filter only; exact Decimal comparison below.
        candidates = conn.execute(
            "SELECT bt.id, bt.tx_date, CAST(bt.amount AS TEXT) AS amount, "
            "       bt.entity_id, e.name AS entity_name, "
            "       (SELECT jel.account_code FROM journal_entries je "
            "        JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "        WHERE je.bank_transaction_id = bt.id "
            "        AND jel.account_code != bt.account_code LIMIT 1) AS booked_account "
            "FROM bank_transactions bt "
            "LEFT JOIN entities e ON e.id = bt.entity_id "
            "WHERE ABS(CAST(bt.amount AS REAL)) "
            "      BETWEEN CAST(? AS REAL) - 0.02 AND CAST(? AS REAL) + 0.02 "
            "AND bt.tx_date >= ? AND bt.tx_date <= ?",
            (str(net), str(net), lo, hi),
        ).fetchall()
        matches = [
            {
                "bank_transaction_id": c["id"],
                "tx_date": c["tx_date"],
                "amount": c["amount"],
                "entity_name": c["entity_name"],
                "booked_account": c["booked_account"],
            }
            for c in candidates
            if abs(abs(Decimal(c["amount"])) - net) <= tol
        ]
        slip["matches"] = matches
        if any(m["booked_account"] == "62" for m in matches):
            slip["status"] = "matched_62"
        elif matches:
            slip["status"] = "matched_outside_62"
        else:
            slip["status"] = "unmatched"

    # --- 3. Payroll-entity cash booked outside 62 --------------------------
    outside_rows = conn.execute(
        "SELECT bt.id, bt.tx_date, CAST(bt.amount AS TEXT) AS amount, "
        "       jel.account_code, bt.account_locked "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "    AND (bt.account_code IS NULL OR jel.account_code != bt.account_code) "
        "    AND jel.account_code NOT LIKE '55%' "
        "WHERE bt.entity_id = ? AND je.entry_date >= ? AND je.entry_date <= ? "
        "AND jel.account_code NOT LIKE '62%' "
        "ORDER BY bt.tx_date",
        (payroll_id, start, end),
    )
    payroll_cash_outside_62 = [
        {
            "bank_transaction_id": r["id"],
            "tx_date": r["tx_date"],
            "amount": r["amount"],
            "booked_account": r["account_code"],
            "account_locked": bool(r["account_locked"]),
        }
        for r in outside_rows.fetchall()
    ]

    # --- 4. Cash through 62 + residual -------------------------------------
    cash_62_rows = conn.execute(
        "SELECT bt.id, bt.tx_date, CAST(bt.amount AS TEXT) AS amount, "
        "       e.name AS entity_name "
        "FROM bank_transactions bt "
        "JOIN journal_entries je ON je.bank_transaction_id = bt.id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "    AND jel.account_code = '62' "
        "LEFT JOIN entities e ON e.id = bt.entity_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "ORDER BY bt.tx_date",
        (start, end),
    ).fetchall()
    cash_62 = [
        {
            "bank_transaction_id": r["id"],
            "tx_date": r["tx_date"],
            "amount": r["amount"],
            "entity_name": r["entity_name"],
        }
        for r in cash_62_rows
    ]
    residual_62 = _class62_balance(conn, start, end)

    # --- 5. Build gap items and partition by waivers ------------------------
    waivers = {
        (w["item_type"], w["ref_id"]): w
        for w in list_wage_reconciliation_waivers(conn, waiver_year)
    }
    # A year declared payroll-free is the answer to the 62 residual ITSELF, not a
    # separate fact.  `declare_no_payroll_year` refuses a year with no class-62
    # activity and refuses one that already carries a redistribution, so every
    # legitimate declaration sits on a year whose whole 62 balance IS the
    # residual — the feature therefore MANUFACTURED a permanent gap item.
    # Matching by (item_type, ref_id) alone could never pair them: the finding is
    # keyed ("residual", "residual"), the declaration ("no_payroll", "62").  The
    # page consequently contradicted itself, its declaration panel explaining the
    # very amount its reconciliation card reported as unexplained.
    #
    # Declarations are keyed to the CALENDAR year (a genuinely per-year question,
    # which is why `declare_no_payroll_year` alone does not normalise to the
    # exercise), so they are read per member year rather than through `waivers`,
    # which only carries the exercise's END year.
    no_payroll_declarations = [
        d for d in (load_no_payroll_declaration(conn, y) for y in exercise) if d is not None
    ]
    declared_cover = sum((abs(Decimal(str(d["amount"]))) for d in no_payroll_declarations), zero)
    items: list[dict] = []
    for slip in pay_slips:
        if slip["status"] != "matched_62":
            # The status is part of the finding's text; one message per status
            # (step 2 sets only these two besides matched_62; any other is shown as its code).
            if slip["status"] == "matched_outside_62":
                detail = M_(
                    "pay slip matched_outside_62: {description}",
                    description=slip["description"],
                )
            elif slip["status"] == "unmatched":
                detail = M_("pay slip unmatched: {description}", description=slip["description"])
            else:
                detail = M_(
                    "pay slip {status}: {description}",
                    status=slip["status"],
                    description=slip["description"],
                )
            items.append(
                {
                    "item_type": "document",
                    "ref_id": slip["document_id"],
                    "amount": slip["amount"],
                    "detail": detail,
                }
            )
    for tx in payroll_cash_outside_62:
        items.append(
            {
                "item_type": "bank_tx",
                "ref_id": str(tx["bank_transaction_id"]),
                "amount": tx["amount"],
                "detail": M_(
                    "payroll-entity payment booked to {account} instead of 62 ({date})",
                    account=tx["booked_account"],
                    date=tx["tx_date"],
                ),
            }
        )
    if residual_62 != zero:
        items.append(
            {
                "item_type": "residual",
                "ref_id": "residual",
                "amount": str(residual_62),
                "detail": M_(
                    "period balance left on account 62 ({start}–{end}) after the "
                    "booked breakdown — documented total and cash do not agree",
                    start=start,
                    end=end,
                ),
            }
        )

    unexplained: list[dict] = []
    explained: list[dict] = []
    for item in items:
        waiver = waivers.get((item["item_type"], item["ref_id"]))
        if waiver is None and item["item_type"] == "residual" and no_payroll_declarations:
            # Covered only UP TO what was declared: an excess is 62 cash the
            # answer given does not reach, so it stays unexplained rather than
            # being absorbed by a standing declaration made about a smaller sum.
            outstanding = abs(Decimal(item["amount"])) - declared_cover
            if outstanding <= tol:
                waiver = _no_payroll_cover(no_payroll_declarations)
            else:
                item = {
                    **item,
                    "detail": M_(
                        "{detail}; declared payroll-free for {declared},"
                        " which leaves {outstanding} unexplained",
                        detail=item["detail"],
                        declared=declared_cover,
                        outstanding=outstanding,
                    ),
                }
        if waiver is None:
            unexplained.append(item)
        else:
            explained.append({**item, "waiver": waiver})

    return {
        "year": year,
        "exercise": list(exercise),
        "waiver_year": waiver_year,
        "from_date": start,
        "to_date": end,
        "payroll_entity_id": payroll_id,
        "pay_slips": pay_slips,
        "fee_invoices": fee_invoices,
        "other_documents": other_documents,
        "payroll_cash_outside_62": payroll_cash_outside_62,
        "cash_62": cash_62,
        "totals": {
            "pay_slips_net": str(sum((Decimal(s["amount"]) for s in pay_slips), zero)),
            "fee_invoices": str(sum((Decimal(d["amount"]) for d in fee_invoices), zero)),
            "other_documents": str(sum((Decimal(d["amount"]) for d in other_documents), zero)),
            "cash_62": str(sum((Decimal(c["amount"]) for c in cash_62), zero)),
        },
        "residual_62": str(residual_62),
        "unexplained": unexplained,
        "explained": explained,
        "is_clean": not unexplained,
    }


def list_wage_reconciliation_waivers(conn: Connection, year: int) -> list[dict]:
    """List validated wage reconciliation explanations for a year."""
    rows = conn.execute(
        "SELECT * FROM wage_reconciliation_waivers WHERE year = ? ORDER BY item_type, ref_id",
        (year,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_wage_reconciliation_waiver(
    conn: Connection,
    year: int,
    item_type: str,
    ref_id: str,
    amount: str,
    explanation: str,
    validated_by: str,
) -> int:
    """Record a user-validated explanation for a wage reconciliation gap item.

    Refuses :data:`NO_PAYROLL_ITEM_TYPE`, which has its own writer
    (:func:`declare_no_payroll_year`) because it carries guards this generic
    path cannot express — a year that already has a redistribution, or no class
    62 activity at all, cannot be declared payroll-free. That per-year question
    is also why only this writer normalises the year below.

    ``year`` is normalised to the END year of its fiscal exercise, the
    namespace :func:`wage_reconciliation` reads from. A merged long first
    exercise reports the same items on every member year's page, so without
    this the year the user happened to be looking at would decide where the
    explanation is filed — and it silently did: a first-year payment was
    waived from the second year's page, leaving the first year's page
    re-reporting an item already explained.
    """
    if item_type == NO_PAYROLL_ITEM_TYPE:
        raise KomptineError(
            f"Item type {NO_PAYROLL_ITEM_TYPE!r} is written by "
            f"declare_no_payroll_year(), which validates the year first."
        )
    from komptine.biztax import exercise_for_year

    waiver_year = exercise_for_year(conn, year)[-1]
    return _insert_wage_waiver(
        conn, waiver_year, item_type, ref_id, amount, explanation, validated_by
    )


def _insert_wage_waiver(
    conn: Connection,
    year: int,
    item_type: str,
    ref_id: str,
    amount: str,
    explanation: str,
    validated_by: str,
) -> int:
    """Insert a validated wage waiver row (shared by both public writers)."""
    if item_type not in _WAGE_WAIVER_ITEM_TYPES:
        raise KomptineError(
            f"Invalid wage waiver item_type {item_type!r} "
            f"(expected one of {_WAGE_WAIVER_ITEM_TYPES})."
        )
    if not explanation.strip():
        raise KomptineError("A wage reconciliation waiver requires an explanation.")
    conn.execute(
        "INSERT INTO wage_reconciliation_waivers "
        "(year, item_type, ref_id, amount, explanation, validated_by) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (year, item_type, ref_id, amount, explanation, validated_by),
    )
    waiver_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.commit()
    logger.info(
        "_insert_wage_waiver: year=%d type=%s ref=%s by=%s",
        year,
        item_type,
        ref_id,
        validated_by,
    )
    return waiver_id


def delete_wage_reconciliation_waiver(conn: Connection, waiver_id: int) -> None:
    """Revoke a wage reconciliation gap explanation.

    Refuses :data:`NO_PAYROLL_ITEM_TYPE`, mirroring
    :func:`create_wage_reconciliation_waiver` — one writer per fact, on the way
    out as on the way in.  "This year paid no wages" is withdrawn through
    :func:`clear_no_payroll_declaration`, which is the surface the CLI, the API
    and the year-end panel all use; reaching the row by waiver id instead would
    delete the company's standing answer through a route that neither names it
    nor knows what it is.
    """
    row = conn.execute(
        "SELECT item_type, year FROM wage_reconciliation_waivers WHERE id = ?", (waiver_id,)
    ).fetchone()
    if row is None:
        raise KomptineError(f"Wage reconciliation waiver not found: {waiver_id}")
    if row["item_type"] == NO_PAYROLL_ITEM_TYPE:
        raise KomptineError(
            f"Waiver {waiver_id} is {row['year']}'s no-payroll declaration, not an "
            f"ordinary gap explanation. Withdraw it with "
            f"clear_no_payroll_declaration(conn, {row['year']}) "
            f"(CLI `komptine wage clear-no-payroll --year {row['year']}`, "
            f"API DELETE /wage-reconciliation/no-payroll/{row['year']})."
        )
    _delete_wage_waiver(conn, waiver_id)


def _delete_wage_waiver(conn: Connection, waiver_id: int) -> None:
    """Delete a wage waiver row (shared by both public revokers)."""
    cur = conn.execute("DELETE FROM wage_reconciliation_waivers WHERE id = ?", (waiver_id,))
    if cur.rowcount == 0:
        raise KomptineError(f"Wage reconciliation waiver not found: {waiver_id}")
    conn.commit()
    logger.info("_delete_wage_waiver: id=%d", waiver_id)


# ---------------------------------------------------------------------------
# "Did this company pay wages this year?" — a fact only the user can state
# ---------------------------------------------------------------------------


def class62_activity(conn: Connection, year: int | None = None) -> dict[int, Decimal]:
    """Gross movement booked on the lump-sum account **62**, per financial year.

    The canonical definition of "payroll cash transited through 62 in year Y",
    shared by the audit check and the no-payroll declaration so the two can
    never disagree about what they saw.  Sums ``abs(debit - credit)`` per line
    (gross movement, not the net balance): a year whose redistribution has
    already cleared 62 back to zero still shows the activity that flowed
    through it.  Opening entries are excluded — an OUV balance is carried in,
    not paid out.
    """
    year_sql = load_closing(conn).sql_year("je.entry_date")
    clause = "" if year is None else f" AND {year_sql} = ?"
    params: tuple = () if year is None else (year,)
    rows = conn.execute(
        f"SELECT {year_sql} AS y, jel.debit AS deb, jel.credit AS cred "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.journal_code != 'OUV' AND jel.account_code = '62'" + clause,
        params,
    ).fetchall()
    totals: dict[int, Decimal] = {}
    for row in rows:
        moved = abs(Decimal(row["deb"] or "0") - Decimal(row["cred"] or "0"))
        if moved == 0:
            continue
        key = int(row["y"])
        totals[key] = totals.get(key, Decimal("0")) + moved
    return totals


def load_no_payroll_declaration(conn: Connection, year: int) -> dict | None:
    """The user's standing answer of "no wages in *year*", or ``None`` if unanswered."""
    row = conn.execute(
        "SELECT * FROM wage_reconciliation_waivers WHERE year = ? AND item_type = ? AND ref_id = ?",
        (year, NO_PAYROLL_ITEM_TYPE, NO_PAYROLL_REF_ID),
    ).fetchone()
    return dict(row) if row else None


def declare_no_payroll_year(
    conn: Connection,
    year: int,
    *,
    explanation: str,
    validated_by: str,
) -> int:
    """Record that *year* paid no wages, so it needs no redistribution.

    Whether a company employed anyone in a given year is a fact about the world,
    not about the ledger: komptine has no employee register, and the books cannot
    tell a social-secretariat payment that is not wages apart from real payroll
    (both are social-secretariat cash on 62).  An answer derived from the ledger
    would make the audit gate circular — a missing redistribution would suppress
    the very check that should demand it, since the 620 lines it looks for are
    the redistribution's own output.

    So the question is asked instead of guessed, and the answer is stored the way
    every other payroll gap is: with an explanation and a validator.  Read-time
    metadata only — it moves no figure, hence no closed-year guard.

    Refuses a year that already carries a redistribution (that entry *is* the
    company saying it had payroll) and a year with no class-62 activity at all
    (there is nothing to explain).
    """
    if not explanation.strip():
        raise KomptineError(
            "Declaring a year payroll-free requires a reason — it is the only "
            "record of why that year's class 62 activity was never redistributed."
        )

    existing = load_no_payroll_declaration(conn, year)
    if existing:
        raise KomptineError(
            f"{year} is already declared payroll-free "
            f"(by {existing['validated_by']} on {existing['validated_at']}: "
            f"{existing['explanation']}). Clear it first to restate it."
        )

    redist = conn.execute("SELECT id FROM wage_redistributions WHERE year = ?", (year,)).fetchone()
    if redist:
        raise KomptineError(
            f"{year} carries a wage redistribution (id={redist['id']}), so it did "
            f"pay wages. Delete the redistribution first if that is wrong."
        )

    activity = class62_activity(conn, year).get(year, Decimal("0"))
    if activity == 0:
        raise KomptineError(
            f"{year} has no class 62 activity — there is nothing to declare payroll-free."
        )

    return _insert_wage_waiver(
        conn,
        year,
        NO_PAYROLL_ITEM_TYPE,
        NO_PAYROLL_REF_ID,
        str(activity),
        explanation,
        validated_by,
    )


def clear_no_payroll_declaration(conn: Connection, year: int) -> None:
    """Withdraw the "no wages in *year*" answer, so the year is asked about again."""
    existing = load_no_payroll_declaration(conn, year)
    if existing is None:
        raise KomptineError(f"{year} is not declared payroll-free.")
    _delete_wage_waiver(conn, existing["id"])


# ---------------------------------------------------------------------------
# Integrity waivers
# ---------------------------------------------------------------------------


def list_integrity_waivers(conn: Connection, year: int) -> list[dict]:
    """List all integrity waivers for a given year."""
    rows = conn.execute(
        "SELECT * FROM integrity_waivers WHERE year = ? ORDER BY section, account_or_grid",
        (year,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_integrity_waiver(
    conn: Connection,
    year: int,
    section: str,
    account_or_grid: str,
    snapshot_value: str,
    computed_value: str,
    delta: str,
    waiver_type: str,
    reason: str,
    waived_by: str,
    *,
    _commit: bool = True,
) -> int:
    """Create an integrity waiver for a specific diff. Returns the new row id.

    A waiver takes the difference out of ``is_clean`` / ``diff_count``, so it is a
    decision: ``waived_by`` and ``reason`` are mandatory and land in the audit log
    with the waived difference.

    ``_commit=False`` keeps the waiver and its audit row in the correction's transaction.

    Raises:
        ValidationError: If ``waived_by`` or ``reason`` is missing or blank.
    """
    from komptine.audit import log_audit, require_audit_identity

    waived_by, reason = require_audit_identity(
        "create_integrity_waiver", username=waived_by, reason=reason
    )
    conn.execute(
        "INSERT INTO integrity_waivers "
        "(year, section, account_or_grid, snapshot_value, computed_value, "
        "delta, waiver_type, reason, waived_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            year,
            section,
            account_or_grid,
            snapshot_value,
            computed_value,
            delta,
            waiver_type,
            reason,
            waived_by,
        ),
    )
    waiver_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    waived = {
        "year": year,
        "section": section,
        "account_or_grid": account_or_grid,
        "snapshot_value": snapshot_value,
        "computed_value": computed_value,
        "delta": delta,
        "waiver_type": waiver_type,
    }
    log_audit(
        conn,
        waived_by,
        "create",
        "integrity_waiver",
        str(waiver_id),
        {"waiver": {"old": None, "new": waived}, "reason": reason},
    )
    if _commit:
        conn.commit()
    logger.info(
        "create_integrity_waiver: id=%d year=%d section=%s key=%s by=%s",
        waiver_id,
        year,
        section,
        account_or_grid,
        waived_by,
    )
    return waiver_id


def delete_integrity_waiver(
    conn: Connection, waiver_id: int, *, username: str, reason: str
) -> None:
    """Delete an integrity waiver by id, audited with the waiver it removes.

    Deleting a waiver makes its difference count in ``is_clean`` again, so who and why
    are mandatory and the deleted row is kept in the audit log.

    Raises:
        ValidationError: If ``username`` or ``reason`` is missing or blank.
        KomptineError: If the waiver does not exist.
    """
    from komptine.audit import log_audit, require_audit_identity

    username, reason = require_audit_identity(
        "delete_integrity_waiver", username=username, reason=reason
    )
    row = conn.execute("SELECT * FROM integrity_waivers WHERE id = ?", (waiver_id,)).fetchone()
    if row is None:
        raise KomptineError(f"Integrity waiver {waiver_id} not found")
    old = dict(row)
    old.pop("id", None)
    conn.execute("DELETE FROM integrity_waivers WHERE id = ?", (waiver_id,))
    log_audit(
        conn,
        username,
        "delete",
        "integrity_waiver",
        str(waiver_id),
        {"waiver": {"old": old, "new": None}, "reason": reason},
    )
    conn.commit()
    logger.info("delete_integrity_waiver: id=%d by=%s", waiver_id, username)


# ---------------------------------------------------------------------------
# Closed-year corrections — sanctioned bypass of the safety triggers
# ---------------------------------------------------------------------------


def post_closed_year_correction(
    conn: Connection,
    entries: list[dict],
    created_by: str,
    *,
    auto_waive: bool = False,
    waive_reason: str | None = None,
) -> dict:
    """Post corrective OD journal entries into a closed fiscal year.

    This is the single sanctioned way to book entries into a published year
    WITHOUT reopening (= superseding) its snapshot — e.g. a year-end VAT-timing
    accrual reconciled to filed accounts, typically a Dec-31 correction plus a
    Jan-1 reversal. It holds the ``closed_year_correction_active`` marker for the
    duration of the insert so the closed-year safety triggers stand down, then
    clears the marker before returning (the guard is never left disabled).

    ``entries`` — list of dicts, each::

        {
            "entry_date": "YYYY-MM-DD",
            "journal_code": "OD",          # optional, default "OD"
            "description": str,
            "lines": [{"account_code": str, "debit": "x", "credit": "y"}, ...],
        }

    Each entry must balance (sum of debits == sum of credits). All entries are
    validated before any write, with every check ``create_journal_entry`` makes
    (journal code, accounts, cents, currencies) and an ISO date: one bad entry
    among several writes nothing, so no later commit can land half a correction
    in a closed year.

    An entry dated before the books' first day moves that day
    (``journal.vat_books_start``), and with it the year that counts the VAT of
    every document dated before the books: the correction is then judged like any
    other write (``locked_years.hold``) over the locked years it reaches, except
    the closed years it corrects, and refused if their figures move.

    When ``auto_waive`` is set, after posting the function re-runs the integrity
    check for each affected closed year and creates an integrity waiver
    (``od_correction``, ``waive_reason``) for every NEW diff these entries
    introduced — making the correction self-documenting.

    Entries, waivers and their audit rows commit together. Any failure rolls back
    the correction without discarding the caller's earlier pending writes.

    Returns ``{"entry_ids": [...], "waiver_ids": [...]}``.
    """
    from contextlib import nullcontext

    from komptine.journal import (
        VALID_JOURNAL_CODES,
        JournalEntryLine,
        _validate_lines,
        create_journal_entry,
        vat_books_start,
    )
    from komptine.locked_years import hold

    if not created_by:
        raise KomptineError("post_closed_year_correction requires created_by")
    if not entries:
        raise KomptineError("post_closed_year_correction requires at least one entry")
    if auto_waive and not (waive_reason or "").strip():
        raise KomptineError("auto_waive requires waive_reason")

    zero = Decimal("0")
    prepared: list[tuple[str, str, str, list]] = []
    for e in entries:
        date = e["entry_date"]
        journal_code = e.get("journal_code", "OD")
        description = e["description"]
        raw_lines = e["lines"]
        try:
            iso = datetime.date.fromisoformat(date).isoformat() == date
        except (TypeError, ValueError):
            iso = False
        if not iso:
            raise KomptineError(f"Correction entry date {date!r} is not a YYYY-MM-DD date")
        if journal_code not in VALID_JOURNAL_CODES:
            raise KomptineError(
                f"Correction entry {date}: invalid journal_code {journal_code!r} "
                f"(one of {', '.join(VALID_JOURNAL_CODES)})"
            )
        if not raw_lines:
            raise KomptineError(f"Correction entry {date} has no lines")
        je_lines = []
        total_debit = zero
        total_credit = zero
        for ln in raw_lines:
            debit = Decimal(str(ln.get("debit") or "0"))
            credit = Decimal(str(ln.get("credit") or "0"))
            if debit < zero or credit < zero:
                raise KomptineError(
                    f"Negative debit/credit not allowed "
                    f"(entry {date}, account {ln['account_code']})"
                )
            je_lines.append(
                JournalEntryLine(account_code=ln["account_code"], debit=debit, credit=credit)
            )
            total_debit += debit
            total_credit += credit
        if total_debit != total_credit:
            raise KomptineError(
                f"Correction entry {date} does not balance: "
                f"debit={total_debit} credit={total_credit}"
            )
        # What create_journal_entry would refuse mid-way (an unknown account, a
        # fraction of a cent, mixed currencies), refused before the first write.
        _validate_lines(conn, je_lines)
        prepared.append((date, journal_code, description, je_lines))

    affected_years = sorted(
        y for y in {exercise_of(conn, p[0]) for p in prepared} if is_year_closed(conn, y)
    )
    first_day = vat_books_start(conn)
    guard = (
        hold(
            conn,
            "Posting this correction",
            sorted({exercise_of(conn, p[0]) for p in prepared}),
            exempt=affected_years,
        )
        if first_day is not None and min(p[0] for p in prepared) < first_day
        else nullcontext(conn)
    )
    before: dict[int, set] = {}
    if auto_waive:
        for y in affected_years:
            before[y] = {
                (d["section"], d["account_or_grid"]) for d in integrity_check(conn, y)["diffs"]
            }

    # Clear any stale override before the savepoint so a rollback restores the guard.
    conn.execute("DELETE FROM closed_year_correction_active")
    conn.execute("SAVEPOINT closed_year_correction")
    entry_ids: list[int] = []
    waiver_ids: list[int] = []
    try:
        # Entered before the marker, so the closed years after the corrected ones
        # count as locked.
        with guard:
            conn.execute(
                "INSERT INTO closed_year_correction_active (token) VALUES (?)",
                (created_by,),
            )
            for date, journal_code, description, je_lines in prepared:
                entry_ids.append(
                    create_journal_entry(
                        conn, date, journal_code, description, je_lines, allow_closed=True
                    )
                )
            conn.execute("DELETE FROM closed_year_correction_active")

        if auto_waive:
            for y in affected_years:
                for d in integrity_check(conn, y)["diffs"]:
                    key = (d["section"], d["account_or_grid"])
                    if key in before[y]:
                        continue
                    waiver_ids.append(
                        create_integrity_waiver(
                            conn,
                            y,
                            d["section"],
                            d["account_or_grid"],
                            str(d["snapshot_value"]),
                            str(d["computed_value"]),
                            str(d["delta"]),
                            "od_correction",
                            waive_reason,
                            created_by,
                            _commit=False,
                        )
                    )
        conn.commit()
    except BaseException:
        conn.execute("ROLLBACK TO closed_year_correction")
        conn.execute("RELEASE closed_year_correction")
        raise

    logger.info(
        "post_closed_year_correction: entries=%s by=%s auto_waive=%s waivers=%s",
        entry_ids,
        created_by,
        auto_waive,
        waiver_ids,
    )
    return {"entry_ids": entry_ids, "waiver_ids": waiver_ids}


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------


def _safe_delta(snap_val: str | None, curr_val: str | None) -> Decimal:
    a = Decimal(snap_val) if snap_val else Decimal("0")
    b = Decimal(curr_val) if curr_val else Decimal("0")
    return b - a


def _diff_decimal(
    diffs: list[dict],
    section: str,
    label: str,
    snap_val: str | None,
    curr_val: str | None,
    tolerance: Decimal,
) -> None:
    a = Decimal(snap_val) if snap_val else Decimal("0")
    b = Decimal(curr_val) if curr_val else Decimal("0")
    delta = b - a
    if abs(delta) > tolerance:
        diffs.append(
            {
                "section": section,
                "account_or_grid": label,
                "snapshot_value": str(a),
                "computed_value": str(b),
                "delta": str(delta),
            }
        )


def _diff_rows(
    diffs: list[dict],
    section: str,
    snap_rows: list[dict],
    curr_rows: list[dict],
    tolerance: Decimal,
) -> None:
    snap_map = {r["account_code"]: r for r in snap_rows}
    curr_map = {r["account_code"]: r for r in curr_rows}

    all_codes = sorted(set(snap_map) | set(curr_map))
    for code in all_codes:
        s = snap_map.get(code, {})
        snap_bal = Decimal(s.get("balance", s.get("amount", "0"))) if s else Decimal("0")
        c = curr_map.get(code, {})
        curr_bal = Decimal(c.get("balance", c.get("amount", "0"))) if c else Decimal("0")
        delta = curr_bal - snap_bal
        if abs(delta) > tolerance:
            diffs.append(
                {
                    "section": section,
                    "account_or_grid": code,
                    "snapshot_value": str(snap_bal),
                    "computed_value": str(curr_bal),
                    "delta": str(delta),
                }
            )


def _diff_tb(
    diffs: list[dict],
    snap_tb: list[dict],
    curr_tb: list[dict],
    tolerance: Decimal,
    non_eur_accounts: frozenset[str] | set[str] = frozenset(),
) -> None:
    snap_map = {r["account_code"]: r for r in snap_tb}
    curr_map = {r["account_code"]: r for r in curr_tb}

    for code in sorted(set(snap_map) | set(curr_map)):
        # Non-EUR accounts carry a native-currency trial-balance figure that is
        # not comparable across the FX-join change; their EUR value is checked
        # in the balance-sheet section.  Skip to keep the comparison
        # EUR-consistent.
        if code in non_eur_accounts:
            continue
        # The year's movements, not its closings: a snapshot closed when the
        # trial balance did not carry each year's opening forward opened at the
        # takeover OUV alone, so its closings differ on every balance-sheet account
        # while its movements do not; the balance-sheet section checks the closing
        # position. The keys stay closing_*, so waivers recorded before still match:
        # a result account's closing is its movement, and the old comparison's
        # delta on a balance-sheet account was the movement's delta.
        for field, moved in (
            ("closing_debit", "period_debit"),
            ("closing_credit", "period_credit"),
        ):
            s = Decimal(snap_map[code][moved]) if code in snap_map else Decimal("0")
            c = Decimal(curr_map[code][moved]) if code in curr_map else Decimal("0")
            delta = c - s
            if abs(delta) > tolerance:
                diffs.append(
                    {
                        "section": "trial_balance",
                        "account_or_grid": f"{code}/{field}",
                        "snapshot_value": str(s),
                        "computed_value": str(c),
                        "delta": str(delta),
                    }
                )


def _diff_vat(
    diffs: list[dict],
    snap_vat: list[dict],
    curr_vat: list[dict],
    tolerance: Decimal,
) -> None:
    snap_by_period = {(v["year"], v["period"], v["period_type"]): v for v in snap_vat}
    curr_by_period = {(v["year"], v["period"], v["period_type"]): v for v in curr_vat}

    for key in sorted(set(snap_by_period) | set(curr_by_period)):
        snap_grids = snap_by_period.get(key, {}).get("grids", {})
        curr_grids = curr_by_period.get(key, {}).get("grids", {})
        suffix = f"Q{key[1]}" if key[2] == "quarter" else f"M{key[1]}"
        period_label = f"vat_{key[0]}_{suffix}"

        for grid in sorted(set(snap_grids) | set(curr_grids)):
            s = Decimal(snap_grids.get(grid, "0"))
            c = Decimal(curr_grids.get(grid, "0"))
            delta = c - s
            if abs(delta) > tolerance:
                diffs.append(
                    {
                        "section": period_label,
                        "account_or_grid": f"grid_{grid}",
                        "snapshot_value": str(s),
                        "computed_value": str(c),
                        "delta": str(delta),
                    }
                )
