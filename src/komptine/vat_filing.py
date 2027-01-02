"""The periodic VAT return of a company whose returns komptine prepares.

A company opts in once, with the first quarter komptine prepares
(:func:`enable_vat_filing`; ``komptine setup`` does it for a new company). From that
quarter on, its return is computed here, on the **invoice basis**: every invoice and
credit note dated in the quarter counts, paid or not, linked or not — exactly once,
at its own date. Earlier quarters, and every company that has not opted in (whose
accountant files), keep the payment-linked engine of :mod:`komptine.vat` unchanged.

The grids follow the SPF Finances explanatory notice for the periodic return:

* Sales: an invoice puts its base in its own grid (00, 01–03, 44–47) and its VAT in
  54. A credit note issued never reduces those grids: its base goes to 48 (on 44/46)
  or 49, its VAT to 64.
* Purchases: every purchase is declared in 81 / 82 / 83 by its nature, reverse
  charge included, with the VAT that is not deductible added to it; the deductible
  VAT goes to 59. A reverse charge also puts its base in 86 / 87 / 88 and the VAT
  due in 55 / 56 (21 %: the lines are stored at 0 %).
* A credit note received is deducted from the grids of the purchase (never below
  zero) and its whole base is also declared in 84 (on 86/88) or 85; the VAT it
  reverses goes to 63, or — on a reverse charge, which shows no VAT — to 61 (the
  deduction given back) and 62 (the VAT paid recovered).
* Regularisations recorded with a reason go to 61 / 62; the balance to 71 or 72.

Every figure is a :class:`Contribution` of one source (a document line, a payroll
VAT record, a regularisation), so the grid detail and the declared lines of a filing
are the same list the grids are summed from.

A file handed out is stored with what it declares (:func:`export_return`), and the
filing is recorded from the export of the file the human uploaded
(:func:`record_filing`), never from a re-render: what moves in the books after the
export is declared by the next return (:func:`prepare_return`).
"""

from __future__ import annotations

import contextvars
import datetime
import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal

from komptine.audit import log_audit
from komptine.branding import display_name
from komptine.db import Connection
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import load_closing
from komptine.i18n import M_
from komptine.locked_years import holds
from komptine.vat import _quarter_dates, check_vat_period, check_vat_year

#: Every grid of the Intervat periodic return (91 is obsolete since 2021).
INTERVAT_GRIDS = (
    "00", "01", "02", "03", "44", "45", "46", "47", "48", "49",
    "54", "55", "56", "57", "59", "61", "62", "63", "64", "71", "72",
    "81", "82", "83", "84", "85", "86", "87", "88",
)  # fmt: skip

SALE_TYPES = ("sale_invoice", "credit_note_sale_reversal")
_SALE_DUPLICATE_BLOCKERS = frozenset(
    {"ambiguous_unnumbered_sale_duplicate", "ambiguous_numbered_sale_duplicate"}
)
PURCHASE_TYPES = ("purchase_invoice", "credit_note_purchase_reversal")
CREDIT_NOTE_TYPES = ("credit_note_sale_reversal", "credit_note_purchase_reversal")

#: 0 % sale grids a company filing with komptine names explicitly.
ZERO_RATE_SALE_GRIDS = ("00", "44", "45", "46", "47")
_RATED_SALE_GRID = {Decimal("0.06"): "01", Decimal("0.12"): "02", Decimal("0.21"): "03"}
_NATURE_GRIDS = ("81", "82", "83")
_REVERSE_CHARGE_GRIDS = ("86", "87", "88")
_REVERSE_CHARGE_RATE = Decimal("0.21")
#: An exchange rate older than this, at the document's date, is not used.
_MAX_RATE_AGE_DAYS = 7

_CENT = Decimal("0.01")
_ZERO = Decimal("0")


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT)


# ---------------------------------------------------------------------------
# The mode
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FilingMode:
    """The company's returns are prepared by komptine from ``start`` (year, quarter).

    ``end`` is the first quarter whose return is filed outside komptine again
    (:func:`end_vat_filing`), or None. The quarters from ``start`` up to ``end`` are
    komptine's for ever, as filed; before and from ``end`` on, the payment-linked engine of
    ``komptine.vat`` computes them, as for a company without the mode.
    """

    start: tuple[int, int]
    end: tuple[int, int] | None = None

    @property
    def start_label(self) -> str:
        return f"{self.start[0]}-Q{self.start[1]}"

    @property
    def end_label(self) -> str | None:
        return None if self.end is None else _quarter_label(self.end)

    @property
    def last_label(self) -> str | None:
        """The last quarter komptine prepares, when its filing has an end."""
        return None if self.end is None else _quarter_label(_previous_quarter(self.end))

    def covers(self, year: int, period: int, period_type: str) -> bool:
        return (
            period_type == "quarter"
            and (year, period) >= self.start
            and (self.end is None or (year, period) < self.end)
        )


def _well_formed_quarter(text: str | None) -> tuple[int, int] | None:
    """``text`` as ``(year, quarter)`` when it is written like 2026-Q3, whatever the year."""
    match = re.fullmatch(r"(\d{4})-Q([1-4])", str(text or "").strip())
    return None if match is None else (int(match.group(1)), int(match.group(2)))


def parse_quarter(text: str) -> tuple[int, int]:
    quarter = _well_formed_quarter(text)
    if quarter is None:
        raise ValidationError(f"{text!r} is not a quarter like 2026-Q3")
    check_vat_year(quarter[0])  # 0000-Q1 is well formed, and no VAT year
    return quarter


#: What to do about a stored quarter that no longer reads (:func:`repair_vat_filing`).
_REPAIR = (
    "record the quarters {product} prepares the returns for with `komptine vat repair-filing"
    " --start <year>-Q<n> [--end <year>-Q<n>] --basis … --username …`, or remove the mode"
    " under which nothing was recorded with `komptine vat repair-filing --disable --basis …"
    " --username …`"
)

#: Set by :func:`repair_vat_filing` alone, to read the closed years as they were before it
#: writes: a stored quarter written like one is then taken as it is written (1900-Q4 covers
#: every quarter from 1900 on, an end before its start covers none), as the writers that
#: stored it read it.
_AS_STORED = contextvars.ContextVar("komptine_vat_filing_as_stored", default=False)


def filing_mode(conn: Connection) -> FilingMode | None:
    """The company's VAT filing mode, or None when its accountant files its returns.

    A database without ``company_info`` (a hand-built test schema) has no mode, as the
    payment-linked engine it then runs never needed the table.
    """
    from komptine.db import OperationalError

    try:
        rows = conn.execute(
            "SELECT key, value FROM company_info"
            " WHERE key IN ('vat_filing', 'vat_filing_start', 'vat_filing_end')"
        ).fetchall()
    except OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None
    settings = {r["key"]: r["value"] for r in rows}
    if settings.get("vat_filing") != "quarter":
        return None
    quarters = {}
    for key in ("vat_filing_start", "vat_filing_end"):
        value = settings.get(key)  # the end is absent until end_vat_filing records one
        if value is None and key == "vat_filing_end":
            quarters[key] = None
            continue
        try:
            quarters[key] = parse_quarter(str(value))
        except ValidationError as exc:
            as_stored = _well_formed_quarter(value) if _AS_STORED.get() else None
            if as_stored is None:
                # Stored before its writers checked the year (1900-Q4), or as given by
                # PUT /company-info before it refused these keys.
                raise ValidationError(
                    f"company_info.{key} is {value!r}: {exc}; "
                    + _REPAIR.format(product=display_name())
                ) from exc
            quarters[key] = as_stored
    start, end = quarters["vat_filing_start"], quarters["vat_filing_end"]
    if end is not None and end <= start and not _AS_STORED.get():
        # Stored as given by PUT /company-info: a filing that ends before it starts.
        raise ValidationError(
            f"company_info.vat_filing_end is {_quarter_label(end)}, which does not come after"
            f" vat_filing_start {_quarter_label(start)}; " + _REPAIR.format(product=display_name())
        )
    return FilingMode(start=start, end=end)


def _quarter_label(quarter: tuple[int, int]) -> str:
    return f"{quarter[0]}-Q{quarter[1]}"


def _next_quarter(quarter: tuple[int, int]) -> tuple[int, int]:
    year, q = quarter
    return (year + 1, 1) if q == 4 else (year, q + 1)


def _previous_quarter(quarter: tuple[int, int]) -> tuple[int, int]:
    year, q = quarter
    return (year - 1, 4) if q == 1 else (year, q - 1)


def _returns_filed_elsewhere(conn: Connection) -> list[tuple[int, int, str]]:
    """``(year, period, period_type)`` of every return filed outside komptine.

    A filed ``vat_submissions`` row (``vat.submission_is_filed``) that is not one of
    komptine's own filings (``vat_filings``).
    """
    from komptine.vat import submission_is_filed

    rows = conn.execute(
        "SELECT s.year, s.period, s.period_type, s.grid_data, s.submission_date"
        " FROM vat_submissions s"
        " WHERE NOT EXISTS (SELECT 1 FROM vat_filings f WHERE f.submission_id = s.id)"
    ).fetchall()
    return [
        (r["year"], r["period"], r["period_type"])
        for r in rows
        if submission_is_filed(r["grid_data"], submission_date=r["submission_date"])
    ]


def _refuse_start_over_filed_returns(conn: Connection, new: tuple[int, int]) -> None:
    """The returns filed outside komptine stay theirs: monthly, or before the start, refused."""
    filed = _returns_filed_elsewhere(conn)
    if not filed:
        return
    year, period, kind = max(filed, key=lambda p: (p[0], p[1] * 3 if p[2] == "quarter" else p[1]))
    if kind != "quarter":
        raise ValidationError(
            f"the last return recorded, {year}-{period:02d}, is monthly: {display_name()} prepares"
            " quarterly returns only"
        )
    last = max((y, p if t == "quarter" else (p - 1) // 3 + 1) for y, p, t in filed)
    if new <= last:
        raise ValidationError(
            f"the return of {_quarter_label(last)} was filed outside {display_name()}:"
            f" {display_name()} can prepare"
            f" the returns from {_quarter_label(_next_quarter(last))} at the earliest"
        )


def _filed_elsewhere_from(
    conn: Connection, first: tuple[int, int], last: tuple[int, int] | None
) -> str | None:
    """The first return filed outside komptine from quarter ``first`` to ``last`` (None: on)."""
    for year, period, kind in sorted(_returns_filed_elsewhere(conn)):
        quarter = (year, period if kind == "quarter" else (period - 1) // 3 + 1)
        if quarter >= first and (last is None or quarter <= last):
            return _quarter_label((year, period)) if kind == "quarter" else f"{year}-{period:02d}"
    return None


def _closed_year_among(
    conn: Connection, first: tuple[int, int], last: tuple[int, int] | None
) -> int | None:
    """The first closed exercise among the quarters ``first`` to ``last`` (None: on), if any.

    A snapshot names an exercise, a quarter a calendar year: each quarter is read by the
    exercises its days fall in. For a company closing on 30 June, 2025-Q4 belongs to
    exercise 2026 (2025-07-01 to 2026-06-30), and a quarter may straddle two exercises
    when the closing month is not a quarter's last. A year of a long first exercise is
    closed with it once it is deposited, though only its last year has a snapshot.
    """
    from komptine.year_close import bnb_filed_calendar_years

    closing = load_closing(conn)
    low = closing.year_of(_quarter_dates(*first)[0])
    high = closing.year_of(_quarter_dates(*last)[1]) if last is not None else None
    years = {
        int(r["year"])
        for r in conn.execute("SELECT year FROM year_snapshots WHERE superseded_at IS NULL")
    } | set(bnb_filed_calendar_years(conn))
    inside = [y for y in years if y >= low and (high is None or y <= high)]
    return min(inside) if inside else None


def _last_quarter_handed_out(conn: Connection) -> tuple[int, int] | None:
    """The last quarter whose return komptine exported or recorded, if any."""
    row = conn.execute(
        "SELECT MAX(year * 10 + period) AS q FROM ("
        " SELECT year, period FROM vat_exports WHERE period_type = 'quarter'"
        " UNION ALL SELECT year, period FROM vat_filings WHERE period_type = 'quarter')"
    ).fetchone()
    return None if row["q"] is None else divmod(row["q"], 10)


def _refuse_other_regime(conn: Connection) -> None:
    regime = conn.execute("SELECT value FROM company_info WHERE key = 'vat_regime'").fetchone()
    if regime is not None and regime["value"] != "quarterly":
        raise ValidationError(
            f"the company's VAT regime is {regime['value']}: {display_name()} prepares quarterly"
            " returns"
            " only (`komptine company set --vat-regime`)"
        )


def _withdraw_end(
    conn: Connection, current: FilingMode, *, basis: str, username: str
) -> FilingMode:
    """Give komptine the returns from the end on again: no end any more; audited.

    Refused once a return of a quarter from the end on is recorded outside komptine (the
    accountant's period has begun: its returns stay theirs), and over a closed year.
    """
    elsewhere = _filed_elsewhere_from(conn, current.end, None)
    if elsewhere is not None:
        raise ValidationError(
            f"the return of {elsewhere} was filed outside {display_name()}: {display_name()}'s"
            " filing stays ended"
            f" from {current.end_label} ({display_name()} prepares one period of a company's"
            " returns)"
        )
    closed = _closed_year_among(conn, current.end, None)
    if closed is not None:
        raise ValidationError(
            f"{closed} is closed: its quarters keep the engine they were closed with, so the"
            f" end of {display_name()}'s filing ({current.end_label}) stays"
        )
    conn.execute("DELETE FROM company_info WHERE key = 'vat_filing_end'")
    log_audit(
        conn,
        username,
        "end",
        "company_info",
        "vat_filing",
        {
            "vat_filing_end": {"old": current.end_label, "new": None},
            "basis": {"old": None, "new": basis.strip()},
        },
    )
    return FilingMode(start=current.start)


def enable_vat_filing(conn: Connection, *, start: str, basis: str, username: str) -> FilingMode:
    """Have komptine prepare the company's quarterly returns from ``start`` on; audited.

    Refused when:

    * the company's recorded VAT regime (``company_info.vat_regime``) is not quarterly,
      or the last return recorded is monthly: komptine prepares quarterly returns only;
    * a return from ``start`` on was filed outside komptine: the start is the quarter after
      the last return filed, at the earliest;
    * a year whose quarters would change engine is closed — from the earlier of the
      current and the new start: its frozen quarters were computed by one engine;
    * the start moves later over a quarter komptine filed or regularised: the next return
      would reverse what was declared, and the filed quarter would be computed again;
    * the start moves earlier once a return from the current start is recorded.

    The same start again changes nothing. Once komptine's filing has an end
    (:func:`end_vat_filing`), the same start withdraws it — refused once a return from
    the end on is recorded outside komptine — and any other start is refused: komptine
    prepares one period of a company's returns. The caller commits.
    """
    if not username.strip():
        raise ValidationError("enabling VAT filing needs a username (audited)")
    if not basis.strip():
        raise ValidationError("enabling VAT filing needs a basis (who files today, from when)")
    year, quarter = parse_quarter(start)
    new = (year, quarter)
    current = filing_mode(conn)
    if current is not None and current.end is None and current.start == new:
        return current
    _refuse_other_regime(conn)
    if current is not None and current.end is not None:
        if new != current.start:
            raise ValidationError(
                f"{display_name()} prepared this company's returns from {current.start_label} to"
                f" {current.last_label}, and its filing ends from {current.end_label}:"
                f" {display_name()}"
                " prepares one period of a company's returns, so another start is refused."
                f" To give {display_name()} the returns from {current.end_label} again, withdraw"
                " the end:"
                f" `komptine vat enable-filing --start {current.start_label}`, while no return"
                f" from {current.end_label} on is recorded outside {display_name()}"
            )
        return _withdraw_end(conn, current, basis=basis, username=username)
    _refuse_start_over_filed_returns(conn, new)
    first = new if current is None else min(new, current.start)
    closed = _closed_year_among(conn, first, None)
    if closed is not None:
        raise ValidationError(
            f"{closed} is closed: {display_name()} can prepare the returns only from the first"
            " "
            "quarter of a year that is not closed, and a closed year's quarters keep the engine"
            " they were closed with"
        )
    if current is not None and new > current.start:
        for table, what in (("vat_filings", "filed"), ("vat_regularisations", "regularised")):
            row = conn.execute(
                f"SELECT year, period FROM {table} WHERE period_type = 'quarter'"
                " AND (year * 10 + period) < ? ORDER BY year, period LIMIT 1",
                (year * 10 + quarter,),
            ).fetchone()
            if row is not None:
                raise ValidationError(
                    f"{display_name()} {what} {row['year']}-Q{row['period']}: the start cannot move"
                    " past"
                    f" a quarter {display_name()} prepared"
                )
    if current is not None and new < current.start:
        from komptine.vat import submission_is_filed

        # The shared predicate: the explicit not-filed marker is no filed return.
        rows = conn.execute(
            "SELECT grid_data, submission_date FROM vat_submissions WHERE period_type = 'quarter'"
            " AND (year * 10 + period) >= ?",
            (current.start[0] * 10 + current.start[1],),
        ).fetchall()
        if any(
            submission_is_filed(r["grid_data"], submission_date=r["submission_date"]) for r in rows
        ):
            raise ValidationError(
                f"returns from {current.start_label} are recorded: the start cannot move earlier"
            )
    label = f"{year}-Q{quarter}"
    for key, value in (("vat_filing", "quarter"), ("vat_filing_start", label)):
        conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))
    # The last VAT line written before the switch: every 0 % sale line up to it was
    # stored on grid 46 whatever its invoice said (see _forced_to_46).
    last_line = conn.execute("SELECT COALESCE(MAX(id), 0) AS n FROM document_vat_lines").fetchone()
    log_audit(
        conn,
        username,
        "enable",
        "company_info",
        "vat_filing",
        {
            "vat_filing_start": {
                "old": current.start_label if current else None,
                "new": label,
            },
            "basis": {"old": None, "new": basis.strip()},
            "last_vat_line_before": {"old": None, "new": last_line["n"]},
        },
    )
    return FilingMode(start=(year, quarter))


def end_vat_filing(conn: Connection, *, from_quarter: str, basis: str, username: str) -> FilingMode:
    """End komptine's VAT filing: from ``from_quarter`` on, the returns are filed outside komptine.

    Dated and audited (``vat_filing_end`` in ``company_info``). From that quarter on,
    komptine computes the returns as for a company without the mode (the payment-linked
    engine) and their submissions are imported again; the quarters komptine prepared stay
    komptine's, exactly as filed. Refused:

    * without the mode, and on or before its start (komptine would prepare no quarter:
      :func:`disable_vat_filing` stops a mode under which nothing was recorded);
    * on or before the last quarter komptine exported or recorded: a file handed out is
      komptine's return to record;
    * while a regularisation sits on a quarter from the end on: no return would read it;
    * when a year whose quarters change engine is closed;
    * moving an end later over a return recorded outside komptine.

    The same end again changes nothing; :func:`enable_vat_filing` with the start withdraws
    it. The caller commits.
    """
    if not username.strip():
        raise ValidationError("ending VAT filing needs a username (audited)")
    if not basis.strip():
        raise ValidationError("ending VAT filing needs a basis (who files from then on)")
    new = parse_quarter(from_quarter)
    current = filing_mode(conn)
    if current is None:
        raise ValidationError(
            f"{display_name()} does not prepare this company's VAT returns: nothing ends"
        )
    if current.end == new:
        return current
    if new <= current.start:
        raise ValidationError(
            f"{display_name()} prepares the returns from {current.start_label}: an end on or before"
            " it"
            f" leaves {display_name()} no quarter; a mode under which nothing was recorded stops"
            " with"
            " `komptine vat disable-filing`"
        )
    handed_out = _last_quarter_handed_out(conn)
    if handed_out is not None and new <= handed_out:
        raise ValidationError(
            f"{display_name()} exported or recorded the return of {_quarter_label(handed_out)}:"
            " that"
            f" return is {display_name()}'s to record, so {display_name()}'s filing ends from"
            f" {_quarter_label(_next_quarter(handed_out))} at the earliest"
        )
    reg = conn.execute(
        "SELECT id, year, period FROM vat_regularisations WHERE period_type = 'quarter'"
        " AND (year * 10 + period) >= ? ORDER BY year, period, id LIMIT 1",
        (new[0] * 10 + new[1],),
    ).fetchone()
    if reg is not None:
        raise ValidationError(
            f"regularisation {reg['id']} is on {reg['year']}-Q{reg['period']}: no return"
            f" filed outside {display_name()} reads it; remove it first (`komptine vat"
            " drop-regularisation"
            f" {reg['id']}`), or end from a later quarter"
        )
    old = current.end
    changing = (new, None) if old is None else (min(new, old), _previous_quarter(max(new, old)))
    closed = _closed_year_among(conn, *changing)
    if closed is not None:
        raise ValidationError(
            f"{closed} is closed: its quarters keep the engine they were closed with, so"
            f" {display_name()}'s filing cannot end within it"
        )
    if old is not None and new > old:
        elsewhere = _filed_elsewhere_from(conn, old, _previous_quarter(new))
        if elsewhere is not None:
            raise ValidationError(
                f"the return of {elsewhere} was filed outside {display_name()}: the end cannot move"
                " past it"
            )
    label = _quarter_label(new)
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_filing_end', ?)", (label,)
    )
    log_audit(
        conn,
        username,
        "end",
        "company_info",
        "vat_filing",
        {
            "vat_filing_end": {"old": current.end_label, "new": label},
            "basis": {"old": None, "new": basis.strip()},
        },
    )
    return FilingMode(start=current.start, end=new)


def disable_vat_filing(conn: Connection, *, basis: str, username: str) -> FilingMode | None:
    """Stop komptine preparing the company's VAT returns; audited. Returns the mode it ended.

    For a mode under which nothing was recorded (a company that turns out to have no VAT
    number, ``company.set_company``). Once a quarter was exported, filed, regularised
    or closed, those returns stay komptine's: refused, pointing to
    :func:`end_vat_filing` — and, once its end is recorded, nothing more to stop. Nothing
    to stop returns None. The caller commits.
    """
    if not username.strip():
        raise ValidationError("stopping VAT filing needs a username (audited)")
    if not basis.strip():
        raise ValidationError("stopping VAT filing needs a basis")
    current = filing_mode(conn)
    if current is None:
        return None
    filed = conn.execute("SELECT COUNT(*) AS n FROM vat_filings").fetchone()["n"]
    regularised = conn.execute("SELECT COUNT(*) AS n FROM vat_regularisations").fetchone()["n"]
    if filed or regularised:
        if current.end is not None:
            return None  # its end stops it already; what komptine filed stays komptine's
        raise ValidationError(
            f"{display_name()} prepares this company's VAT returns since {current.start_label} and"
            " has "
            f"recorded {filed} return(s) and {regularised} regularisation(s): it keeps doing so"
            " until the end of its filing is recorded — `komptine vat end-filing --from"
            " <year>-Q<n> --basis … --username …`, from the first quarter filed outside"
            f" {display_name()}"
        )
    handed_out = _last_quarter_handed_out(conn)
    last = _previous_quarter(current.end) if current.end is not None else None
    closed = _closed_year_among(conn, current.start, last)
    if handed_out is not None or closed is not None:
        if current.end is not None:
            return None
        reason = (
            f"the return of {_quarter_label(handed_out)} was exported"
            if handed_out is not None
            else f"the year {closed} is closed"
        )
        raise ValidationError(
            f"cannot remove VAT filing since {current.start_label}: {reason}. "
            "Use `komptine vat end-filing` to preserve the earlier quarters."
        )
    conn.execute(
        "DELETE FROM company_info WHERE key IN ('vat_filing', 'vat_filing_start', 'vat_filing_end')"
    )
    changes = {
        "vat_filing_start": {"old": current.start_label, "new": None},
        "basis": {"old": None, "new": basis.strip()},
    }
    if current.end is not None:
        changes["vat_filing_end"] = {"old": current.end_label, "new": None}
    log_audit(conn, username, "disable", "company_info", "vat_filing", changes)
    return current


def _straddled_quarters(conn: Connection) -> list[tuple[tuple[int, int], str, int, str, str]]:
    """The quarters that hold days of a locked exercise but no snapshot holds.

    A snapshot holds the returns of the quarters that end within its exercise. A company
    closing on 31 May puts April and May in the deposited exercise, and the quarter that
    holds them in the next one: while that one is not closed, nothing frozen shows the
    quarter. Each comes as ``(quarter, lock, year, first day, last locked day)``.
    """
    from komptine.year_close import locked_years

    closing = load_closing(conn)
    snapshots = {
        row[0]
        for row in conn.execute(
            "SELECT year FROM year_snapshots WHERE superseded_at IS NULL"
        ).fetchall()
    }
    straddled = []
    for year, lock in sorted(locked_years(conn).items()):
        end = closing.bounds(year)[1]
        quarter = (int(end[:4]), (int(end[5:7]) - 1) // 3 + 1)
        first, last = _quarter_dates(*quarter)
        if last == end or closing.year_of(last) in snapshots:
            continue  # the quarter ends within a closed exercise: its snapshot holds it
        straddled.append((quarter, lock, year, first, end))
    return straddled


def repair_vat_filing(
    conn: Connection,
    *,
    start: str | None,
    end: str | None,
    basis: str,
    username: str,
    disable: bool = False,
) -> FilingMode | None:
    """Replace the stored quarters of komptine's VAT filing that no longer read; audited.

    A quarter the writers accepted before they checked its year (1900-Q4, 9999-Q2), or a
    value ``PUT /company-info`` stored as given before it refused these keys (« Q1 2026 »,
    an end before its start), leaves :func:`filing_mode` unreadable, and every writer reads
    the current mode first: none of them could correct it. This one is refused while the
    mode reads (:func:`enable_vat_filing`, :func:`end_vat_filing` and
    :func:`disable_vat_filing` change it then), and checks the replacement on its own: each
    quarter well formed and a VAT year, the end after the start, the company quarterly;
    every quarter komptine exported, filed or regularised still its own; no return filed
    outside komptine among the quarters it will prepare. ``disable`` removes the mode
    instead, for a company under which nothing was recorded (a monthly, exempt or franchise
    company whose setting was stored as given): refused once komptine exported, filed or
    regularised a quarter.

    The stored value may have replaced the one a closed year was computed with (2024 filed
    from 2024-Q1, its start overwritten since), so every closed or deposited exercise is
    judged once the repair is written (:func:`komptine.locked_years.refuse_unless_as_frozen`):
    against its figures before the repair where they can be read (a stored quarter written
    like one is read as written), so a difference already there holds nothing up; against
    its snapshot otherwise. A repair that moves one is undone. The setting, that judgment
    and the audit row are one write. The caller commits.
    """
    if not username.strip():
        raise ValidationError("repairing VAT filing needs a username (audited)")
    if not basis.strip():
        raise ValidationError("repairing VAT filing needs a basis (who files, from when)")
    try:
        filing_mode(conn)
    except ValidationError as exc:
        problem = str(exc)
    else:
        raise ValidationError(
            f"{display_name()}'s VAT filing reads as stored: nothing to repair. Change it with"
            " `komptine vat enable-filing`, `vat end-filing` or `vat disable-filing`"
        )
    recorded = [
        (what, (row["year"], row["period"]))
        for table, what in (
            ("vat_filings", "filed"),
            ("vat_exports", "exported"),
            ("vat_regularisations", "regularised"),
        )
        for row in conn.execute(
            f"SELECT DISTINCT year, period FROM {table} WHERE period_type = 'quarter'"
            " ORDER BY year, period"
        ).fetchall()
    ]
    new_start = new_end = None
    if disable:
        if start is not None or end is not None:
            raise ValidationError("removing the VAT filing mode takes no quarter")
        if recorded:
            what, quarter = recorded[0]
            raise ValidationError(
                f"{display_name()} {what} {_quarter_label(quarter)}: those returns stay its own,"
                " so the mode is repaired, not removed (`komptine vat repair-filing --start"
                " <year>-Q<n> …`)"
            )
    else:
        if start is None:
            raise ValidationError(
                "repairing VAT filing needs its first quarter (--start), or --disable"
            )
        new_start = parse_quarter(start)
        new_end = None if end is None else parse_quarter(end)
        if new_end is not None and new_end <= new_start:
            raise ValidationError(
                f"the end {_quarter_label(new_end)} must come after the start"
                f" {_quarter_label(new_start)}"
            )
        _refuse_other_regime(conn)
        last = None if new_end is None else _previous_quarter(new_end)
        for what, quarter in recorded:
            if quarter < new_start or (last is not None and quarter > last):
                raise ValidationError(
                    f"{display_name()} {what} {_quarter_label(quarter)}: the quarters it prepares"
                    " must include it"
                )
        elsewhere = _filed_elsewhere_from(conn, new_start, last)
        if elsewhere is not None:
            raise ValidationError(
                f"the return of {elsewhere} was filed outside {display_name()}: its quarters"
                " cannot include it"
            )
    stored = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM company_info"
            " WHERE key IN ('vat_filing', 'vat_filing_start', 'vat_filing_end')"
        ).fetchall()
    }
    from komptine.locked_years import frozen_differences, refuse_unless_as_frozen
    from komptine.year_close import lock_way_out

    action = "Removing the VAT filing mode" if disable else "Repairing the VAT filing mode"
    # A quarter that holds days of a locked exercise, and that no snapshot holds, keeps the
    # engine it had, as the other writers keep it (``_closed_year_among``): a May sale of a
    # company closing on 31 May left its quarter, the deposit unchanged on paper.
    old_start = _well_formed_quarter(stored.get("vat_filing_start"))
    old_end = _well_formed_quarter(stored.get("vat_filing_end"))
    known = old_start is not None and ("vat_filing_end" not in stored or old_end is not None)
    for quarter, lock, year, first, last in _straddled_quarters(conn):
        was = known and FilingMode(start=old_start, end=old_end).covers(*quarter, "quarter")
        will = new_start is not None and FilingMode(start=new_start, end=new_end).covers(
            *quarter, "quarter"
        )
        if known:
            moves = was != will
        else:  # what the stored value meant cannot be read: any of its days could move
            moves = (
                conn.execute(
                    "SELECT 1 FROM documents WHERE is_void = 0 AND document_date BETWEEN ? AND ?"
                    " UNION ALL SELECT 1 FROM journal_entries WHERE entry_date BETWEEN ? AND ?"
                    " LIMIT 1",
                    (first, last, first, last),
                ).fetchone()
                is not None
            )
        if moves:
            raise ValidationError(
                f"{action}: {_quarter_label(quarter)} holds days of {lock} year {year}, which"
                f" ends on {last}, and no snapshot holds that quarter, so its engine stays as"
                f" it was. {lock_way_out(lock, year)}"
            )

    as_stored = _AS_STORED.set(True)
    try:
        before = frozen_differences(conn)
    finally:
        _AS_STORED.reset(as_stored)

    label = None if new_start is None else _quarter_label(new_start)
    conn.execute("SAVEPOINT repair_vat_filing")
    try:
        if disable:
            conn.execute(
                "DELETE FROM company_info"
                " WHERE key IN ('vat_filing', 'vat_filing_start', 'vat_filing_end')"
            )
        else:
            for key, value in (("vat_filing", "quarter"), ("vat_filing_start", label)):
                conn.execute(
                    "INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value)
                )
            if new_end is None:
                conn.execute("DELETE FROM company_info WHERE key = 'vat_filing_end'")
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_filing_end', ?)",
                    (_quarter_label(new_end),),
                )
        refuse_unless_as_frozen(conn, action, before=before)
        log_audit(
            conn,
            username,
            "repair",
            "company_info",
            "vat_filing",
            {
                "vat_filing": {
                    "old": stored.get("vat_filing"),
                    "new": None if disable else "quarter",
                },
                "vat_filing_start": {"old": stored.get("vat_filing_start"), "new": label},
                "vat_filing_end": {
                    "old": stored.get("vat_filing_end"),
                    "new": None if new_end is None else _quarter_label(new_end),
                },
                "unreadable": {"old": problem, "new": None},
                "basis": {"old": None, "new": basis.strip()},
            },
        )
    except BaseException:
        conn.execute("ROLLBACK TO repair_vat_filing")
        conn.execute("RELEASE repair_vat_filing")
        raise
    # Not released here: a savepoint that opened the transaction commits when released, and
    # committing is the caller's. Its commit (or rollback) ends it with the rest.
    return None if disable else FilingMode(start=new_start, end=new_end)


# ---------------------------------------------------------------------------
# Regularisations (grids 61 / 62)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Regularisation:
    id: int
    year: int
    quarter: int
    grid: str
    amount: Decimal
    basis: str
    document_id: str | None
    created_by: str


def years_prepared(conn: Connection) -> frozenset[int]:
    """The first year whose returns komptine prepares, for ``locked_years.hold``.

    The invoice-basis return reads what the payment-linked one never does: every
    document of a quarter for its date alone, the rule of its counterparty (the
    deduction of an invoice not booked yet) and the regularisations. A writer of
    those reaches every year komptine prepares, and the hold watches the locked
    ones from this year on. Empty without the mode: nothing to watch.
    """
    mode = filing_mode(conn)
    return frozenset() if mode is None else frozenset({mode.start[0]})


def years_reading(conn: Connection, days: Iterable[str]) -> frozenset[int]:
    """The years whose return reads a document dated one of ``days`` for that date alone.

    A day or its month (``YYYY-MM``). A date in another form falls in no quarter:
    the writer's own check says so.
    """
    mode = filing_mode(conn)
    if mode is None:
        return frozenset()
    quarters = (_quarter_of(day) for day in days if re.match(r"\d{4}-(0[1-9]|1[0-2])", day))
    return frozenset(year for year, quarter in quarters if mode.covers(year, quarter, "quarter"))


def _year_of_a_regularisation(conn: Connection, reg_id: int, *args, **kwargs) -> frozenset[int]:
    row = conn.execute("SELECT year FROM vat_regularisations WHERE id = ?", (reg_id,)).fetchone()
    return frozenset() if row is None else frozenset({int(row["year"])})


def _quarter_is_filed(conn: Connection, year: int, quarter: int) -> bool:
    from komptine.vat import submission_is_filed

    row = conn.execute(
        "SELECT grid_data, submission_date FROM vat_submissions"
        " WHERE year = ? AND period = ? AND period_type = 'quarter'",
        (year, quarter),
    ).fetchone()
    return row is not None and submission_is_filed(
        row["grid_data"], submission_date=row["submission_date"]
    )


def _last_export(conn: Connection, year: int, quarter: int):
    """The quarter's last ``vat_exports`` row (any file), or None."""
    return conn.execute(
        "SELECT id, exported_at FROM vat_exports WHERE period_type = 'quarter' AND year = ?"
        " AND period = ? ORDER BY id DESC LIMIT 1",
        (year, quarter),
    ).fetchone()


def _refuse_after_export(
    conn: Connection,
    year: int,
    quarter: int,
    *,
    consequence: str,
    remedy: str,
    not_uploaded: bool,
) -> int | None:
    """A quarter's regularisations are those of the file handed out, once it is exported.

    The filing is recorded from the export of the file uploaded (:func:`record_filing`),
    and no later return reads a quarter's regularisations: one added after the export
    would be declared by no return, one removed would stay declared and be gone from the
    books. Refused, unless the human says the file is not uploaded (``not_uploaded``): the
    quarter is then exported again, and :func:`record_filing` refuses the earlier file.
    Returns the id of the quarter's last export when ``not_uploaded`` let the change
    through.
    """
    exported = _last_export(conn, year, quarter)
    if exported is None:
        return None
    if not_uploaded:
        return exported["id"]
    label = _quarter_label((year, quarter))
    raise ValidationError(
        f"{label} was exported on {str(exported['exported_at'])[:10]}: the file handed out"
        f" declares its regularisations as they were and its filing is recorded from that"
        f" file, so {consequence}. {remedy} the next quarter"
        f" ({_quarter_label(_next_quarter((year, quarter)))}); or, if that file is not"
        f" uploaded to Intervat, say so (--not-uploaded) and export {label} again"
    )


@holds("Regularising this quarter", years=lambda conn, year, *args, **kwargs: {year})
def add_regularisation(
    conn: Connection,
    year: int,
    quarter: int,
    *,
    grid: str,
    amount: Decimal,
    basis: str,
    username: str,
    document_id: str | None = None,
    not_uploaded: bool = False,
) -> Regularisation:
    """Record a regularisation in grid 61 (for the State) or 62 (for the company); audited.

    The basis says what is regularised and why (the notice asks for the supporting
    documents to be kept). Refused on a quarter komptine does not prepare (no return would
    ever read it), on a quarter already filed, and on a quarter exported already
    (:func:`_refuse_after_export`) unless ``not_uploaded``: the human says the file handed
    out is not uploaded, and the quarter is exported again. The caller commits.
    """
    if grid not in ("61", "62"):
        raise ValidationError("a regularisation goes to grid 61 (for the State) or 62")
    if amount <= _ZERO or amount != _cents(amount):
        raise ValidationError("a regularisation is a positive amount with two decimals")
    if not basis.strip():
        raise ValidationError("a regularisation needs its basis")
    if not username.strip():
        raise ValidationError("a regularisation needs a username (audited)")
    mode = filing_mode(conn)
    if mode is None or not mode.covers(year, quarter, "quarter"):
        raise ValidationError(
            f"{display_name()} does not prepare the return of {year}-Q{quarter}: no return would"
            " read a"
            f" regularisation there (regularise in the return {display_name()} prepares next)"
        )
    if _quarter_is_filed(conn, year, quarter):
        raise ValidationError(f"{year}-Q{quarter} is filed: regularise in an open quarter")
    exported = _refuse_after_export(
        conn,
        year,
        quarter,
        consequence="a regularisation added now would be declared by no return",
        remedy="Put it on",
        not_uploaded=not_uploaded,
    )
    cursor = conn.execute(
        "INSERT INTO vat_regularisations"
        " (period_type, year, period, grid, amount, basis, document_id, created_by)"
        " VALUES ('quarter', ?, ?, ?, ?, ?, ?, ?)",
        (year, quarter, grid, str(amount), basis.strip(), document_id, username),
    )
    reg_id = cursor.lastrowid
    changes = {
        "period": {"old": None, "new": f"{year}-Q{quarter}"},
        "grid": {"old": None, "new": grid},
        "amount": {"old": None, "new": str(amount)},
        "basis": {"old": None, "new": basis.strip()},
    }
    if exported is not None:
        changes["after_export_not_uploaded"] = {"old": None, "new": exported}
    log_audit(conn, username, "create", "vat_regularisation", reg_id, changes)
    return Regularisation(reg_id, year, quarter, grid, amount, basis.strip(), document_id, username)


@holds("Removing this regularisation", years=_year_of_a_regularisation)
def delete_regularisation(
    conn: Connection, reg_id: int, *, reason: str, username: str, not_uploaded: bool = False
) -> None:
    """Remove a regularisation of a quarter not yet filed; audited with what it held.

    Refused once the quarter is exported, unless ``not_uploaded`` (see
    :func:`add_regularisation`).
    """
    if not reason.strip():
        raise ValidationError("removing a regularisation needs a reason")
    row = conn.execute("SELECT * FROM vat_regularisations WHERE id = ?", (reg_id,)).fetchone()
    if row is None:
        raise ValidationError(f"no regularisation {reg_id}")
    if _quarter_is_filed(conn, row["year"], row["period"]):
        raise ValidationError(f"{row['year']}-Q{row['period']} is filed: it cannot change")
    exported = _refuse_after_export(
        conn,
        row["year"],
        row["period"],
        consequence="this one would stay declared once gone from the books",
        remedy="Regularise the opposite in",
        not_uploaded=not_uploaded,
    )
    conn.execute("DELETE FROM vat_regularisations WHERE id = ?", (reg_id,))
    changes = {
        "grid": {"old": row["grid"], "new": None},
        "amount": {"old": row["amount"], "new": None},
        "basis": {"old": row["basis"], "new": None},
        "reason": {"old": None, "new": reason.strip()},
    }
    if exported is not None:
        changes["after_export_not_uploaded"] = {"old": None, "new": exported}
    log_audit(conn, username, "delete", "vat_regularisation", reg_id, changes)


def regularisations(conn: Connection, year: int, quarter: int) -> list[Regularisation]:
    rows = conn.execute(
        "SELECT * FROM vat_regularisations WHERE period_type = 'quarter'"
        " AND year = ? AND period = ? ORDER BY id",
        (year, quarter),
    ).fetchall()
    return [
        Regularisation(
            r["id"],
            r["year"],
            r["period"],
            r["grid"],
            Decimal(r["amount"]),
            r["basis"],
            r["document_id"],
            r["created_by"],
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# The return
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Contribution:
    """What one source puts into one grid (a deduction from a base grid is negative)."""

    grid: str
    amount: Decimal
    #: "document", "wage_vat", "regularisation", "carried_out" (credit notes received the
    #: grid could not absorb, carried on to the next return); in a prepared return also
    #: "correction" (a declared document that changed) and "carried" (the credit notes
    #: carried in from the previous return). "late_sale" is read from returns filed when
    #: a late sale's VAT went to 61 alone; a late sale now places "document" lines.
    source: str
    source_id: str
    line_id: int | None = None
    note: str = ""
    #: The figures of the document line behind it (its own currency), kept with what it
    #: declared: a filed quarter shows them as declared even once the line is replaced,
    #: and a line id can be reused (``document_vat_lines`` has no AUTOINCREMENT).
    line_rate: Decimal | None = None
    line_base: Decimal | None = None
    line_vat: Decimal | None = None
    line_grid: str | None = None


def _decimal_or_none(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _contribution_json(c: Contribution) -> dict:
    """A contribution as the export manifest stores it (amounts as text)."""
    return {
        "grid": c.grid,
        "amount": str(c.amount),
        "source": c.source,
        "source_id": c.source_id,
        "line_id": c.line_id,
        "note": c.note,
        "line_rate": None if c.line_rate is None else str(c.line_rate),
        "line_base": None if c.line_base is None else str(c.line_base),
        "line_vat": None if c.line_vat is None else str(c.line_vat),
        "line_grid": c.line_grid,
    }


def _contribution_from_row(r) -> Contribution:
    """A contribution of a filing's manifest (``vat_filing_lines`` or an export's JSON)."""
    return Contribution(
        grid=r["grid"],
        amount=Decimal(r["amount"]),
        source=r["source"],
        source_id=r["source_id"],
        line_id=r["line_id"],
        note=r["note"] or "",
        line_rate=_decimal_or_none(r["line_rate"]),
        line_base=_decimal_or_none(r["line_base"]),
        line_vat=_decimal_or_none(r["line_vat"]),
        line_grid=r["line_grid"],
    )


@dataclass(frozen=True)
class Issue:
    """Something to resolve (a blocker) or to know (a warning) about the return."""

    code: str
    message: str
    document_id: str | None = None


def _quarter_of(day: str) -> tuple[int, int]:
    return int(day[:4]), (int(day[5:7]) - 1) // 3 + 1


def _eur_rate(conn: Connection, currency: str, day: str) -> tuple[Decimal | None, str | None]:
    """The rate of ``currency`` to EUR at ``day`` — or None and the reason it is unusable."""
    if currency == "EUR":
        return Decimal("1"), None
    row = conn.execute(
        "SELECT rate, rate_date FROM exchange_rates WHERE from_currency = ?"
        " AND to_currency = 'EUR' AND rate_date <= ? ORDER BY rate_date DESC LIMIT 1",
        (currency, day),
    ).fetchone()
    if row is None:
        return None, M_("no {currency}→EUR rate on or before {day}", currency=currency, day=day)
    age = (datetime.date.fromisoformat(day) - datetime.date.fromisoformat(row["rate_date"])).days
    if age > _MAX_RATE_AGE_DAYS:
        return None, M_(
            "the last {currency}→EUR rate before {day} dates from {rate_date}",
            currency=currency,
            day=day,
            rate_date=row["rate_date"],
        )
    return Decimal(row["rate"]), None


@dataclass(frozen=True)
class _Booking:
    """What the books say about a purchase document: deduction rate and nature."""

    rate: Decimal | None
    account: str | None


#: The account classes that say what a purchase is: capital goods (2) and charges (6), the
#: classes its nature grid 81 / 82 / 83 is read from. A line on any other account — a
#: deposit on 406, a supplier on 440, a suspense account 499, a bank — says how the
#: invoice was paid, not what was bought nor at which rate its VAT is deductible.
_PURCHASE_ACCOUNT_CLASSES = ("2", "6")


def _states_the_purchase(account: str) -> bool:
    return account[:1] in _PURCHASE_ACCOUNT_CLASSES


def _bookings(
    conn: Connection, document_ids: list[str], *, legacy_credit_notes: bool = False
) -> tuple[dict[str, _Booking], dict[str, _Booking], set[str]]:
    """Deduction rate and main account of each purchase whose booking says what was bought.

    Returns ``(bookings, charge_bookings, ambiguous_docs)``:

    - ``bookings``: per-document booking for normal/credit lines (for a gross-split
      mixed credit note, resolved strictly from the credit-side lines).
    - ``charge_bookings``: for a gross-split mixed credit note, resolved strictly from
      the charge-side lines (e.g. ``Dr 600 121.00`` alongside ``Cr 416 150.00``); absent
      otherwise (callers fall back to ``bookings``).
    - ``ambiguous_docs``: mixed credit notes booked to an ambiguous same-side split
      (2+ expandable lines all on the same side).

    Each link of the document to an entry (an allocation to a booked payment, an
    entry–document link) is read through the apportionment every report uses
    (``journal.expansion_document_shares`` / ``journal.expansion_mixed_credit_shares``),
    and each line it reaches is deductible at its own account's rate
    (``vat.resolve_vat_deductibility``). Only lines on a class 2 or 6 account say
    what was bought. The private share of a sole proprietor's payment counts
    towards the total weight, at zero deduction, without deciding its nature.
    """
    from komptine.journal import expansion_document_shares, expansion_mixed_credit_shares
    from komptine.vat import (
        load_company_vat_policy,
        load_vat_deductibility_overrides,
        resolve_vat_deductibility,
    )

    if not document_ids:
        return {}, {}, set()
    marks = ",".join("?" * len(document_ids))
    links = conn.execute(
        "SELECT je.id AS je_id, a.document_id, d.document_date, a.allocated_amount AS amount"
        " FROM allocations a"
        " JOIN documents d ON d.id = a.document_id"
        " JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id"
        f" WHERE a.document_id IN ({marks})"
        " UNION ALL"
        " SELECT edl.entry_id AS je_id, edl.document_id, d.document_date,"
        " edl.allocated_amount AS amount"
        " FROM entry_document_links edl"
        " JOIN documents d ON d.id = edl.document_id"
        f" WHERE edl.document_id IN ({marks})",
        (*document_ids, *document_ids),
    ).fetchall()
    if not links:
        return {}, {}, set()
    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn, policy=policy)
    entry_ids = {r["je_id"] for r in links}
    shares = expansion_document_shares(conn, entry_ids)
    if legacy_credit_notes:
        credit_shares, charge_shares, ambiguous_pairs = {}, {}, set()
    else:
        credit_shares, charge_shares, ambiguous_pairs = expansion_mixed_credit_shares(
            conn, entry_ids, document_ids
        )
    ambiguous_docs = {doc_id for _je_id, doc_id in ambiguous_pairs}

    def _accumulate(
        share_map: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]],
        fallback_map: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]] | None,
    ) -> dict[str, _Booking]:
        weights: dict[str, list[tuple[Decimal, Decimal]]] = {}
        accounts: dict[str, dict[str, Decimal]] = {}
        for r in links:
            key = (r["je_id"], r["document_id"])
            parts_for_link = share_map.get(key)
            if parts_for_link is None and fallback_map is not None:
                parts_for_link = fallback_map.get(key)
            if not parts_for_link:
                continue
            weight = abs(Decimal(str(r["amount"]))) or Decimal("1")
            deductible = policy.deductible_on(r["document_date"])
            for share, account in parts_for_link:
                if account != policy.owner_account and not _states_the_purchase(account):
                    continue
                part = share * weight
                rate = resolve_vat_deductibility(
                    account,
                    overrides,
                    company_deductible=deductible,
                    on_date=r["document_date"],
                )
                weights.setdefault(r["document_id"], []).append((part, rate))
                if account == policy.owner_account:
                    continue
                per_doc = accounts.setdefault(r["document_id"], {})
                per_doc[account] = per_doc.get(account, _ZERO) + part
        out: dict[str, _Booking] = {}
        for doc_id, parts in weights.items():
            total = sum((w for w, _ in parts), _ZERO)
            if total <= _ZERO:
                continue
            rate = sum((w * rate for w, rate in parts), _ZERO) / total
            # Even an entirely private payment has a known rate (zero).
            # Omitting it would let the supplier's usual rule win instead.
            by_account = accounts.get(doc_id, {})
            main = max(by_account, key=by_account.__getitem__, default=None)
            out[doc_id] = _Booking(rate=rate, account=main)
        return out

    bookings = _accumulate(credit_shares, shares)
    charge_bookings = _accumulate(charge_shares, shares)
    return bookings, charge_bookings, ambiguous_docs


def _rule_booking(
    conn: Connection, entity_id: int | None, *, on_date: str | None = None
) -> _Booking | None:
    """The deduction rate of the account the counterparty's rule books it to.

    None without a rule, or when the rule's account does not say what was bought (a
    settlement account, see :data:`_PURCHASE_ACCOUNT_CLASSES`).
    """
    from komptine.matching import get_rule_for_entity
    from komptine.vat import (
        company_input_vat_deductible,
        load_vat_deductibility_overrides,
        resolve_vat_deductibility,
    )

    if entity_id is None:
        return None
    rule = get_rule_for_entity(conn, entity_id)
    if rule is None:
        return None
    account = rule.resolve(Decimal("-1"))  # a purchase is money going out
    if not _states_the_purchase(account):
        return None
    rate = resolve_vat_deductibility(
        account,
        load_vat_deductibility_overrides(conn),
        company_deductible=company_input_vat_deductible(conn, on_date=on_date),
        on_date=on_date,
    )
    return _Booking(rate=rate, account=account)


def _nature_grid(line_grid: str, account: str | None) -> str:
    """81 goods, 82 services and sundries, 83 capital goods — by the line or the account."""
    if line_grid in _NATURE_GRIDS:
        return line_grid
    if account is None:
        return "82"
    if account.startswith("2"):
        return "83"
    if account.startswith("60"):
        return "81"
    return "82"


@dataclass(frozen=True)
class _SwitchedOn:
    """When the mode was last switched on, and the last VAT line written before."""

    at: str
    #: ``document_vat_lines.id`` of the last line before the switch (None: not recorded).
    last_line: int | None


def _switched_on_at(conn: Connection) -> _SwitchedOn | None:
    """The audit row of the mode's last switch on, or None if no row records it.

    Before that moment every write path stored a 0 % sale line on grid 46, whatever
    grid the invoice showed (``documents.validate_vat_lines``).
    """
    switched_on = None
    for r in conn.execute(
        "SELECT CAST(created_at AS TEXT) AS at, changes FROM audit_log"
        " WHERE entity_type = 'company_info' AND entity_id = 'vat_filing' AND action = 'enable'"
        " ORDER BY id"
    ):
        changes = json.loads(r["changes"])
        if changes["vat_filing_start"]["old"] is None:
            # Absent from a switch recorded before the mode kept it: then dated only.
            recorded = changes.get("last_vat_line_before")
            last = None if recorded is None else recorded["new"]
            switched_on = _SwitchedOn(at=r["at"], last_line=last)
    return switched_on


def _forced_to_46(line, switched_on: _SwitchedOn | None) -> bool:
    """A 0 % sale line on 46 written before the mode: its grid was forced, not read.

    Before is: among the lines that existed at the switch (the enable row records the
    last one) and written no later than it — a line id can be reused, its timestamp
    cannot go back. A line written again since (its document's VAT lines saved anew)
    names the grid the human gave. Without a record of the switch, every such line is
    unconfirmed.
    """
    if line["vat_grid_code"] != "46" or Decimal(str(line["vat_rate"])) != _ZERO:
        return False
    if switched_on is None or line["written_at"] is None:
        return True
    existed = switched_on.last_line is None or line["id"] <= switched_on.last_line
    return existed and line["written_at"] <= switched_on.at


def _unconfirmed_46(line, switched_on: _SwitchedOn | None, doc_id: str) -> Issue:
    since = f" ({switched_on.at})" if switched_on else ""
    return Issue(
        "zero_rate_grid_unconfirmed",
        M_(
            "VAT line {line}: a 0 % sale stored on grid 46 before {product} prepared the"
            " returns{since}, when every 0 % sale was stored on 46. Check the grid the invoice"
            " shows (44 EU services, 45 co-contractor, 46 EU goods, 47 export or other exempt,"
            " 00 special regime) and save the document's VAT lines again with it (its page on the"
            " dashboard, or PUT /documents/{doc_id}/vat-lines)",
            line=line["id"],
            product=display_name(),
            since=since,
            doc_id=doc_id,
        ),
        doc_id,
    )


@dataclass
class _Documents:
    """The countable documents of a date range and what each puts in each grid."""

    contributions: dict[str, list[Contribution]]
    dates: dict[str, str]
    types: dict[str, str]
    blockers: list[Issue]
    warnings: list[Issue]
    counted: list
    #: Every document of the range and its type, counted or not (its blockers say why not).
    selected: dict[str, str]


def _number_conflict(doc_id: str, other: str) -> Issue:
    return Issue(
        "ambiguous_numbered_sale_duplicate",
        M_(
            "check the invoice numbers and duplicate status of this sale and {other} "
            "before filing. Rescan duplicates after correcting a number.",
            other=other,
        ),
        doc_id,
    )


def _sale_duplicate_issues(counted: list) -> list[Issue]:
    """Check live sales after edits, even if nobody has rerun duplicate detection."""
    from komptine.documents import duplicate_amount_key, normalize_document_number

    # Each party key is independently sufficient. Index the numbers for that
    # day, amount and polarity so many sales at one price take a single pass.
    groups: dict[tuple, dict[str, str]] = {}
    issues: dict[str, Issue] = {}
    for d in counted:
        if d["document_type"] not in SALE_TYPES:
            continue
        doc_id = d["id"]
        number = normalize_document_number(d["document_number"], doc_id)
        amount = duplicate_amount_key(d["amount_incl_vat"], d["currency"])
        for party_key in ("entity_id", "supplier_or_customer", "structured_comm"):
            if not d[party_key]:
                continue
            key = (d["document_type"], d["document_date"], amount, party_key, d[party_key])
            numbers = groups.setdefault(key, {})
            if number and number in numbers:
                issues[doc_id] = _number_conflict(doc_id, numbers[number])
            if numbers and (not number or "" in numbers):
                if number:
                    unknown, other = numbers[""], doc_id
                else:
                    unknown, other = doc_id, next(iter(numbers.values()))
                issues[unknown] = Issue(
                    "ambiguous_unnumbered_sale_duplicate",
                    M_(
                        "unnumbered sale shares date, customer and amount with {other}. "
                        "Mark the duplicate or enter the invoice number and rescan before filing.",
                        other=other,
                    ),
                    unknown,
                )
            numbers.setdefault(number, doc_id)
    return list(issues.values())


def _documents(
    conn: Connection, start: str, end: str, *, legacy_credit_notes: bool = False
) -> _Documents:
    """Every countable document dated from ``start`` to ``end``, placed in its own right."""
    from komptine.journal import _payroll_entity_id
    from komptine.vat import NON_VAT_GRIDS

    by_doc: dict[str, list[Contribution]] = {}
    blockers: list[Issue] = []
    warnings: list[Issue] = []

    own = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    own_id = int(own["value"]) if own else None
    if own_id is None:
        blockers.append(Issue("no_own_entity", M_("the company's own entity is not set")))
    payroll_id = _payroll_entity_id(conn)

    docs = conn.execute(
        "SELECT d.id, d.document_type, d.document_date, d.currency, d.entity_id,"
        " d.supplier_or_customer, d.amount_incl_vat, d.structured_comm,"
        " d.addressee_entity_id, d.duplicate_of, d.document_number,"
        " orig.document_number AS duplicate_original_number,"
        " orig.not_invoice_or_assimilated AS duplicate_original_excluded"
        " FROM documents d"
        " LEFT JOIN documents orig ON orig.id = d.duplicate_of"
        " WHERE d.document_date >= ? AND d.document_date <= ?"
        " AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
        " AND d.document_type IN (?, ?, ?, ?) ORDER BY d.document_date, d.id",
        (start, end, *SALE_TYPES, *PURCHASE_TYPES),
    ).fetchall()

    payroll_docs: set[str] = set()
    if payroll_id is not None:
        payroll_docs = {
            r["document_id"]
            for r in conn.execute(
                "SELECT a.document_id FROM allocations a"
                " JOIN bank_transactions bt ON bt.id = a.bank_transaction_id"
                " WHERE bt.entity_id = ?",
                (payroll_id,),
            )
        }

    from komptine.documents import (
        _linked_document_ids,
        _manual_duplicate_marks,
        normalize_document_number,
        stale_duplicate_marks,
    )

    # A mark the duplicate rule no longer holds (the original redated, corrected or voided
    # since the scan): the copy is left out for nothing.
    stale = stale_duplicate_marks(conn, [d["id"] for d in docs if d["duplicate_of"]])
    # An automatic mark on an original since marked as not an invoice: the copy is a second
    # scan of that quote, or the invoice it announced. The scan keeps it; a human decides.
    manual_marks = None
    orphaned: set[str] = set()
    if any(d["duplicate_of"] and d["duplicate_original_excluded"] for d in docs):
        manual_marks = _manual_duplicate_marks(conn)
        orphaned = {
            d["id"]
            for d in docs
            if d["duplicate_of"]
            and d["duplicate_original_excluded"]
            and d["id"] not in stale
            and manual_marks.get(d["id"]) != d["duplicate_of"]
        }
    # Which of them, left out, would lower the VAT due (see below): a reverse-charged
    # purchase declares the VAT due on its own lines.
    reverse_charged: set[str] = set()
    if stale or orphaned:
        undecided = sorted({*stale, *orphaned})
        marks = ",".join("?" * len(undecided))
        reverse_charged = {
            r["document_id"]
            for r in conn.execute(
                "SELECT DISTINCT document_id FROM document_vat_lines"
                f" WHERE document_id IN ({marks})"
                f" AND vat_grid_code IN ({','.join('?' * len(_REVERSE_CHARGE_GRIDS))})",
                [*undecided, *_REVERSE_CHARGE_GRIDS],
            )
        }

    # Originals without a number, of the numbered sale copies: the scan preserves a
    # payment-linked one (its numbered twin is the same sale), not an unlinked one. The
    # payment proves one sale: copies of it that carry two numbers or more are two sales,
    # or one of them is wrong, and none of them is preserved.
    copy_numbers: dict[str, set[str]] = {}
    for d in docs:
        number = normalize_document_number(d["document_number"], d["id"])
        if (
            d["duplicate_of"]
            and d["document_type"] in SALE_TYPES
            and number
            and not normalize_document_number(d["duplicate_original_number"], d["duplicate_of"])
        ):
            copy_numbers.setdefault(d["duplicate_of"], set()).add(number)
    linked_originals = _linked_document_ids(conn, sorted(copy_numbers))

    counted = []
    for d in docs:
        if payroll_id is not None and (d["entity_id"] == payroll_id or d["id"] in payroll_docs):
            continue  # payroll VAT comes from the wage redistribution records
        if d["duplicate_of"]:
            issue = None
            if d["id"] in stale:
                issue = Issue(
                    "stale_duplicate",
                    M_(
                        "marked a duplicate of {original}, which no longer has its date, amount,"
                        " party or kind: run `komptine doc detect-dupes` again, or mark it by"
                        " hand if it is the same pièce",
                        original=d["duplicate_of"],
                    ),
                    d["id"],
                )
            elif d["id"] in orphaned:
                issue = Issue(
                    "stale_duplicate",
                    M_(
                        "marked a duplicate of {original}, which is marked as not an invoice"
                        " since: mark this one as not an invoice too if it is the same paper,"
                        " or clear its mark (`komptine doc clear-duplicate`) if it is an"
                        " invoice of its own",
                        original=d["duplicate_of"],
                    ),
                    d["id"],
                )
            if issue is not None:
                # Left out, a sale is output VAT undeclared, and so is a purchase credit
                # note (VAT due back in 63, or 61/62 on a reverse charge) and a
                # reverse-charged purchase (55-57, of which 59 may deduct less): each lowers
                # the VAT due, and blocks. A purchase left out is a deduction not taken,
                # which the next return can still take: it warns.
                lowers_due = d["addressee_entity_id"] == own_id and (
                    d["document_type"] in SALE_TYPES
                    or d["document_type"] in CREDIT_NOTE_TYPES
                    or d["id"] in reverse_charged
                )
                (blockers if lowers_due else warnings).append(issue)
            norm_doc = normalize_document_number(d["document_number"], d["id"])
            norm_orig = normalize_document_number(d["duplicate_original_number"], d["duplicate_of"])
            # Correcting a number can invalidate a copy's automatic mark: the copy's own
            # number against the original's, or against an original with none that no
            # payment holds (two unnumbered sales, one of them numbered since). A
            # deliberate, audited mark still wins.
            contradicted = bool(norm_doc) and norm_doc != norm_orig
            if (
                contradicted
                and not norm_orig
                and d["duplicate_of"] in linked_originals
                and len(copy_numbers[d["duplicate_of"]]) == 1
            ):
                contradicted = False  # a payment-linked original keeps its numbered twin
            if (
                contradicted
                and d["document_type"] in SALE_TYPES
                and d["addressee_entity_id"] == own_id
            ):
                if manual_marks is None:
                    manual_marks = _manual_duplicate_marks(conn)
                if manual_marks.get(d["id"]) != d["duplicate_of"]:
                    blockers.append(_number_conflict(d["id"], d["duplicate_of"]))
            if norm_doc and norm_orig and norm_doc != norm_orig:
                msg = M_(
                    "duplicate of {original} ({number} vs {original_number}): not counted",
                    original=d["duplicate_of"],
                    number=(d["document_number"] or "").strip(),
                    original_number=(d["duplicate_original_number"] or "").strip(),
                )
            else:
                msg = M_("duplicate of {original}: not counted", original=d["duplicate_of"])
            warnings.append(Issue("duplicate", msg, d["id"]))
            continue
        if d["addressee_entity_id"] is None:
            blockers.append(
                Issue("pending_addressee", M_("addressee unknown: is it the company's?"), d["id"])
            )
            continue
        if own_id is not None and d["addressee_entity_id"] != own_id:
            warnings.append(Issue("other_addressee", M_("addressed to another entity"), d["id"]))
            continue
        counted.append(d)

    # A blocker prevents export and new year closes. It must not remove a live
    # sale from the books when recomputing a previously closed year's grids.
    blockers.extend(_sale_duplicate_issues(counted))

    booking_doc_ids = [
        d["id"]
        for d in counted
        if d["document_type"] in PURCHASE_TYPES or d["document_type"] in CREDIT_NOTE_TYPES
    ]
    booked, charge_booked, ambiguous_splits = _bookings(
        conn, booking_doc_ids, legacy_credit_notes=legacy_credit_notes
    )
    switched_on = _switched_on_at(conn)
    lines_by_doc: dict[str, list] = {}
    if counted:
        marks = ",".join("?" * len(counted))
        for line in conn.execute(
            "SELECT id, document_id, vat_rate, base_amount, vat_amount, vat_grid_code,"
            " CAST(created_at AS TEXT) AS written_at"
            f" FROM document_vat_lines WHERE document_id IN ({marks}) ORDER BY id",
            [d["id"] for d in counted],
        ):
            lines_by_doc.setdefault(line["document_id"], []).append(line)

    for d in counted:
        doc_id = d["id"]
        doc_type = d["document_type"]
        is_credit = doc_type in CREDIT_NOTE_TYPES
        placed: list[Contribution] = []

        def add(grid, amount, source, source_id, _placed=placed, **extra) -> None:
            amount = _cents(amount)
            if amount:
                _placed.append(Contribution(grid, amount, source, source_id, **extra))

        fx, fx_problem = _eur_rate(conn, d["currency"] or "EUR", d["document_date"])
        if fx is None:
            blockers.append(Issue("fx", fx_problem or M_("no exchange rate"), doc_id))
            continue
        lines = lines_by_doc.get(doc_id, [])
        if not lines:
            blockers.append(Issue("no_vat_lines", M_("no VAT lines"), doc_id))
            continue
        booking = None
        charge_booking = None
        if doc_type in PURCHASE_TYPES:
            booking = booked.get(doc_id)
            charge_booking = charge_booked.get(doc_id)
            if booking is None or charge_booking is None:
                rule_bk = _rule_booking(conn, d["entity_id"], on_date=d["document_date"])
                booking = booking or rule_bk
                charge_booking = charge_booking or rule_bk
        has_positive_line = any(
            Decimal(str(ln["base_amount"])) > _ZERO or Decimal(str(ln["vat_amount"])) > _ZERO
            for ln in lines
        )
        net_total = sum(
            (Decimal(str(ln["base_amount"])) + Decimal(str(ln["vat_amount"])) for ln in lines),
            _ZERO,
        )
        mixed_positive_credit = (
            is_credit and has_positive_line and net_total > _ZERO and not legacy_credit_notes
        )
        blocked = False
        reverse_charged = False
        if mixed_positive_credit and doc_id in ambiguous_splits:
            blockers.append(
                Issue(
                    "ambiguous_split_booking",
                    M_(
                        "this credit note mixes credited and charged lines on a split booking"
                        " whose lines are all on the same side: book the charged leg on the"
                        " opposite side or net onto one account"
                    ),
                    doc_id,
                )
            )
            blocked = True
            continue
        for line in lines:
            grid = line["vat_grid_code"]
            line_id = line["id"]
            if grid is None:
                blockers.append(
                    Issue("null_grid", M_("VAT line {line} has no grid", line=line_id), doc_id)
                )
                blocked = True
                continue
            if grid in NON_VAT_GRIDS:
                continue
            base = _cents(Decimal(str(line["base_amount"])) * fx)
            vat = _cents(Decimal(str(line["vat_amount"])) * fx)
            line_is_credit = is_credit
            if (base < _ZERO and vat > _ZERO) or (base > _ZERO and vat < _ZERO):
                blockers.append(
                    Issue(
                        "mixed_sign_line",
                        M_("VAT line {line} has opposite signs on base and VAT", line=line_id),
                        doc_id,
                    )
                )
                blocked = True
                continue
            if base < _ZERO or vat < _ZERO:
                if not is_credit:
                    blockers.append(
                        Issue(
                            "negative_line",
                            M_(
                                "VAT line {line} is negative: record it as a credit note",
                                line=line_id,
                            ),
                            doc_id,
                        )
                    )
                    blocked = True
                    continue
                if not mixed_positive_credit:
                    blockers.append(
                        Issue(
                            "negative_line",
                            M_(
                                "VAT line {line} is negative on a credit note without a positive"
                                " net credit",
                                line=line_id,
                            ),
                            doc_id,
                        )
                    )
                    blocked = True
                    continue
                # A genuinely mixed credit note (positive net credit netting a charge against
                # what it credits) carries the charge as a negative subtotal: place it as
                # positive amounts in the non-credit direction (SPF notice: charges go to the
                # purchase/sale grids, not 85/63 or 49/64).
                base, vat = -base, -vat
                line_is_credit = False
            src = {
                "line_id": line_id,
                "line_rate": Decimal(str(line["vat_rate"])),
                "line_base": Decimal(str(line["base_amount"])),
                "line_vat": Decimal(str(line["vat_amount"])),
                "line_grid": grid,
            }
            if doc_type in SALE_TYPES:
                if _forced_to_46(line, switched_on):
                    blockers.append(_unconfirmed_46(line, switched_on, doc_id))
                    blocked = True
                    continue
                if not _place_sale(add, blockers, d, line, grid, base, vat, line_is_credit, src):
                    blocked = True
                continue
            line_booking = charge_booking if (is_credit and not line_is_credit) else booking
            if line_booking is None or line_booking.rate is None:
                if vat or grid in _REVERSE_CHARGE_GRIDS:
                    blockers.append(
                        Issue(
                            "no_rate",
                            M_(
                                "its booking does not say what was bought (a class 2 or 6"
                                " account) and its counterparty has no rule that does: the"
                                " deductible share of its VAT is unknown"
                            ),
                            doc_id,
                        )
                    )
                    blocked = True
                    continue
                line_booking = _Booking(rate=Decimal("1"), account=None)  # no VAT to share
            reverse_charged = reverse_charged or grid in _REVERSE_CHARGE_GRIDS
            _place_purchase(add, d, grid, base, vat, line_is_credit, line_booking, src)
        if reverse_charged:
            warnings.append(
                Issue(
                    "reverse_charge_rate",
                    M_(
                        "reverse charge: {product} declares the VAT due at 21 % (its line is"
                        " stored"
                        " at 0 %). If the operation is taxed at 6 % or 12 %, stop: {product}"
                        " cannot"
                        " prepare this return, tell the human",
                        product=display_name(),
                    ),
                    doc_id,
                )
            )
        if not blocked:
            by_doc[doc_id] = placed

    return _Documents(
        contributions=by_doc,
        dates={d["id"]: d["document_date"] for d in counted},
        types={d["id"]: d["document_type"] for d in counted},
        blockers=blockers,
        warnings=warnings,
        counted=counted,
        selected={d["id"]: d["document_type"] for d in docs},
    )


def _period_sources(conn: Connection, year: int, quarter: int) -> list[Contribution]:
    """Payroll VAT (on the date of its entry) and the regularisations of a quarter."""
    start, end = _quarter_dates(year, quarter)
    result = []
    for w in conn.execute(
        "SELECT wrv.id, wrv.vat_grid_code, wrv.base_amount, wrv.vat_amount"
        " FROM wage_redistribution_vat wrv"
        " JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id"
        " JOIN journal_entries je ON je.id = wr.entry_id"
        " WHERE je.entry_date >= ? AND je.entry_date <= ?",
        (start, end),
    ):
        for grid, amount in ((w["vat_grid_code"], w["base_amount"]), ("59", w["vat_amount"])):
            value = _cents(Decimal(amount))
            if value:
                result.append(Contribution(grid, value, "wage_vat", str(w["id"])))
    for reg in regularisations(conn, year, quarter):
        result.append(
            Contribution(reg.grid, reg.amount, "regularisation", str(reg.id), note=reg.basis)
        )
    return result


def _origin(c: Contribution) -> str:
    """The credit note behind a negative base: its document, or another source by name."""
    if c.source in ("document", "carried"):
        return c.source_id
    return f"{c.source}:{c.source_id}"


def _carry_out(
    contributions: list[Contribution], warnings: list[Issue], dates: dict[str, str]
) -> list[Contribution]:
    """What the base grids cannot absorb, as a ``carried_out`` contribution per credit note.

    A base grid is never negative (notice n° 163): when the credit notes received — the
    quarter's and those carried in — exceed the grid's purchases, the grid is 0 and the
    rest is deducted from the next returns. The rest is attributed to the credit notes it
    comes from, the oldest absorbed first (those carried in, then by date), so that the
    grid's detail adds up to the grid, and the next return can follow each credit note: a
    void or a reduction cancels or reduces its carry.
    """
    result = []
    for grid in (*_NATURE_GRIDS, *_REVERSE_CHARGE_GRIDS):
        mine = [c for c in contributions if c.grid == grid]
        total = sum((c.amount for c in mine), _ZERO)
        if total >= _ZERO:
            continue
        room = sum((c.amount for c in mine if c.amount > _ZERO), _ZERO)
        left: dict[str, Decimal] = {}
        notes = sorted(
            (c for c in mine if c.amount < _ZERO),
            key=lambda c: (
                c.source != "carried",
                dates.get(c.source_id, ""),
                c.source_id,
                c.line_id or 0,
            ),
        )
        for c in notes:
            absorbed = min(room, -c.amount)
            room -= absorbed
            if -c.amount - absorbed:
                origin = _origin(c)
                left[origin] = left.get(origin, _ZERO) - c.amount - absorbed
        result += [
            Contribution(grid, amount, "carried_out", origin, note="carried to the next return")
            for origin, amount in left.items()
        ]
        warnings.append(
            Issue(
                "credit_notes_exceed_purchases",
                M_(
                    "credit notes received exceed the quarter's grid {grid} by {excess}: the"
                    " grid is 0 and the rest is deducted from the next returns (notice n° 163)",
                    grid=grid,
                    excess=-total,
                ),
            )
        )
    return result


def _totals(
    contributions: list[Contribution], warnings: list[Issue], dates: dict[str, str]
) -> tuple[dict[str, Decimal], dict[str, Decimal], list[Contribution]]:
    """The grids, what they carry on (:func:`_carry_out`), and 71 or 72.

    Returns ``(grids, unabsorbed per grid, the carried_out contributions)``: the caller
    adds those to its contributions, which then add up to every grid by construction.
    """
    carried_out = _carry_out(contributions, warnings, dates)
    grids = {g: _ZERO for g in INTERVAT_GRIDS}
    for c in (*contributions, *carried_out):
        grids[c.grid] += c.amount
    unabsorbed: dict[str, Decimal] = {}
    for c in carried_out:
        unabsorbed[c.grid] = unabsorbed.get(c.grid, _ZERO) + c.amount
    due, deductible = _sides(grids)
    if due >= deductible:
        grids["71"] = due - deductible
    else:
        grids["72"] = deductible - due
    return grids, unabsorbed, carried_out


def _sides(grids: dict[str, Decimal]) -> tuple[Decimal, Decimal]:
    """(tax due, tax deductible) of a set of grids — the two sides of 71 / 72."""
    due = sum((grids.get(g, _ZERO) for g in ("54", "55", "56", "57", "61", "63")), _ZERO)
    deductible = sum((grids.get(g, _ZERO) for g in ("59", "62", "64")), _ZERO)
    return due, deductible


#: Intervat's plausibility checks: a VAT grid is at most 21 % of the bases it comes from.
_PLAUSIBILITY = (
    ("55", ("86", "88")),
    ("56", ("87",)),
    ("59", ("81", "82", "83")),
    ("63", ("85",)),
    ("64", ("49",)),
)


def _plausibility_warnings(grids: dict[str, Decimal]) -> list[Issue]:
    """What Intervat questions in a return, said before the upload rather than after."""
    warnings = []
    for vat_grid, base_grids in _PLAUSIBILITY:
        cap = _cents(sum((grids[g] for g in base_grids), _ZERO) * Decimal("0.21"))
        if grids[vat_grid] > cap:
            warnings.append(
                Issue(
                    "intervat_check",
                    M_(
                        "grid {grid} ({amount}) is more than 21 % of grid"
                        " {base_grids} (at most {cap}): Intervat will ask why,"
                        " check the documents behind it",
                        grid=vat_grid,
                        amount=grids[vat_grid],
                        base_grids=" + ".join(base_grids),
                        cap=cap,
                    ),
                )
            )
    if grids["44"] or grids["46"] or grids["48"]:
        warnings.append(
            Issue(
                "intra_listing_due",
                M_(
                    "grid 44, 46 or 48 is filled: the quarter's intra-Community listing is due"
                    " by the same date (`komptine vat intra-listing`)"
                ),
            )
        )
    return warnings


# ---------------------------------------------------------------------------
# The return to file: what earlier filings left over, and the filing record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Filing:
    """A quarter filed from komptine: what was declared, when, under which reference."""

    id: int
    year: int
    quarter: int
    filed_on: str
    reference: str | None
    restitution: bool
    client_listing_nihil: bool
    xml_sha256: str
    recorded_by: str
    grids: dict[str, Decimal]
    unabsorbed: dict[str, Decimal]


@dataclass
class PreparedReturn:
    """The return to file for a quarter, or the one filed.

    ``placed`` makes up the grids. ``natural`` is what each document contributes in its
    own right; it is recorded at filing so that a later change of the document becomes a
    regularisation, never a change of the filed return.
    """

    year: int
    quarter: int
    grids: dict[str, Decimal]
    placed: list[Contribution] = field(default_factory=list)
    natural: list[Contribution] = field(default_factory=list)
    blockers: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    late_documents: list[str] = field(default_factory=list)
    corrections: dict[str, Decimal] = field(default_factory=dict)
    carried_in: dict[str, Decimal] = field(default_factory=dict)
    unabsorbed: dict[str, Decimal] = field(default_factory=dict)
    due_date: str = ""
    filing: Filing | None = None


def due_date(year: int, quarter: int) -> str:
    """The 25th of the month after the quarter: filing and payment (quarterly filers)."""
    if quarter == 4:
        return f"{year + 1}-01-25"
    return f"{year}-{quarter * 3 + 1:02d}-25"


def overdue_since(year: int, quarter: int, today: datetime.date) -> str | None:
    """The quarter's due date once ``today`` is past it (:func:`due_date`), else None."""
    deadline = due_date(year, quarter)
    return deadline if deadline < today.isoformat() else None


def _filing_row_to_filing(conn: Connection, row) -> Filing:
    from komptine.vat import parse_submission_grids

    sub = conn.execute(
        "SELECT grid_data FROM vat_submissions WHERE id = ?", (row["submission_id"],)
    ).fetchone()
    filed = {k: Decimal(v) for k, v in parse_submission_grids(sub["grid_data"]).items()}
    return Filing(
        id=row["id"],
        year=row["year"],
        quarter=row["period"],
        filed_on=row["filed_on"],
        reference=row["intervat_reference"],
        restitution=bool(row["restitution"]),
        client_listing_nihil=bool(row["client_listing_nihil"]),
        xml_sha256=row["xml_sha256"],
        recorded_by=row["recorded_by"],
        grids={g: filed.get(g, _ZERO) for g in INTERVAT_GRIDS},
        unabsorbed={k: Decimal(v) for k, v in json.loads(row["unabsorbed"] or "{}").items()},
    )


def filing_of(conn: Connection, year: int, quarter: int) -> Filing | None:
    """The filing komptine recorded for the quarter, if any."""
    row = conn.execute(
        "SELECT * FROM vat_filings WHERE period_type = 'quarter' AND year = ? AND period = ?",
        (year, quarter),
    ).fetchone()
    return None if row is None else _filing_row_to_filing(conn, row)


def _covered_quarters(mode: FilingMode, year: int, quarter: int) -> list[tuple[int, int]]:
    """The quarters komptine prepares, from the start up to (excluded) ``year``-``quarter``.

    The end year is checked first: the loop runs once per quarter from the start.
    """
    check_vat_year(year)
    quarters = []
    y, q = mode.start
    while (y, q) < (year, quarter):
        quarters.append((y, q))
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)
    return quarters


def _declared(
    conn: Connection, before: tuple[int, int]
) -> tuple[dict[str, dict[str, Decimal]], dict[str, tuple[int, int]]]:
    """What each document was declared to contribute, in its own right, by earlier filings,
    plus the earliest ``(year, quarter)`` in which each document was first declared."""
    declared: dict[str, dict[str, Decimal]] = {}
    first_quarter: dict[str, tuple[int, int]] = {}
    for r in conn.execute(
        "SELECT l.source_id, l.grid, l.amount, f.year, f.period FROM vat_filing_lines l"
        " JOIN vat_filings f ON f.id = l.filing_id"
        " WHERE l.kind = 'natural' AND l.source = 'document'"
        " AND (f.year * 10 + f.period) < ?",
        (before[0] * 10 + before[1],),
    ):
        doc_id = r["source_id"]
        per_doc = declared.setdefault(doc_id, {})
        per_doc[r["grid"]] = per_doc.get(r["grid"], _ZERO) + Decimal(r["amount"])
        q = (int(r["year"]), int(r["period"]))
        if doc_id not in first_quarter or q < first_quarter[doc_id]:
            first_quarter[doc_id] = q
    return declared, first_quarter


def _strip_lapsed_purchase_contributions(
    contributions: list[Contribution],
) -> tuple[list[Contribution], bool]:
    """Drop time-barred purchase-component contributions (negative subtotals on a purchase
    credit note hitting 81/82/83 or 59), keeping credit-side lines (85/63) and reverse-charge
    tax due (55/56)."""
    kept: list[Contribution] = []
    dropped = False
    for c in contributions:
        is_purchase_component = (c.line_base is not None and c.line_base < _ZERO) or (
            c.line_vat is not None and c.line_vat < _ZERO
        )
        if is_purchase_component and c.grid in (*_NATURE_GRIDS, "59"):
            dropped = True
            continue
        kept.append(c)
    return kept, dropped


def prepare_return(
    conn: Connection, year: int, quarter: int, *, _legacy_credit_notes: bool = False
) -> PreparedReturn:
    """The return to file for ``year``-Q``quarter`` — or, once filed, the filed one.

    On top of the quarter's own documents it declares what the filings before it left
    over (SPF: since 2025 an error is corrected in the next return):

    * a document dated in a filed quarter but never declared: a purchase or a credit
      note is declared normally (a deduction is exercised once the invoice is held); a
      sale's VAT goes to 61 (an under-declaration found by the declarant);
    * a document declared before whose figures changed, or that was voided: the
      difference of tax goes to 61 (for the State) or 62 (for the company);
    * credit notes received that the previous filing's grids could not absorb, each
      followed to its document: voided or reduced since, its carry is cancelled or
      reduced.

    A document that places nothing (only lines outside VAT, or zero amounts) has
    nothing to declare: it is late only once it places something. Documents of an
    earlier quarter that is not filed yet belong to that quarter, which must be filed
    first (a blocker).
    """
    check_vat_period(year, quarter, "quarter")
    mode = filing_mode(conn)
    if mode is None or not mode.covers(year, quarter, "quarter"):
        raise ValidationError(f"{display_name()} does not prepare the return of {year}-Q{quarter}")
    deadline = due_date(year, quarter)
    filed = filing_of(conn, year, quarter)
    if filed is not None:
        lines = [
            _contribution_from_row(r)
            for r in conn.execute(
                "SELECT * FROM vat_filing_lines WHERE filing_id = ? AND kind = 'placed'"
                " ORDER BY rowid",
                (filed.id,),
            )
        ]
        return PreparedReturn(
            year=year,
            quarter=quarter,
            grids=dict(filed.grids),
            placed=lines,
            unabsorbed=dict(filed.unabsorbed),
            due_date=deadline,
            filing=filed,
        )

    earlier = _covered_quarters(mode, year, quarter)
    filed_quarters = {q for q in earlier if filing_of(conn, *q) is not None}
    blockers: list[Issue] = [
        Issue(
            "earlier_quarter_open",
            M_("{quarter} is not filed yet: file it first", quarter=f"{y}-Q{q}"),
        )
        for (y, q) in earlier
        if (y, q) not in filed_quarters
    ]

    first_start = _quarter_dates(*mode.start)[0]
    start, end = _quarter_dates(year, quarter)
    docs = _documents(conn, first_start, end, legacy_credit_notes=_legacy_credit_notes)
    declared, first_declared = _declared(conn, (year, quarter))

    def relevant(day: str) -> bool:
        return _quarter_of(day) == (year, quarter) or _quarter_of(day) in filed_quarters

    def concerns_this_return(issue: Issue) -> bool:
        if issue.document_id is None:
            return True
        return issue.document_id in declared or relevant(_date_of(conn, issue.document_id))

    blockers += [b for b in docs.blockers if concerns_this_return(b)]
    warnings = [w for w in docs.warnings if concerns_this_return(w)]

    placed: list[Contribution] = []
    natural: list[Contribution] = []
    late: list[str] = []
    corrections: dict[str, Decimal] = {}
    #: What changed, per grid, in each document declared before (now − declared).
    changes: dict[str, dict[str, Decimal]] = {}

    for doc_id in sorted(set(docs.contributions) | set(declared)):
        now = docs.contributions.get(doc_id, [])
        day = docs.dates.get(doc_id)
        if doc_id in declared:
            if day is not None and doc_id not in docs.contributions:
                continue  # blocked now: its blocker says why, nothing is corrected blindly
            # If a mixed purchase credit note was first declared AFTER its art. 4 AR n° 3
            # deduction deadline had already passed, its lapsed purchase component was
            # excluded on first declaration and must stay excluded in later returns (never
            # reappearing as a grid-62 correction).
            if (
                day is not None
                and docs.types.get(doc_id) == "credit_note_purchase_reversal"
                and (first_q := first_declared.get(doc_id)) is not None
                and _deduction_lapsed(day, _quarter_dates(*first_q)[1])
            ):
                now, _ = _strip_lapsed_purchase_contributions(now)
            delta = _grid_sums(now)
            for grid, amount in declared[doc_id].items():
                delta[grid] = delta.get(grid, _ZERO) - amount
            delta = {g: a for g, a in delta.items() if a}
            if not delta:
                continue
            changes[doc_id] = delta
            natural += [Contribution(g, a, "document", doc_id) for g, a in delta.items()]
            due, deductible = _sides(delta)
            effect = due - deductible
            if effect:
                corrections[doc_id] = effect
                grid = "61" if effect > 0 else "62"
                placed.append(
                    Contribution(grid, abs(effect), "correction", doc_id, note="declared before")
                )
                warnings.append(
                    Issue(
                        "correction",
                        M_(
                            "declared in an earlier return with other figures: {amount} in {grid}",
                            amount=abs(effect),
                            grid=grid,
                        ),
                        doc_id,
                    )
                )
            continue
        if not now:
            continue  # places nothing: nothing to declare, so nothing late either
        if day is None or not relevant(day):
            continue  # a document of an earlier quarter not filed yet
        if _quarter_of(day) == (year, quarter):
            natural += now
            placed += now
            continue
        if docs.types[doc_id] == "sale_invoice":
            # A sale left out of a filed return is declared whole in the next one: its
            # base in its turnover grid, its VAT in 54 (SPF notice n° 100, 136, 144, 210;
            # AR n° 1 art. 17 §4). Grid 61 is for a correction of the tax alone
            # (n° 226-227): the VAT there and the base nowhere left the turnover of the
            # returns short of the sales.
            late.append(doc_id)
            natural += now
            placed += now
            warnings.append(
                Issue(
                    "late_sale",
                    M_(
                        "a sale of {day} missing from the filed return: it is declared in"
                        " this one, base and VAT; late-payment interest may be due"
                        " (art. 91 CTVA)",
                        day=day,
                    ),
                    doc_id,
                )
            )
            continue
        if docs.types[doc_id] == "purchase_invoice" and _deduction_lapsed(day, end):
            # Not a blocker: nothing could ever resolve it. The VAT is lost, not declared.
            # A credit note received is never left out: its VAT (63) is given back, which
            # no deduction time limit cancels.
            warnings.append(
                Issue(
                    "deduction_lapsed",
                    M_(
                        "dated {day}: the time limit to deduct its VAT has passed (art. 4 AR n° 3),"
                        " it is left out of the return",
                        day=day,
                    ),
                    doc_id,
                )
            )
            continue
        if docs.types[doc_id] == "credit_note_purchase_reversal" and _deduction_lapsed(day, end):
            # Credit-side lines (85 / 63) are VAT to give back and are never time-barred,
            # but any purchase component netted inside the credit note (negative subtotal)
            # is governed independently by the art. 4 AR n° 3 deduction deadline: drop
            # ordinary purchase lines (81/82/83 + 59) and reverse-charge 59 while keeping
            # any credit-side lines (85/63) and reverse-charge VAT due (55/56).
            kept_now, dropped_lapsed = _strip_lapsed_purchase_contributions(now)
            if dropped_lapsed:
                warnings.append(
                    Issue(
                        "deduction_lapsed",
                        M_(
                            "dated {day}: the time limit to deduct its VAT has passed"
                            " (art. 4 AR n° 3), it is left out of the return",
                            day=day,
                        ),
                        doc_id,
                    )
                )
                now = kept_now
                if not now:
                    continue
        late.append(doc_id)
        natural += now
        placed += now
        warnings.append(
            Issue(
                "late_document",
                M_("dated {day}, in a filed quarter: declared now", day=day),
                doc_id,
            )
        )

    for doc_id in late:
        if any(c.grid in ("44", "46", "48") for c in docs.contributions[doc_id]):
            y, q = _quarter_of(docs.dates[doc_id])
            warnings.append(
                Issue(
                    "intra_listing_correction",
                    M_(
                        "an intra-Community supply of {quarter}: correct that quarter's listing in"
                        " Intervat too (a correcting period), {product} does not prepare"
                        " corrections",
                        quarter=f"{y}-Q{q}",
                        product=display_name(),
                    ),
                    doc_id,
                )
            )
    warnings += _intra_listing_changes(conn, docs, declared, (year, quarter))

    previous = [q for q in earlier if q in filed_quarters]
    previous_filing = filing_of(conn, *previous[-1]) if previous else None
    carried_in: dict[str, Decimal] = {}
    for grid, origin, amount in _carried_from(conn, previous_filing):
        # A credit note voided or reduced since it was declared takes its carry with it;
        # one that grew does not add to it (a base declared is never declared again).
        reduced = max(_ZERO, changes.get(origin, {}).get(grid, _ZERO))
        keep = max(_ZERO, amount - reduced)
        if keep < amount:
            warnings.append(
                Issue(
                    "carried_credit_note_changed",
                    M_(
                        "a credit note carried into grid {grid} was voided or reduced since it"
                        " was declared: {amount} of the carry is no longer deducted",
                        grid=grid,
                        amount=amount - keep,
                    ),
                    origin if origin in declared else None,
                )
            )
        if keep:
            placed.append(
                Contribution(grid, -keep, "carried", origin or grid, note="credit notes carried")
            )
            carried_in[grid] = carried_in.get(grid, _ZERO) + keep

    sources = _period_sources(conn, year, quarter)
    placed += sources
    quarter_docs = [d for d in docs.counted if _quarter_of(d["document_date"]) == (year, quarter)]
    _warn_links_out_of_quarter(conn, quarter_docs, year, quarter, warnings)
    # Every purchase this return declares something of: its own quarter's, a late one of a
    # filed quarter, a correction of one declared before (the filed quarters keep theirs).
    # A correction's document is read by its id: dated since before the first quarter
    # komptine prepares, it is out of the documents read above, and its link still counts.
    declares = {d["id"] for d in quarter_docs} | set(late) | set(changes)
    declared_docs = [d for d in docs.counted if d["id"] in declares]
    elsewhere = sorted(declares - {d["id"] for d in declared_docs})
    if elsewhere:
        marks = ",".join("?" * len(elsewhere))
        declared_docs += conn.execute(
            "SELECT id, document_type, document_date FROM documents"
            f" WHERE id IN ({marks}) AND is_void = 0 AND not_invoice_or_assimilated = 0",
            elsewhere,
        ).fetchall()
    _block_links_read_at_another_rate(conn, declared_docs, blockers)
    _flag_implied_vat(conn, start, end, blockers, warnings)
    if quarter == 4:
        _client_listing_issues(conn, mode, year, blockers, warnings)
    grids, unabsorbed, carried_out = _totals(placed, warnings, docs.dates)
    placed += carried_out
    warnings += _plausibility_warnings(grids)
    return PreparedReturn(
        year=year,
        quarter=quarter,
        grids=grids,
        placed=placed,
        natural=natural,
        blockers=blockers,
        warnings=warnings,
        late_documents=late,
        corrections=corrections,
        carried_in=carried_in,
        unabsorbed=unabsorbed,
        due_date=deadline,
    )


_INTRA_GRIDS = ("44", "46", "48")


def _intra_homes(conn: Connection) -> dict[str, tuple[int, int]]:
    """The quarter whose filed return placed each document's 44/46/48 base.

    That return's listing holds the document's intra-Community supply, whatever the
    document's date becomes. A sale left out of a filed return places its base in the
    return that declares it, which is then its quarter here. A correction never places
    a base again and gives a document no quarter.
    """
    homes: dict[str, tuple[int, int]] = {}
    for r in conn.execute(
        "SELECT l.source_id, f.year, f.period FROM vat_filing_lines l"
        " JOIN vat_filings f ON f.id = l.filing_id"
        " WHERE l.kind = 'placed' AND l.source = 'document' AND l.grid IN ('44', '46', '48')"
        " ORDER BY f.year, f.period"
    ):
        homes.setdefault(r["source_id"], (r["year"], r["period"]))
    return homes


def _intra_listing_changes(
    conn: Connection,
    docs: _Documents,
    declared: dict[str, dict[str, Decimal]],
    quarter: tuple[int, int],
) -> list[Issue]:
    """Declared intra-Community supplies (44, 46, 48) changed, voided or re-dated since.

    They carry no VAT, so no 61/62 shows the change: the listing filed with the return
    that declared them needs a correction in Intervat, which komptine does not prepare. Each
    is followed by its id, whatever its date: one re-dated into ``quarter``, the quarter to
    file, is declared already, so its listing does not list it again
    (``vat_listings.intra_listing``).
    """
    blocked = {b.document_id for b in docs.blockers if b.document_id}
    homes = _intra_homes(conn)
    changed, moved = [], []
    for doc_id in sorted(declared):
        if doc_id in blocked:
            continue  # its blocker says why: nothing is compared blindly
        before = {g: a for g, a in declared[doc_id].items() if g in _INTRA_GRIDS and a}
        now = _grid_sums(docs.contributions.get(doc_id, []))
        after = {g: a for g, a in now.items() if g in _INTRA_GRIDS and a}
        if before != after:
            changed.append(doc_id)
        elif (
            after
            and doc_id in homes
            and homes[doc_id] != quarter
            and _quarter_of(docs.dates[doc_id]) == quarter
        ):
            moved.append(doc_id)
    if not changed and not moved:
        return []
    marks = ",".join("?" * len(changed + moved))
    dates = {
        r["id"]: r["document_date"]
        for r in conn.execute(
            f"SELECT id, document_date FROM documents WHERE id IN ({marks})", changed + moved
        )
    }
    issues = []
    for doc_id in changed:
        home = _quarter_label(homes.get(doc_id) or _quarter_of(dates[doc_id]))
        issues.append(
            Issue(
                "intra_listing_correction",
                M_(
                    "an intra-Community supply of {home} declared with figures it no longer has"
                    " (changed or voided since): correct that quarter's listing in Intervat (a"
                    " correcting period), {product} does not prepare corrections",
                    home=home,
                    product=display_name(),
                ),
                doc_id,
            )
        )
    for doc_id in moved:
        home = _quarter_label(homes[doc_id])
        issues.append(
            Issue(
                "intra_listing_correction",
                M_(
                    "an intra-Community supply declared by the {home} return and listing, now"
                    " dated {date}: it is not declared nor listed again in"
                    " {quarter}; correct the {home} listing in Intervat (a"
                    " correcting period), {product} does not prepare corrections",
                    home=home,
                    date=dates[doc_id],
                    quarter=_quarter_label(quarter),
                    product=display_name(),
                ),
                doc_id,
            )
        )
    return issues


def _carried_from(conn: Connection, filing: Filing | None) -> list[tuple[str, str, Decimal]]:
    """``(grid, credit note, amount)`` a filing carried on to the next return.

    The credit note is its document id (or ``source:id`` for another source); a filing
    recorded before the carry was kept per credit note carries per grid only (``""``).
    """
    if filing is None:
        return []
    rows = conn.execute(
        "SELECT grid, source_id, amount FROM vat_filing_lines WHERE filing_id = ?"
        " AND kind = 'placed' AND source = 'carried_out' ORDER BY rowid",
        (filing.id,),
    ).fetchall()
    if rows:
        return [(r["grid"], r["source_id"], Decimal(r["amount"])) for r in rows]
    return [(grid, "", amount) for grid, amount in filing.unabsorbed.items()]


def _client_listing_issues(
    conn: Connection, mode: FilingMode, year: int, blockers: list[Issue], warnings: list[Issue]
) -> None:
    """The last return of the year says whether the client listing is nil: never a guess.

    A blocker in the sales komptine holds blocks the return (« nil » could be false). When
    komptine's returns cover the year from a later quarter only (the listing's
    ``before_komptine``), komptine holds only part of the year's sales: the human says, at
    export, whether the listing is nil — the listing's own file waits for those sales
    (``vat_listings.LISTING_INCOMPLETE``), the return does not.
    """
    from komptine.vat_listings import client_listing

    listing = client_listing(conn, year)
    found = listing.content_blockers
    if found:
        blockers.append(
            Issue(
                "client_listing",
                M_(
                    "the {year} client listing has {count} blocker(s): the last"
                    " return of the year says whether the listing is nil, resolve them first"
                    " (`komptine vat client-listing --year {year}`)",
                    year=year,
                    count=len(found),
                ),
            )
        )
    elif not listing.clients and listing.before_komptine is not None:
        warnings.append(
            Issue(
                "client_listing_nihil",
                M_(
                    "{product} holds the {year} sales from {start} only: say at"
                    " export"
                    " whether the year's client listing is nil, counting the sales before"
                    " (`vat export-xml --client-listing-nihil yes|no`)",
                    product=display_name(),
                    year=year,
                    start=mode.start_label,
                ),
            )
        )


def _grid_sums(contributions: list[Contribution]) -> dict[str, Decimal]:
    sums: dict[str, Decimal] = {}
    for c in contributions:
        sums[c.grid] = sums.get(c.grid, _ZERO) + c.amount
    return sums


def _date_of(conn: Connection, document_id: str) -> str:
    row = conn.execute(
        "SELECT document_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    return row["document_date"]


def _deduction_lapsed(document_date: str, period_end: str) -> bool:
    from komptine.vat import deduction_deadline

    return period_end > deduction_deadline(int(document_date[:4]))


def prepared_grids(
    conn: Connection,
    year: int,
    quarter: int,
    *,
    for_year_close: bool = False,
    legacy_credit_notes: bool = False,
) -> dict[str, Decimal]:
    """The grids of a covered quarter: the filed ones, else the return to file."""
    # Older snapshots excluded credit notes blocked by a negative VAT subtotal.
    # Filing a return today still uses the current rules and the original lines.
    prepared = prepare_return(conn, year, quarter, _legacy_credit_notes=legacy_credit_notes)
    if for_year_close:
        # A preview can keep both live amounts for review and historical comparison.
        # A new snapshot cannot settle which of the sales belongs in the books.
        for issue in prepared.blockers:
            if issue.code in _SALE_DUPLICATE_BLOCKERS:
                raise KomptineError(
                    f"Year {year} cannot be closed — {year}-Q{quarter}, "
                    f"document {issue.document_id}: {issue.message}"
                )
    return prepared.grids


#: The grids as the periodic return names them (SPF form 625), for the dashboard.
GRID_NAMES = {
    "00": M_(
        "Transactions subject to a special scheme",
        fr="Opérations soumises à un régime particulier",
    ),
    "01": M_("Transactions at 6 %", fr="Opérations à 6 %"),
    "02": M_("Transactions at 12 %", fr="Opérations à 12 %"),
    "03": M_("Transactions at 21 %", fr="Opérations à 21 %"),
    "44": M_(
        "Services to taxable persons of other member states",
        fr="Services à des assujettis d'autres États membres",
    ),
    "45": M_(
        "Transactions with VAT due by the co-contractor",
        fr="Opérations avec TVA due par le cocontractant",
    ),
    "46": M_("Exempt intra-Community supplies", fr="Livraisons intracommunautaires exemptées"),
    "47": M_(
        "Other exempt transactions and transactions abroad",
        fr="Autres opérations exemptées et opérations à l'étranger",
    ),
    "48": M_(
        "Credit notes on the transactions of grids 44 and 46",
        fr="Notes de crédit sur les opérations des grilles 44 et 46",
    ),
    "49": M_(
        "Credit notes on the other transactions", fr="Notes de crédit sur les autres opérations"
    ),
    "54": M_(
        "VAT on the transactions of grids 01, 02 and 03",
        fr="TVA sur les opérations des grilles 01, 02 et 03",
    ),
    "55": M_(
        "VAT on the transactions of grids 86 and 88",
        fr="TVA sur les opérations des grilles 86 et 88",
    ),
    "56": M_("VAT on the transactions of grid 87", fr="TVA sur les opérations de la grille 87"),
    "57": M_(
        "VAT on imports with deferred collection",
        fr="TVA sur les importations avec report de perception",
    ),
    "59": M_("Deductible VAT", fr="TVA déductible"),
    "61": M_("Regularisations in favour of the State", fr="Régularisations en faveur de l'État"),
    "62": M_(
        "Regularisations in favour of the declarant", fr="Régularisations en faveur du déclarant"
    ),
    "63": M_(
        "VAT to repay on credit notes received",
        fr="TVA à reverser sur les notes de crédit reçues",
    ),
    "64": M_(
        "VAT to recover on credit notes issued",
        fr="TVA à récupérer sur les notes de crédit délivrées",
    ),
    "71": M_("Tax due to the State", fr="Taxe due à l'État"),
    "72": M_("Amount due by the State", fr="Somme due par l'État"),
    "81": M_(
        "Goods, raw materials and consumables",
        fr="Marchandises, matières premières et auxiliaires",
    ),
    "82": M_("Services and sundry goods", fr="Services et biens divers"),
    "83": M_("Capital goods", fr="Biens d'investissement"),
    "84": M_(
        "Credit notes received on the transactions of grids 86 and 88",
        fr="Notes de crédit reçues sur les opérations des grilles 86 et 88",
    ),
    "85": M_(
        "Credit notes received on the other transactions",
        fr="Notes de crédit reçues sur les autres opérations",
    ),
    "86": M_(
        "Intra-Community acquisitions and similar transactions",
        fr="Acquisitions intracommunautaires et opérations assimilées",
    ),
    "87": M_(
        "Other incoming transactions with VAT due by the declarant",
        fr="Autres opérations à l'entrée avec TVA due par le déclarant",
    ),
    "88": M_(
        "Services received from providers in other member states",
        fr="Services reçus de prestataires d'autres États membres",
    ),
}


@dataclass(frozen=True)
class QuarterStatus:
    """Where one quarter komptine prepares stands."""

    year: int
    quarter: int
    due_date: str
    #: filed · current (not over yet) · to_file · blocked · waiting (an earlier one first)
    state: str
    overdue: bool
    balance_grid: str | None
    balance: Decimal | None
    blockers: int
    filing: Filing | None


def quarters_overview(conn: Connection, today: datetime.date) -> list[QuarterStatus]:
    """Every quarter komptine prepares, from the start to ``today``'s — or to its end.

    A filed quarter shows its filing. The first quarter not filed is prepared; the
    ones after it wait for it, as their returns would block.
    """
    mode = filing_mode(conn)
    if mode is None:
        return []
    day = today.isoformat()
    year, quarter = mode.start
    last = max(mode.start, _quarter_of(day))
    if mode.end is not None:
        last = min(last, _previous_quarter(mode.end))  # filed outside komptine from its end
    result = []
    prepared_one = False
    while (year, quarter) <= last:
        deadline = due_date(year, quarter)
        filed = filing_of(conn, year, quarter)
        if filed is not None:
            grid = "72" if filed.grids["72"] else "71"
            status = QuarterStatus(
                year, quarter, deadline, "filed", False, grid, filed.grids[grid], 0, filed
            )
        elif prepared_one:
            status = QuarterStatus(
                year, quarter, deadline, "waiting", deadline < day, None, None, 0, None
            )
        else:
            prepared_one = True
            prepared = prepare_return(conn, year, quarter)
            grid = "72" if prepared.grids["72"] else "71"
            if _quarter_dates(year, quarter)[1] >= day:
                state = "current"
            else:
                state = "blocked" if prepared.blockers else "to_file"
            status = QuarterStatus(
                year,
                quarter,
                deadline,
                state,
                deadline < day,
                grid,
                prepared.grids[grid],
                len(prepared.blockers),
                None,
            )
        result.append(status)
        year, quarter = (year, quarter + 1) if quarter < 4 else (year + 1, 1)
    return result


@dataclass(frozen=True)
class VatExport:
    """A return file komptine handed out (``vat_exports``), and what it declares."""

    id: int
    year: int
    quarter: int
    xml_sha256: str
    #: The grids as the file declares them: the non-zero grids and the balance grid.
    grids: dict[str, Decimal]
    restitution: bool
    client_listing_nihil: bool
    exported_by: str
    exported_at: str


def _export_row(conn: Connection, year: int, quarter: int, digest: str):
    """The latest export of the file ``digest`` for the quarter, or None.

    The same bytes can be exported again for other documents (the XML carries totals):
    the latest export says which documents the file stands for now.
    """
    return conn.execute(
        "SELECT * FROM vat_exports WHERE period_type = 'quarter' AND year = ? AND period = ?"
        " AND xml_sha256 = ? ORDER BY id DESC LIMIT 1",
        (year, quarter, digest),
    ).fetchone()


def _export_from_row(row) -> VatExport:
    return VatExport(
        id=row["id"],
        year=row["year"],
        quarter=row["period"],
        xml_sha256=row["xml_sha256"],
        grids={g: Decimal(a) for g, a in json.loads(row["grid_data"]).items()},
        restitution=bool(row["restitution"]),
        client_listing_nihil=bool(row["client_listing_nihil"]),
        exported_by=row["exported_by"],
        exported_at=str(row["exported_at"]),
    )


def export_return(
    conn: Connection,
    year: int,
    quarter: int,
    *,
    refund: bool | None,
    client_listing_nihil: bool | None,
    username: str,
    today: datetime.date,
) -> tuple[bytes, VatExport]:
    """The quarter's return as the Intervat XML, stored with what it declares, once over.

    Every file handed out — by ``vat export-xml``, the API or the dashboard — is stored
    with the SHA-256 of its exact bytes, its grids, the manifest of every contribution
    (each with the figures of the document line behind it), the refund and « client
    listing nil » answers, who and when (``vat_exports``). The XML carries totals, not
    documents: the same bytes exported again once the documents behind them changed (an
    invoice voided and entered again with the same figures) are a new export with its
    own manifest; the same bytes and manifest as the file's last export add nothing. The
    filing is later recorded from the latest export of the file the human uploaded
    (:func:`record_filing`), never from a re-render. ``refund`` and
    ``client_listing_nihil`` are the human's answers, asked by
    :func:`komptine.intervat.render_vat_return` when needed. The caller commits.
    """
    from komptine.intervat import render_vat_return
    from komptine.vat_listings import first_day_after, period_over

    if not username.strip():
        raise ValidationError("exporting a return needs a username (stored with the export)")
    if not period_over(year, quarter, today):
        # a file written earlier would miss the quarter's last documents
        raise ValidationError(
            f"{year}-Q{quarter} is not over: its return can be exported from"
            f" {first_day_after(year, quarter)}"
        )
    prepared = prepare_return(conn, year, quarter)
    if prepared.filing is not None:
        raise ValidationError(f"{year}-Q{quarter} is already filed")
    xml, info = render_vat_return(
        conn, prepared, refund=refund, client_listing_nihil=client_listing_nihil
    )
    digest = hashlib.sha256(xml).hexdigest()
    grid_data = {g: str(a) for g, a in prepared.grids.items() if a or g == info.balance_grid}
    manifest = {
        "placed": [_contribution_json(c) for c in prepared.placed],
        "natural": [_contribution_json(c) for c in prepared.natural],
        # Q4: who said whether the client listing is nil (see nihil_answered_by).
        "client_listing_nihil_by": info.client_listing_nihil_by,
    }
    unabsorbed = {g: str(a) for g, a in prepared.unabsorbed.items()}
    last = _export_row(conn, year, quarter, digest)
    if (
        last is not None
        and json.loads(last["manifest"]) == manifest
        and json.loads(last["unabsorbed"]) == unabsorbed
    ):
        return xml, _export_from_row(last)  # the same file for the same documents
    export_id = conn.execute(
        "INSERT INTO vat_exports (period_type, year, period, xml_sha256, grid_data,"
        " manifest, unabsorbed, restitution, client_listing_nihil, exported_by)"
        " VALUES ('quarter', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            year,
            quarter,
            digest,
            json.dumps(grid_data),
            json.dumps(manifest),
            json.dumps(unabsorbed),
            int(info.restitution),
            int(info.client_listing_nihil),
            username.strip(),
        ),
    ).lastrowid
    changes = {
        "period": {"old": None, "new": f"{year}-Q{quarter}"},
        "grids": {"old": None, "new": grid_data},
        "xml_sha256": {"old": None, "new": digest},
    }
    if last is not None:
        # The same bytes for other documents: this export's manifest is the file's now.
        changes["same_file_as_export"] = {"old": None, "new": last["id"]}
    log_audit(conn, username.strip(), "export", "vat_export", export_id, changes)
    return xml, _export_from_row(_export_row(conn, year, quarter, digest))


def nihil_answered_by(conn: Connection, year: int) -> str | None:
    """Who said, in the filed Q4 return of ``year``, whether its client listing is nil.

    ``"komptine"`` when its own listing decided (a customer to list, or the whole year held
    and nobody), ``"human"`` when komptine held part of the year's sales and asked. None when
    Q4 is not filed from komptine, or was exported before komptine kept who answered.
    """
    filing = filing_of(conn, year, 4)
    if filing is None:
        return None
    export = _export_row(conn, year, 4, filing.xml_sha256)
    if export is None:
        return None
    return json.loads(export["manifest"]).get("client_listing_nihil_by")


def record_filing(
    conn: Connection,
    year: int,
    quarter: int,
    *,
    xml_sha256: str,
    filed_on: str,
    reference: str | None,
    username: str,
    today: datetime.date,
) -> Filing:
    """Record that the quarter's return was filed, from the export of the file uploaded.

    ``xml_sha256`` is the SHA-256 of the file uploaded to Intervat: it must be a file komptine
    exported for the quarter (:func:`export_return`), and the filing is recorded as the
    latest export of that file declared it — grids, refund and « nil » answers, manifest
    (the documents the file stands for) — never re-rendered.
    Whatever moved in the documents since the export is the next return's: a late
    document, or a correction in 61 / 62. Refused when the quarter is filed already, or an
    earlier one is not, and when the quarter's regularisations or payroll VAT changed
    since the export (:func:`_refuse_sources_changed`): no later return follows those, so
    the quarter is exported again. ``filed_on`` falls between the day the file was first
    exported and ``today`` (the CLI and the API route give the computer's date). Audited; the
    writes are one transaction, which the caller commits. Afterwards the quarter never
    changes.
    """
    check_vat_period(year, quarter, "quarter")
    from komptine.vat import submission_is_filed

    if not username.strip():
        raise ValidationError("recording a filing needs a username (audited)")
    try:
        filed = datetime.date.fromisoformat(filed_on)
    except ValueError as exc:
        raise ValidationError(f"filed_on {filed_on!r} is not a date YYYY-MM-DD") from exc
    if filed > today:
        raise ValidationError(
            f"filed on {filed_on}: that is after today ({today}) — give the date Intervat shows"
        )
    digest = (xml_sha256 or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValidationError("xml_sha256: the SHA-256 of the file uploaded (64 hex digits)")
    label = f"{year}-Q{quarter}"
    mode = filing_mode(conn)
    if mode is None or not mode.covers(year, quarter, "quarter"):
        raise ValidationError(f"{display_name()} does not prepare the return of {label}")
    if filing_of(conn, year, quarter) is not None:
        raise ValidationError(f"{label} is already recorded as filed")
    for earlier in _covered_quarters(mode, year, quarter):
        if filing_of(conn, *earlier) is None:
            raise ValidationError(f"{_quarter_label(earlier)} is not filed yet: record it first")
    export = _export_row(conn, year, quarter, digest)
    if export is None:
        raise ValidationError(
            f"not a file {display_name()} exported for {label} — a file edited by hand cannot be"
            " recorded"
        )
    # The same bytes may be exported again after the upload: the file exists from its first.
    first = conn.execute(
        "SELECT MIN(exported_at) AS day FROM vat_exports WHERE period_type = 'quarter'"
        " AND year = ? AND period = ? AND xml_sha256 = ?",
        (year, quarter, digest),
    ).fetchone()["day"]
    exported = datetime.date.fromisoformat(str(first)[:10])
    if filed < exported:
        raise ValidationError(
            f"filed on {filed_on}: that is before the file was exported ({exported}) — give the"
            " date Intervat shows"
        )
    manifest = json.loads(export["manifest"])
    _refuse_sources_changed(conn, year, quarter, manifest["placed"])
    grid_data = export["grid_data"]
    existing = conn.execute(
        "SELECT id, grid_data, submission_date FROM vat_submissions"
        " WHERE year = ? AND period = ? AND period_type = 'quarter'",
        (year, quarter),
    ).fetchone()
    if existing is not None and submission_is_filed(
        existing["grid_data"], submission_date=existing["submission_date"]
    ):
        raise ValidationError(f"a filed return is already recorded for {year}-Q{quarter}")
    if existing is None:
        submission_id = conn.execute(
            "INSERT INTO vat_submissions (period_type, year, period, submission_date,"
            " grid_data, reference, notes) VALUES ('quarter', ?, ?, ?, ?, ?, ?)",
            (year, quarter, filed_on, grid_data, reference, f"filed from {display_name()}"),
        ).lastrowid
    else:
        submission_id = existing["id"]
        conn.execute(
            "UPDATE vat_submissions SET submission_date = ?, grid_data = ?, reference = ?,"
            " notes = ? WHERE id = ?",
            (filed_on, grid_data, reference, f"filed from {display_name()}", submission_id),
        )
    filing_id = conn.execute(
        "INSERT INTO vat_filings (submission_id, period_type, year, period, xml_sha256,"
        " restitution, client_listing_nihil, filed_on, intervat_reference, recorded_by,"
        " unabsorbed) VALUES (?, 'quarter', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            submission_id,
            year,
            quarter,
            digest,
            export["restitution"],
            export["client_listing_nihil"],
            filed_on,
            reference,
            username,
            export["unabsorbed"],
        ),
    ).lastrowid
    rows = [
        (
            filing_id,
            kind,
            c["source"],
            c["source_id"],
            c["line_id"],
            c["grid"],
            c["amount"],
            c["note"],
            c["line_rate"],
            c["line_base"],
            c["line_vat"],
            c["line_grid"],
        )
        for kind in ("placed", "natural")
        for c in manifest[kind]
    ]
    if rows:
        conn.executemany(
            "INSERT INTO vat_filing_lines (filing_id, kind, source, source_id, line_id, grid,"
            " amount, note, line_rate, line_base, line_vat, line_grid)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    log_audit(
        conn,
        username,
        "file",
        "vat_filing",
        filing_id,
        {
            "period": {"old": None, "new": label},
            "grids": {"old": None, "new": json.loads(grid_data)},
            "filed_on": {"old": None, "new": filed_on},
            "reference": {"old": None, "new": reference},
            "xml_sha256": {"old": None, "new": digest},
            "export": {"old": None, "new": export["id"]},
        },
    )
    filing = filing_of(conn, year, quarter)
    assert filing is not None
    return filing


#: The sources of a return that only their own quarter reads: no later return compares
#: them with what was declared (documents are followed by the next return, these are not).
_QUARTER_ONLY_SOURCES = {"regularisation": "regularisation", "wage_vat": "payroll VAT"}


def _refuse_sources_changed(conn: Connection, year: int, quarter: int, exported: list) -> None:
    """The export's regularisations and payroll VAT are still the quarter's; else refused.

    A regularisation or a payroll VAT record of the quarter added after the export would
    be declared by no return, and one removed would stay declared, gone from the books:
    unlike a document, no later return follows them (:func:`_period_sources`).
    """

    def keyed(source, source_id, grid, amount) -> tuple[str, str, str, Decimal]:
        return source, source_id, grid, Decimal(amount)

    then = sorted(
        keyed(c["source"], c["source_id"], c["grid"], c["amount"])
        for c in exported
        if c["source"] in _QUARTER_ONLY_SOURCES
    )
    now = sorted(
        keyed(c.source, c.source_id, c.grid, c.amount) for c in _period_sources(conn, year, quarter)
    )
    if then == now:
        return
    gone = [k for k in then if k not in now]
    added = [k for k in now if k not in then]
    what = "; ".join(
        f"{verb} {_QUARTER_ONLY_SOURCES[s]} {sid} ({grid} {amount})"
        for verb, keys in (("added", added), ("gone", gone))
        for s, sid, grid, amount in keys
    )
    label = _quarter_label((year, quarter))
    raise ValidationError(
        f"the regularisations or the payroll VAT of {label} changed since this file was"
        f" exported ({what}): export {label} again and upload that file, this one declares"
        " them as they were. If this one is uploaded already, put them back as they were,"
        " record it, and make the change in the next quarter"
    )


def refuse_submission_write(conn: Connection, year: int, period: int, period_type: str) -> None:
    """``vat_submissions`` of a period komptine prepares is written by :func:`record_filing` only.

    Refused for the writers of the payment-linked engine (``vat.import_submission``,
    ``import_submissions_csv``, ``update_submission``): a quarter filed from komptine keeps
    its record (correct it in the next return), and a quarter komptine prepares but has not
    filed yet would be « filed » outside komptine — komptine could then never record its own
    filing, nor prepare the returns after it. From the end of komptine's filing on
    (:func:`end_vat_filing`) the quarters are no longer covered: imported again.
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM vat_filings WHERE year = ? AND period = ? AND period_type = ?",
            (year, period, period_type),
        ).fetchone()
    except Exception as exc:  # a hand-built schema without the table has no such filing
        if "no such table" in str(exc):
            return
        raise
    label = f"{year}-{period_type[0].upper()}{period}"
    if row is not None:
        raise ValidationError(
            f"{label} was filed from {display_name()}: its record cannot change; correct in the"
            " next return"
        )
    mode = filing_mode(conn)
    quarter = period if period_type == "quarter" else (period - 1) // 3 + 1
    if mode is not None and mode.covers(year, quarter, "quarter"):
        raise ValidationError(
            f"{display_name()} prepares the VAT returns from {mode.start_label}: the return of"
            f" {label} is"
            f" recorded by `komptine vat record-filing` from the file {display_name()} exported,"
            " never imported"
            f" or edited. If it is filed outside {display_name()}, record the end of"
            f" {display_name()}'s filing first"
            f" (`komptine vat end-filing --from {year}-Q{quarter}`)"
        )


def filing_grid_detail(conn: Connection, year: int, quarter: int, grid: str) -> list:
    """What makes up one grid of the quarter: the return's own contributions to it.

    Each line shows the document line's figures as the contribution carries them — for
    a filed quarter, as they were declared (the manifest keeps them), whatever the
    document's lines became since. Only the document's identity is read live.
    """
    from komptine.vat import VatGridDetailItem

    result = prepare_return(conn, year, quarter)
    picked = [c for c in result.placed if c.grid == grid]
    # The sources named by a document id (a carry names its credit note when it has one).
    by_document = ("document", "correction", "late_sale", "carried", "carried_out")
    doc_ids = sorted({c.source_id for c in picked if c.source in by_document})
    docs = {}
    if doc_ids:
        marks = ",".join("?" * len(doc_ids))
        docs = {
            r["id"]: r
            for r in conn.execute(
                "SELECT id, supplier_or_customer, document_number, document_type, document_date"
                f" FROM documents WHERE id IN ({marks})",
                doc_ids,
            )
        }
    items = []
    for c in picked:
        if c.source == "document":
            d = docs[c.source_id]
            items.append(
                VatGridDetailItem(
                    document_id=d["id"],
                    supplier_or_customer=d["supplier_or_customer"],
                    document_number=d["document_number"] or "",
                    document_type=d["document_type"],
                    document_date=d["document_date"],
                    entry_date=d["document_date"],
                    journal_entry_id=None,
                    vat_rate=_ZERO if c.line_rate is None else c.line_rate,
                    base_amount=_ZERO if c.line_base is None else c.line_base,
                    vat_amount=_ZERO if c.line_vat is None else c.line_vat,
                    grid_contribution=c.amount,
                    source="document",
                )
            )
        else:
            label = {
                "wage_vat": M_("Payroll VAT"),
                "regularisation": M_("Regularisation: {basis}", basis=c.note),
                "correction": M_("Correction of a document declared before"),
                "late_sale": M_("Sale missing from a filed return"),
                "carried": M_("Credit notes carried from the previous return"),
                "carried_out": M_("Credit notes carried to the next return"),
            }[c.source]
            doc = docs.get(c.source_id) if c.source in by_document else None
            items.append(
                VatGridDetailItem(
                    document_id=c.source_id if doc is not None else None,
                    supplier_or_customer=label,
                    document_number=(doc["document_number"] or "") if doc else c.source_id,
                    document_type=c.source,
                    document_date="",
                    entry_date="",
                    journal_entry_id=None,
                    vat_rate=_ZERO,
                    base_amount=_ZERO,
                    vat_amount=_ZERO,
                    grid_contribution=c.amount,
                    source=c.source,
                )
            )
    return items


def _place_sale(add, blockers, d, line, grid, base, vat, is_credit, src) -> bool:
    doc_id = d["id"]
    rate = Decimal(str(line["vat_rate"]))
    rate = rate / 100 if rate > 1 else rate
    if rate == _ZERO:
        if grid not in ZERO_RATE_SALE_GRIDS:
            blockers.append(
                Issue(
                    "zero_rate_sale_grid",
                    M_(
                        "a 0 % sale needs its grid (44 EU services, 46 EU goods, 47 export or"
                        " other exempt, 45 co-contractor, 00 special regime), not {grid}",
                        grid=grid,
                    ),
                    doc_id,
                )
            )
            return False
        if vat:
            blockers.append(Issue("vat_on_zero_rate", M_("VAT on a 0 % sale line"), doc_id))
            return False
    elif _RATED_SALE_GRID.get(rate) != grid:
        blockers.append(
            Issue(
                "sale_grid_rate",
                M_(
                    "a sale at {rate} % cannot sit in {grid}",
                    rate=f"{rate * 100:.0f}",
                    grid=grid,
                ),
                doc_id,
            )
        )
        return False
    if is_credit:
        add("48" if grid in ("44", "46") else "49", base, "document", doc_id, **src)
        add("64", vat, "document", doc_id, **src)
    else:
        add(grid, base, "document", doc_id, **src)
        add("54", vat, "document", doc_id, **src)
    return True


def _place_purchase(add, d, grid, base, vat, is_credit, booking, src) -> None:
    doc_id = d["id"]
    nature = _nature_grid(grid, booking.account)
    rate = booking.rate
    if grid in _REVERSE_CHARGE_GRIDS:
        due = _cents(base * _REVERSE_CHARGE_RATE)
        deductible = _cents(due * rate)
        if is_credit:
            add(grid, -base, "document", doc_id, **src)
            add(nature, -(base + due - deductible), "document", doc_id, **src)
            add("84" if grid in ("86", "88") else "85", base, "document", doc_id, **src)
            add("61", deductible, "document", doc_id, note="deduction given back", **src)
            add("62", due, "document", doc_id, note="VAT paid recovered", **src)
        else:
            add(grid, base, "document", doc_id, **src)
            add(nature, base + due - deductible, "document", doc_id, **src)
            add("56" if grid == "87" else "55", due, "document", doc_id, **src)
            add("59", deductible, "document", doc_id, **src)
        return
    deductible = _cents(vat * rate)
    if is_credit:
        add(nature, -(base + vat - deductible), "document", doc_id, **src)
        add("85", base, "document", doc_id, **src)
        add("63", deductible, "document", doc_id, **src)
    else:
        add(nature, base + vat - deductible, "document", doc_id, **src)
        add("59", deductible, "document", doc_id, **src)


def _warn_links_out_of_quarter(conn, counted, year, quarter, warnings) -> None:
    """An entry–document link dated in another quarter: the invoice's own date wins."""
    if not counted:
        return
    marks = ",".join("?" * len(counted))
    for r in conn.execute(
        f"SELECT document_id, vat_date FROM entry_document_links WHERE document_id IN ({marks})",
        [d["id"] for d in counted],
    ):
        if _quarter_of(r["vat_date"]) != (year, quarter):
            warnings.append(
                Issue(
                    "link_vat_date",
                    M_(
                        "linked with VAT date {vat_date}: counted at its own date instead",
                        vat_date=r["vat_date"],
                    ),
                    r["document_id"],
                )
            )


def _block_links_read_at_another_rate(conn, counted, blockers) -> None:
    """A purchase linked with a VAT date whose deduction rate is not its own date's.

    The return deducts the invoice at its own date; the books read the link at its VAT date
    (the 411 and the rate of a dated decision, ``accounts.set_vat_deductibility``, or of the
    company's own deduction right). A link written with the invoice's date can come to
    differ from it afterwards: the invoice redated, read again, or the link written before
    komptine prepared the return. Where the two dates give another rate on an account the
    entry books, the two would disagree: the return waits for the link to be made again
    with the invoice's date. Where the rate is the same, nothing moves, and so it is for a
    VAT-neutral document (``vat.document_is_vat_neutral``). ``counted`` is every document the
    return declares something of, a late one and a correction included, wherever it is dated.
    """
    purchases = {
        d["id"]: d["document_date"] for d in counted if d["document_type"] in PURCHASE_TYPES
    }
    if not purchases:
        return
    marks = ",".join("?" * len(purchases))
    links = conn.execute(
        "SELECT entry_id, document_id, vat_date FROM entry_document_links "
        f"WHERE document_id IN ({marks}) ORDER BY id",
        list(purchases),
    ).fetchall()
    from komptine.journal import expansion_document_shares
    from komptine.vat import (
        document_is_vat_neutral,
        load_company_vat_policy,
        load_vat_deductibility_overrides,
        resolve_vat_deductibility,
    )

    links = [r for r in links if r["vat_date"] and r["vat_date"] != purchases[r["document_id"]]]
    # Only lines outside the return at 0 VAT: no rate moves anything (a reverse charge is not
    # neutral, its VAT due is derived from its base).
    neutral = {d for d in {r["document_id"] for r in links} if document_is_vat_neutral(conn, d)}
    links = [r for r in links if r["document_id"] not in neutral]
    if not links:
        return

    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn, policy=policy)
    shares = expansion_document_shares(conn, {r["entry_id"] for r in links})

    def rate(account: str, day: str) -> Decimal:
        return resolve_vat_deductibility(
            account, overrides, on_date=day, company_deductible=policy.deductible_on(day)
        )

    flagged = set()
    for r in links:
        own_day = purchases[r["document_id"]]
        accounts = {
            account for _share, account in shares.get((r["entry_id"], r["document_id"]), ())
        }
        if r["document_id"] in flagged or all(
            rate(a, own_day) == rate(a, r["vat_date"]) for a in accounts
        ):
            continue
        flagged.add(r["document_id"])
        blockers.append(
            Issue(
                "link_vat_rate",
                M_(
                    "linked with VAT date {vat_date}: the books deduct it at that date's rate,"
                    " this return at its own date's, {day}, and the two differ. Link it again"
                    " with VAT date {day}",
                    vat_date=r["vat_date"],
                    day=own_day,
                ),
                r["document_id"],
            )
        )


def _flag_implied_vat(conn, start, end, blockers, warnings) -> None:
    """Implied VAT is not an invoice: it never counts here."""
    for r in conn.execute(
        "SELECT iv.bank_transaction_id, d.id AS document_id, d.document_type"
        " FROM bank_transaction_implied_vat iv"
        " JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id"
        " JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id"
        " JOIN documents d ON d.id = a.document_id"
        " WHERE je.entry_date >= ? AND je.entry_date <= ?",
        (start, end),
    ):
        tx = r["bank_transaction_id"]
        if r["document_type"] in SALE_TYPES:
            blockers.append(
                Issue(
                    "implied_vat_sale",
                    M_("transaction {tx} borrows the VAT of a sale: issue its invoice", tx=tx),
                    r["document_id"],
                )
            )
        else:
            warnings.append(
                Issue(
                    "implied_vat_purchase",
                    M_(
                        "transaction {tx} borrows the VAT of another purchase: no deduction"
                        " without its own invoice",
                        tx=tx,
                    ),
                    r["document_id"],
                )
            )
