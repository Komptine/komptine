"""Position register with Belgian GAAP revaluation rules.

Positions are the single source of truth for non-EUR balance-sheet values.
Every non-EUR amount on a class 1-5 account must be covered by a position.

Three revaluation rules:

- **frozen**: locked at historical EUR cost, never revalued.
- **impairment_only**: carried at lower of cost or market (LCM), reversal
  up to cost but never above.
- **mark_to_market**: revalued at closing rate, full gains/losses recognised.

Positions support partial closure: a single position can be consumed over
multiple journal entries.  The ``remaining_quantity`` tracks how much is
still open.

Like fixed-asset depreciation, position carrying values and P&L effects
are computed at report time — never posted as journal entries.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal

from komptine.db import Connection, Row
from komptine.exceptions import KomptineError, MissingRateError, ValidationError
from komptine.exercise import load_closing
from komptine.i18n import M_
from komptine.locked_years import holds

IMPAIRMENT_EXPENSE_ACCOUNT = "651"
# The reversal is a FINANCIAL product (rubric 75), not operating non-recurring
# income.  Account 760 is not used: its PCMN meaning is immobilisations and
# the BNB mapping folds it into rubric 76A — so the same movement on the same
# placement de trésorerie would land on opposite halves of the income statement
# (a reversal on 760 would sit inside the confidential gross margin).
# Netting it as a credit on 651 was the other candidate and is what the FULL
# scheme's signed «dotations (reprises) (+)/(-) 651» line does — but the micro
# model has no such line, it folds 651 into the aggregate 65 which it does NOT
# mark (+)/(-), so that route declares a negative "Charges financières".
# 7562 restores the symmetry every other position movement already has
# (655/755 écarts, 652/752 réalisations).  See design/positions-and-fx.md.
IMPAIRMENT_REVERSAL_ACCOUNT = "7562"
FX_LOSS_ACCOUNT = "655"
FX_GAIN_ACCOUNT = "755"

# Realised plus/moins-value on disposal of a non-monetary current asset.
REALIZATION_GAIN_ACCOUNT = "752"
REALIZATION_LOSS_ACCOUNT = "652"


def _company_info_value(conn: Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM company_info WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def non_monetary_currencies(conn: Connection) -> set[str]:
    """Currencies whose positions realise to plus/moins-value (752/652).

    Configured per company in ``company_info.non_monetary_currencies`` as a
    JSON list (e.g. ``["BTC"]``).  Empty/absent => every position is monetary
    and the realisation-on-close routing is a no-op.
    """
    raw = _company_info_value(conn, "non_monetary_currencies")
    return set(json.loads(raw)) if raw else set()


VALID_RULES = ("frozen", "impairment_only", "mark_to_market")

POSITION_PNL_ACCOUNTS = (
    IMPAIRMENT_EXPENSE_ACCOUNT,
    IMPAIRMENT_REVERSAL_ACCOUNT,
    FX_LOSS_ACCOUNT,
    FX_GAIN_ACCOUNT,
)


def check_position_accounts(conn: Connection) -> list[str]:
    """Verify that all position P&L accounts exist in the chart of accounts."""
    placeholders = ",".join("?" for _ in POSITION_PNL_ACCOUNTS)
    rows = conn.execute(
        f"SELECT code FROM accounts WHERE code IN ({placeholders})",
        POSITION_PNL_ACCOUNTS,
    ).fetchall()
    found = {r["code"] for r in rows}
    return [code for code in POSITION_PNL_ACCOUNTS if code not in found]


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    """An individual lot/holding in the position register."""

    id: int
    account_code: str
    currency: str
    open_date: str
    quantity: Decimal
    remaining_quantity: Decimal
    cost_rate_eur: Decimal
    cost_eur: Decimal
    revaluation_rule: str
    paired_position_id: int | None
    description: str | None
    notes: str | None
    journal_entry_id: int | None
    closed_date: str | None
    is_void: bool
    created_at: str


@dataclass(frozen=True)
class PositionClosure:
    """A partial or full closure of a position."""

    id: int
    position_id: int
    journal_entry_id: int | None
    closure_date: str
    quantity_consumed: Decimal
    created_at: str


@dataclass(frozen=True)
class PositionCarrying:
    """Per-position carrying value for balance-sheet breakdown."""

    position_id: int
    description: str
    currency: str
    quantity: Decimal
    carrying_value_eur: Decimal


@dataclass(frozen=True)
class PositionYearDetail:
    """Year-by-year valuation snapshot for position detail page."""

    year: int
    rate_eur: Decimal | None
    market_value_eur: Decimal | None
    carrying_value_eur: Decimal
    period_pnl: Decimal
    pnl_account: str | None
    cumulative_pnl: Decimal


@dataclass(frozen=True)
class PositionPnlDetail:
    """One read-time P&L atom from the position register.

    ``debit``/``credit`` are EUR in GL convention.  ``natural_amount`` is the
    exact cent-quantized atom :func:`position_pnl_breakdown` aggregates
    (income account: positive = gain; expense account: positive = cost) — the
    breakdown is a per-account sum of these, so ledger rows built from details
    reconcile to the P&L to the cent by construction.

    ``source`` identifies the component:

    - ``"anchor"`` — the EUR anchor value of one non-EUR class 6/7 journal
      line (``entry_id``/``line_id`` set; ``native_amount`` is the line's
      native debit − credit).  The ledger *replaces* that line's native
      amounts with this atom rather than adding a second row.
    - ``"realization"`` — a gain/loss recognised at a position closure
      (dated on the closure date).
    - ``"impairment"`` — a held ``impairment_only`` write-down/reversal
      (dated at year-end).
    - ``"revaluation"`` — the residual écart de conversion (dated at
      year-end).
    """

    account_code: str
    date: str
    description: str
    debit: Decimal
    credit: Decimal
    natural_amount: Decimal
    source: str
    entry_id: int | None = None
    line_id: int | None = None
    position_id: int | None = None
    currency: str | None = None
    native_amount: Decimal | None = None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def unit_carrying_rate(
    rule: str,
    cost_rate: Decimal,
    market_rate: Decimal,
) -> Decimal:
    """Return the per-unit EUR carrying rate for a position."""
    if rule == "frozen":
        return cost_rate
    if rule == "impairment_only":
        return min(cost_rate, market_rate)
    return market_rate


def position_carrying_value(
    remaining_qty: Decimal,
    rule: str,
    cost_rate: Decimal,
    market_rate: Decimal,
) -> Decimal:
    """Carrying value in EUR for a position's remaining quantity."""
    rate = unit_carrying_rate(rule, cost_rate, market_rate)
    return (remaining_qty * rate).quantize(Decimal("0.01"))


def _rate_for_position(pos: Position, rate: Decimal | None, rate_date: str) -> Decimal:
    """Resolve the market rate to carry a still-open position, failing loud.

    A missing year-end rate must NOT be silently treated as zero/skip — that
    blanks the position out of the balance sheet / P&L and manufactures a
    phantom gain or loss (a phantom écart de conversion).  Frozen
    positions carry at cost and don't need a market rate, so they pass through;
    any other rule with no rate raises ``MissingRateError`` naming what to seed.
    """
    if rate is not None:
        return rate
    if pos.revaluation_rule == "frozen":
        return pos.cost_rate_eur  # carried at cost; market_rate is unused
    # Fail loud: a missing year-end rate must not silently blank the position
    # (which manufactures a phantom écart de conversion).
    raise MissingRateError(pos.currency, rate_date)


# ---------------------------------------------------------------------------
# Row conversion
# ---------------------------------------------------------------------------


def _row_to_position(row: Row) -> Position:
    try:
        remaining = row["remaining_quantity"]
    except (KeyError, IndexError):
        remaining = None
    return Position(
        id=row["id"],
        account_code=row["account_code"],
        currency=row["currency"],
        open_date=row["open_date"],
        quantity=Decimal(row["quantity"]),
        remaining_quantity=(
            Decimal(remaining) if remaining is not None else Decimal(row["quantity"])
        ),
        cost_rate_eur=Decimal(row["cost_rate_eur"]),
        cost_eur=Decimal(row["cost_eur"]),
        revaluation_rule=row["revaluation_rule"],
        paired_position_id=row["paired_position_id"],
        description=row["description"],
        notes=row["notes"],
        journal_entry_id=row["journal_entry_id"],
        closed_date=row["closed_date"],
        is_void=bool(row["is_void"]),
        created_at=row["created_at"],
    )


def _row_to_closure(row: Row) -> PositionClosure:
    return PositionClosure(
        id=row["id"],
        position_id=row["position_id"],
        journal_entry_id=row["journal_entry_id"],
        closure_date=row["closure_date"],
        quantity_consumed=Decimal(row["quantity_consumed"]),
        created_at=row["created_at"],
    )


# ---------------------------------------------------------------------------
# CRUD — Positions
# ---------------------------------------------------------------------------


def _year_a_position_opens(
    conn: Connection, account_code: str, currency: str, open_date: str, *args, **kwargs
) -> frozenset[int]:
    return frozenset({load_closing(conn).year_of(open_date)})


def _years_a_position_and_its_pair_open(
    conn: Connection, position_id: int, *args, **kwargs
) -> frozenset[int]:
    rows = conn.execute(
        "SELECT open_date FROM positions WHERE id = ? OR paired_position_id = ? "
        "OR id = (SELECT paired_position_id FROM positions WHERE id = ?)",
        (position_id, position_id, position_id),
    ).fetchall()
    closing = load_closing(conn)
    return frozenset(closing.year_of(r["open_date"]) for r in rows)


def _year_of_a_new_closure(
    conn: Connection, position_id: int, closure_date: str, *args, **kwargs
) -> frozenset[int]:
    return frozenset({load_closing(conn).year_of(closure_date)})


def _year_of_a_closure(conn: Connection, closure_id: int, *args, **kwargs) -> frozenset[int]:
    row = conn.execute(
        "SELECT closure_date FROM position_closures WHERE id = ?", (closure_id,)
    ).fetchone()
    if row is None:
        return frozenset()
    return frozenset({load_closing(conn).year_of(row["closure_date"])})


# A position values its account from its opening on, and a closure from its date
# on: a year that was never closed here still carries into the closed ones after it
# (``locked_years``), where the date of the write alone says nothing.
@holds("Opening this position", years=_year_a_position_opens)
def create_position(
    conn: Connection,
    account_code: str,
    currency: str,
    open_date: str,
    quantity: Decimal,
    cost_rate_eur: Decimal,
    revaluation_rule: str,
    *,
    paired_position_id: int | None = None,
    description: str | None = None,
    journal_entry_id: int | None = None,
) -> int:
    """Create a new position and return its ID."""
    if revaluation_rule not in VALID_RULES:
        raise ValidationError(f"Invalid revaluation_rule: {revaluation_rule}")

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, open_date)

    acct = conn.execute("SELECT code FROM accounts WHERE code = ?", (account_code,)).fetchone()
    if acct is None:
        raise ValidationError(f"Account {account_code} does not exist")

    if paired_position_id is not None:
        pair = conn.execute(
            "SELECT id FROM positions WHERE id = ?", (paired_position_id,)
        ).fetchone()
        if pair is None:
            raise ValidationError(f"Paired position {paired_position_id} does not exist")

    if journal_entry_id is not None and currency != "EUR":
        bad_lines = conn.execute(
            "SELECT account_code, original_currency FROM journal_entry_lines "
            "WHERE entry_id = ? AND account_code = ? "
            "AND (original_currency IS NULL OR original_currency != ?)",
            (journal_entry_id, account_code, currency),
        ).fetchall()
        if bad_lines:
            raise ValidationError(
                f"Journal entry {journal_entry_id} has lines on account "
                f"{account_code} without original_currency='{currency}'. "
                f"Position adjustments require FX-tagged journal lines to "
                f"produce correct report values."
            )

    cost_eur = (quantity * cost_rate_eur).quantize(Decimal("0.01"))

    row = conn.execute(
        "INSERT INTO positions "
        "(account_code, currency, open_date, quantity, remaining_quantity, "
        "cost_rate_eur, cost_eur, revaluation_rule, paired_position_id, "
        "description, notes, journal_entry_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            account_code,
            currency,
            open_date,
            str(quantity),
            str(quantity),
            str(cost_rate_eur),
            str(cost_eur),
            revaluation_rule,
            paired_position_id,
            description,
            None,
            journal_entry_id,
        ),
    ).fetchone()
    return row["id"]


def get_position(conn: Connection, position_id: int) -> Position | None:
    """Fetch a single position by ID."""
    row = conn.execute("SELECT * FROM positions WHERE id = ?", (position_id,)).fetchone()
    if row is None:
        return None
    return _row_to_position(row)


def list_positions(
    conn: Connection,
    *,
    include_void: bool = False,
    include_closed: bool = False,
    open_as_of: str | None = None,
    account_code: str | None = None,
) -> list[Position]:
    """List positions with optional filters.

    ``open_as_of`` includes positions that were open on that date — i.e.
    opened on or before the date and not yet closed (``closed_date IS NULL``
    or ``closed_date > date``).  Mutually exclusive with ``include_closed``.
    """
    clauses = []
    params: list = []

    if not include_void:
        clauses.append("is_void = 0")
    if open_as_of is not None:
        clauses.append("open_date <= ?")
        params.append(open_as_of)
        clauses.append("(closed_date IS NULL OR closed_date > ?)")
        params.append(open_as_of)
    elif not include_closed:
        clauses.append("closed_date IS NULL")
    if account_code is not None:
        clauses.append("account_code = ?")
        params.append(account_code)

    where = " AND ".join(clauses) if clauses else "1=1"
    rows = conn.execute(
        f"SELECT * FROM positions WHERE {where} ORDER BY open_date, id",
        params,
    ).fetchall()
    return [_row_to_position(r) for r in rows]


def _active_positions(conn: Connection) -> list[Position]:
    """All non-void positions, date-agnostic, parsed once (ordered like
    ``list_positions``: ``open_date, id``).

    The read-time valuation path (`net_position_carrying`,
    `all_position_carrying`, `position_pnl_breakdown`, …) values positions at
    several as-of dates within one report — once per year across the
    carried-loss recursion.  Filtering this single parameter-free read in
    Python (instead of a `WHERE open_date <= ?` per date) lets the render cache
    serve every call from one round trip.  The positions table is small, so the
    extra rows cost nothing.
    """
    return [
        _row_to_position(r)
        for r in conn.execute(
            "SELECT * FROM positions WHERE is_void = 0 ORDER BY open_date, id"
        ).fetchall()
    ]


def update_position(
    conn: Connection,
    position_id: int,
    **fields: str | int | None,
) -> None:
    """Update allowed fields on a position."""
    allowed = {"description", "notes", "journal_entry_id"}
    invalid = set(fields) - allowed
    if invalid:
        raise ValidationError(f"Cannot update fields: {invalid}")
    if not fields:
        return

    sets = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [position_id]
    conn.execute(f"UPDATE positions SET {sets} WHERE id = ?", vals)


@holds("Voiding this position", years=_years_a_position_and_its_pair_open)
def void_position(conn: Connection, position_id: int) -> None:
    """Void a position and its closures. If paired, void that too."""
    pos = get_position(conn, position_id)
    if pos is None:
        raise KomptineError(f"Position {position_id} not found")

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, pos.open_date)

    conn.execute("UPDATE positions SET is_void = 1 WHERE id = ?", (position_id,))

    paired_id = pos.paired_position_id
    if paired_id is None:
        row = conn.execute(
            "SELECT id FROM positions WHERE paired_position_id = ? AND is_void = 0",
            (position_id,),
        ).fetchone()
        if row is not None:
            paired_id = row[0]

    if paired_id is not None:
        conn.execute("UPDATE positions SET is_void = 1 WHERE id = ?", (paired_id,))


# ---------------------------------------------------------------------------
# CRUD — Closures
# ---------------------------------------------------------------------------


@holds("Closing this position", years=_year_of_a_new_closure)
def create_closure(
    conn: Connection,
    position_id: int,
    closure_date: str,
    quantity_consumed: Decimal,
    *,
    journal_entry_id: int | None = None,
) -> int:
    """Create a closure consuming some or all of a position's remaining quantity.

    Returns the closure ID.  If the closure brings remaining to zero, sets
    ``closed_date`` on the position.  Cascades to paired positions.
    """
    pos = get_position(conn, position_id)
    if pos is None:
        raise KomptineError(f"Position {position_id} not found")
    if pos.is_void:
        raise ValidationError(f"Position {position_id} is void")
    if pos.closed_date is not None:
        raise ValidationError(f"Position {position_id} is already fully closed")
    if quantity_consumed <= Decimal("0"):
        raise ValidationError("quantity_consumed must be positive")
    if quantity_consumed > pos.remaining_quantity:
        raise ValidationError(
            f"Cannot consume {quantity_consumed} from position {position_id} "
            f"(remaining: {pos.remaining_quantity})"
        )

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, closure_date)

    row = conn.execute(
        "INSERT INTO position_closures "
        "(position_id, journal_entry_id, closure_date, quantity_consumed) "
        "VALUES (?, ?, ?, ?) RETURNING id",
        (position_id, journal_entry_id, closure_date, str(quantity_consumed)),
    ).fetchone()
    closure_id = row["id"]

    new_remaining = pos.remaining_quantity - quantity_consumed
    closed = closure_date if new_remaining == Decimal("0") else None
    conn.execute(
        "UPDATE positions SET remaining_quantity = ?, closed_date = ? WHERE id = ?",
        (str(new_remaining), closed, position_id),
    )

    # Cascade to paired position.
    paired_id = pos.paired_position_id
    if paired_id is None:
        row = conn.execute(
            "SELECT id FROM positions WHERE paired_position_id = ? "
            "AND is_void = 0 AND closed_date IS NULL",
            (position_id,),
        ).fetchone()
        if row is not None:
            paired_id = row[0]

    if paired_id is not None:
        pair = get_position(conn, paired_id)
        if pair is not None and not pair.is_void and pair.closed_date is None:
            pair_qty = min(quantity_consumed, pair.remaining_quantity)
            if pair_qty > Decimal("0"):
                conn.execute(
                    "INSERT INTO position_closures "
                    "(position_id, journal_entry_id, closure_date, quantity_consumed) "
                    "VALUES (?, ?, ?, ?)",
                    (paired_id, journal_entry_id, closure_date, str(pair_qty)),
                )
                pair_remaining = pair.remaining_quantity - pair_qty
                pair_closed = closure_date if pair_remaining == Decimal("0") else None
                conn.execute(
                    "UPDATE positions SET remaining_quantity = ?, closed_date = ? WHERE id = ?",
                    (str(pair_remaining), pair_closed, paired_id),
                )

    return closure_id


@holds("Deleting this closure", years=_year_of_a_closure)
def delete_closure(conn: Connection, closure_id: int) -> None:
    """Delete a closure and give its quantity back to the position.

    The exact inverse of :func:`create_closure`: the consumed quantity returns
    to ``remaining_quantity`` and ``closed_date`` is cleared when the position
    is no longer fully consumed.  Needed because a closure sized from the wrong
    figure cannot be corrected in place — the register would keep asserting a
    quantity the position never gave up.

    Paired positions are NOT cascaded: ``create_closure`` sizes the paired
    closure independently (``min(qty, pair.remaining)``), so its own closure
    row must be deleted explicitly by id.
    """
    row = conn.execute(
        "SELECT position_id, quantity_consumed, closure_date FROM position_closures WHERE id = ?",
        (closure_id,),
    ).fetchone()
    if row is None:
        raise KomptineError(f"Closure {closure_id} not found")

    position_id = row["position_id"]
    quantity = Decimal(str(row["quantity_consumed"]))

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, row["closure_date"])

    pos = get_position(conn, position_id)
    if pos is None:
        raise KomptineError(f"Position {position_id} not found")

    conn.execute("DELETE FROM position_closures WHERE id = ?", (closure_id,))
    conn.execute(
        "UPDATE positions SET remaining_quantity = ?, closed_date = NULL WHERE id = ?",
        (str(pos.remaining_quantity + quantity), position_id),
    )


def list_closures(conn: Connection, position_id: int) -> list[PositionClosure]:
    """List all closures for a position."""
    rows = conn.execute(
        "SELECT * FROM position_closures WHERE position_id = ? ORDER BY closure_date, id",
        (position_id,),
    ).fetchall()
    return [_row_to_closure(r) for r in rows]


# Legacy wrapper
def close_position(
    conn: Connection,
    position_id: int,
    closed_date: str,
    realized_pnl_eur: Decimal | None = None,
) -> None:
    """Close a position fully (legacy wrapper around create_closure)."""
    pos = get_position(conn, position_id)
    if pos is None:
        raise KomptineError(f"Position {position_id} not found")
    if pos.closed_date is not None:
        raise ValidationError(f"Position {position_id} is already closed")
    create_closure(conn, position_id, closed_date, pos.remaining_quantity)


# ---------------------------------------------------------------------------
# Exchange rate helpers
# ---------------------------------------------------------------------------


def _load_rates(
    conn: Connection,
    currencies: set[str],
    rate_date: str,
) -> dict[str, Decimal]:
    """Load EUR exchange rates for a set of currencies at ``rate_date``.

    Filtered on date AND currency in SQL, with the currency list sorted so the
    render cache (see ``db.py``) still keys identical calls together.  An
    unfiltered fetch of the WHOLE EUR-rate table is not an option: the ECB
    eurofxref-hist import holds ~222k rows over 43 currencies, and the unbounded
    response breaks the libsql/Hrana chunked body ("unexpected EOF during
    chunk size line"), taking every P&L that touches a non-EUR position down
    with it.  Matching is exact-date: this looks up the day itself, never a nearest-prior rate.
    """
    if not currencies:
        return {}
    rates: dict[str, Decimal] = {}
    for cur in currencies:
        if cur == "EUR":
            rates[cur] = Decimal("1")
    non_eur = sorted(currencies - {"EUR"})
    if non_eur:
        placeholders = ",".join("?" for _ in non_eur)
        rows = conn.execute(
            "SELECT from_currency, rate FROM exchange_rates "
            "WHERE to_currency = 'EUR' AND rate_date = ? "  # noqa: S608
            f"AND from_currency IN ({placeholders})",
            (rate_date, *non_eur),
        ).fetchall()
        for row in rows:
            rates[row["from_currency"]] = Decimal(row["rate"])
    return rates


def _remaining_at_date(
    conn: Connection,
    position: Position,
    as_of_date: str,
) -> Decimal:
    """Remaining quantity of a position at a given date.

    Returns zero if the position was not yet opened at as_of_date.
    Otherwise: original_quantity minus closures with closure_date <= as_of_date.
    Falls back to the stored remaining_quantity or closed_date if the
    position_closures table doesn't exist (pre-migration).
    """
    if position.open_date > as_of_date:
        return Decimal("0")
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(CAST(quantity_consumed AS REAL)), 0) "
            "AS consumed "
            "FROM position_closures "
            "WHERE position_id = ? AND closure_date <= ?",
            (position.id, as_of_date),
        ).fetchone()
        consumed = Decimal(str(row["consumed"]))
        return max(Decimal("0"), position.quantity - consumed)
    except Exception:
        # Pre-migration fallback: use closed_date to determine if fully closed.
        if position.closed_date and position.closed_date <= as_of_date:
            return Decimal("0")
        return position.remaining_quantity


def _all_closures(conn: Connection) -> dict[int, list[tuple[str, Decimal]]] | None:
    """All closures as ``{position_id: [(closure_date, quantity_consumed), …]}``.

    Parameter-free so the render cache serves it once per render; callers
    aggregate to any as-of date in Python.  ``None`` when the
    ``position_closures`` table is unavailable (pre-migration), signalling
    callers to fall back to ``closed_date`` logic.
    """
    try:
        rows = conn.execute(
            "SELECT position_id, closure_date, quantity_consumed FROM position_closures"
        ).fetchall()
    except Exception:
        return None
    out: dict[int, list[tuple[str, Decimal]]] = {}
    for row in rows:
        out.setdefault(row["position_id"], []).append(
            (row["closure_date"], Decimal(str(row["quantity_consumed"])))
        )
    return out


def _consumed_by_position(
    conn: Connection,
    positions: list[Position],
    as_of_date: str,
) -> dict[int, Decimal] | None:
    """Consumed quantity per position from closures up to ``as_of_date``.

    Reads all closures once (cached) and sums in Python, so repeated valuations
    at different as-of dates within one render share a single round trip.
    Returns ``None`` when the ``position_closures`` table is unavailable
    (pre-migration), signalling callers to fall back to per-position
    ``closed_date`` logic.
    """
    if not positions:
        return {}
    all_closures = _all_closures(conn)
    if all_closures is None:
        return None
    result: dict[int, Decimal] = {}
    for pos in positions:
        consumed = sum(
            (
                qty
                for closure_date, qty in all_closures.get(pos.id, ())
                if closure_date <= as_of_date
            ),
            Decimal("0"),
        )
        if consumed != Decimal("0"):
            result[pos.id] = consumed
    return result


def _remaining_with_consumed(
    position: Position,
    consumed: dict[int, Decimal] | None,
    as_of_date: str,
) -> Decimal:
    """Remaining quantity from a pre-fetched ``consumed`` map.

    Batched equivalent of :func:`_remaining_at_date`; ``consumed`` is ``None``
    in the pre-migration case, falling back to ``closed_date`` logic.
    """
    if position.open_date > as_of_date:
        return Decimal("0")
    if consumed is None:
        if position.closed_date and position.closed_date <= as_of_date:
            return Decimal("0")
        return position.remaining_quantity
    used = consumed.get(position.id, Decimal("0"))
    return max(Decimal("0"), position.quantity - used)


def _account_types(
    conn: Connection,
    codes: set[str],
) -> dict[str, str]:
    """Map account_code → account_type for a set of codes in one query."""
    if not codes:
        return {}
    placeholders = ",".join("?" for _ in codes)
    rows = conn.execute(
        f"SELECT code, account_type FROM accounts WHERE code IN ({placeholders})",
        list(codes),
    ).fetchall()
    return {row["code"]: row["account_type"] for row in rows}


# ---------------------------------------------------------------------------
# Balance sheet integration — carrying values
# ---------------------------------------------------------------------------


def all_position_carrying(
    conn: Connection,
    as_of_date: str,
) -> tuple[dict[str, Decimal], dict[str, list[PositionCarrying]]]:
    """Total carrying value per account and per-position details.

    Returns ``(totals, details)`` where:
    - ``totals``: ``{account_code: total_carrying_eur}``
    - ``details``: ``{account_code: [PositionCarrying, ...]}``

    Computed entirely in Python Decimal — no SQL REAL arithmetic. Any date is valued at the
    rate of the closing date of its exercise.
    """
    closing = load_closing(conn)
    rate_date = closing.end(closing.year_of(as_of_date))

    positions = [
        p
        for p in _active_positions(conn)
        if p.open_date <= as_of_date and (p.closed_date is None or p.closed_date > as_of_date)
    ]
    if not positions:
        return {}, {}

    currencies = {p.currency for p in positions}
    rates = _load_rates(conn, currencies, rate_date)
    consumed = _consumed_by_position(conn, positions, as_of_date)

    totals: dict[str, Decimal] = {}
    details: dict[str, list[PositionCarrying]] = {}

    for pos in positions:
        # EUR positions are degenerate: a EUR holding is already summed
        # trivially in the GL, so it contributes no separate non-EUR carrying.
        if pos.currency == "EUR":
            continue

        remaining = _remaining_with_consumed(pos, consumed, as_of_date)
        if remaining <= Decimal("0"):
            continue

        market_rate = _rate_for_position(pos, rates.get(pos.currency), rate_date)
        carrying = position_carrying_value(
            remaining,
            pos.revaluation_rule,
            pos.cost_rate_eur,
            market_rate,
        )

        totals[pos.account_code] = totals.get(pos.account_code, Decimal("0")) + carrying

        desc = pos.description or M_("{currency} position", currency=pos.currency)
        details.setdefault(pos.account_code, []).append(
            PositionCarrying(
                position_id=pos.id,
                description=desc,
                currency=pos.currency,
                quantity=remaining,
                carrying_value_eur=carrying,
            )
        )

    return totals, details


def position_tracked_accounts(conn: Connection) -> set[str]:
    """Return the set of account codes that have any non-void position."""
    return {p.account_code for p in _active_positions(conn)}


# ---------------------------------------------------------------------------
# Realisation on close (recognise the realised result once, at closure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionRealization:
    """Realised gain/loss recognised once when a position is closed.

    Routed to 752/652 for a non-monetary position (a plus/moins-value sur
    réalisation), or 655/755 for a monetary one (an écart de conversion
    crystallised at settlement instead of drifting in the perpetual gap).
    """

    position_id: int
    closure_id: int
    closure_date: str
    settlement_entry_id: int | None
    pnl_account: str
    amount: Decimal  # always positive
    description: str


def _closure_consideration_eur(
    conn: Connection,
    entry_id: int | None,
    position_account: str,
    qty_consumed: Decimal,
    rate_date: str,
    *,
    closure_date: str,
    is_liability: bool,
) -> Decimal | None:
    """EUR consideration for one closure, allocated by quantity share.

    Sums the settlement entry's non-position legs as (debit - credit) in EUR
    (positive = value received), then scales to this closure by
    ``qty_consumed / |position-account native moved in the entry|``.

    Returns ``None`` — declining to parse, so the realisation falls into the
    655/755 residual — unless the linked entry actually looks like a
    settlement of THIS closure (a closure linked to the entry
    that *opened* its position would read the funding/income legs as
    negative sale proceeds, yielding a loss of exactly 2× carrying):

    - the entry must be dated the closure date (an acquisition entry from an
      earlier year revalues its legs at the closure-year rate — garbage);
    - the position-account leg must sit on the DISPOSING side (net credit
      for an asset position, net debit for a liability/equity one — the
      acquiring side means the entry records the opening, not the close);
    - the entry must carry no class 6/7 leg: realisations are derived at
      read time, so a settlement entry that books its own result leg (e.g.
      a hand-booked 652 moins-value) would double-count it, and the parser
      would sum the P&L leg into "proceeds".
    """
    if entry_id is None:
        return None
    lines = conn.execute(
        "SELECT je.entry_date, jel.account_code, jel.debit, jel.credit, "
        "  jel.original_currency "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.entry_id = ?",
        (entry_id,),
    ).fetchall()
    if not lines or lines[0]["entry_date"] != closure_date:
        return None
    if any(row["account_code"][:1] in ("6", "7") for row in lines):
        return None
    consideration = Decimal("0")
    pos_native = Decimal("0")
    rate_cache: dict[str, Decimal] = {"EUR": Decimal("1")}
    for ln in lines:
        debit = Decimal(ln["debit"])
        credit = Decimal(ln["credit"])
        if ln["account_code"] == position_account:
            pos_native += debit - credit
            continue
        ccy = ln["original_currency"] or "EUR"
        if ccy not in rate_cache:
            rate_cache[ccy] = _load_rates(conn, {ccy}, rate_date).get(ccy, Decimal("1"))
        consideration += (debit - credit) * rate_cache[ccy]
    if pos_native == Decimal("0"):
        return None
    disposing = pos_native > Decimal("0") if is_liability else pos_native < Decimal("0")
    if not disposing:
        return None
    alloc = consideration * qty_consumed / abs(pos_native)
    return alloc.quantize(Decimal("0.01"))


def position_realizations(
    conn: Connection,
    from_date: str,
    to_date: str,
) -> list[PositionRealization]:
    """Realised gains/losses for positions closed in the period.

    For each closure, ``realised = consideration - carrying`` (carrying =
    the value brought into disposal: prior year-end carrying if the position
    pre-existed the period, else cost).  Non-monetary positions route to
    752/652, monetary to 655/755.
    """
    closing = load_closing(conn)
    year = closing.year_of(from_date)
    rate_date = closing.end(year)
    prior_rate_date = closing.end(year - 1)
    non_mon = non_monetary_currencies(conn)

    closures = conn.execute(
        "SELECT id AS closure_id, position_id, journal_entry_id, "
        "  closure_date, quantity_consumed "
        "FROM position_closures "
        "WHERE closure_date >= ? AND closure_date <= ?",
        (from_date, to_date),
    ).fetchall()
    if not closures:
        return []

    pos_ids = {c["position_id"] for c in closures}
    by_id = {p.id: p for p in _active_positions(conn)}
    positions = {pid: by_id[pid] for pid in pos_ids if pid in by_id}
    acct_types = _account_types(conn, {p.account_code for p in positions.values()})

    results: list[PositionRealization] = []
    for c in closures:
        pos = positions.get(c["position_id"])
        if pos is None:
            continue
        # Only non-monetary disposals are parsed from their (clean, two-leg)
        # settlement entry and routed to 752/652.  Monetary realisations are
        # the balancing residual in profit_and_loss (655/755) — parsing their
        # messy multi-leg loan/interest entries is neither robust nor needed.
        if pos.currency not in non_mon:
            continue
        qty = Decimal(str(c["quantity_consumed"]))
        if qty == Decimal("0"):
            continue
        if pos.currency not in _load_rates(conn, {pos.currency}, rate_date):
            continue

        if pos.open_date <= prior_rate_date:
            basis_rate = _load_rates(conn, {pos.currency}, prior_rate_date).get(
                pos.currency, pos.cost_rate_eur
            )
        else:
            basis_rate = pos.cost_rate_eur
        carrying = position_carrying_value(qty, pos.revaluation_rule, pos.cost_rate_eur, basis_rate)

        is_liability = acct_types.get(pos.account_code) in ("liability", "equity")
        consideration = _closure_consideration_eur(
            conn,
            c["journal_entry_id"],
            pos.account_code,
            qty,
            rate_date,
            closure_date=c["closure_date"],
            is_liability=is_liability,
        )
        if consideration is None:
            continue

        # liability: consideration negative = paid out
        gain = carrying + consideration if is_liability else consideration - carrying
        if gain == Decimal("0"):
            continue

        if pos.currency in non_mon:
            account = REALIZATION_GAIN_ACCOUNT if gain > Decimal("0") else REALIZATION_LOSS_ACCOUNT
        else:
            account = FX_GAIN_ACCOUNT if gain > Decimal("0") else FX_LOSS_ACCOUNT
        results.append(
            PositionRealization(
                position_id=pos.id,
                closure_id=c["closure_id"],
                closure_date=c["closure_date"],
                settlement_entry_id=c["journal_entry_id"],
                pnl_account=account,
                amount=abs(gain),
                description=M_(
                    "Realisation {currency} {account} #{id}",
                    fr="Réalisation {currency} {account} #{id}",
                    currency=pos.currency,
                    account=pos.account_code,
                    id=pos.id,
                ),
            )
        )
    return results


def position_balance_directions(
    conn: Connection, accounts: set[str], as_of_date: str
) -> dict[str, Decimal]:
    """Sign of each account’s debit-minus-credit balance at the given date."""
    if not accounts:
        return {}
    ph = ",".join("?" for _ in accounts)
    direction: dict[str, Decimal] = {}
    for r in conn.execute(
        "SELECT jel.account_code, "
        "  COALESCE(SUM(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)), 0) net "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE jel.account_code IN ({ph}) AND je.entry_date <= ? "
        "GROUP BY jel.account_code",
        [*accounts, as_of_date],
    ).fetchall():
        direction[r["account_code"]] = (
            Decimal("1") if Decimal(str(r["net"])) >= 0 else Decimal("-1")
        )

    return direction


def net_position_carrying(conn: Connection, as_of_date: str) -> Decimal:
    """Signed net EUR carrying of all positions at a date.

    Assets positive, liabilities/equity negative — i.e. the net non-EUR
    contribution to the balance sheet, sourced purely from the position
    register (cost/LCM/MtM carrying), *not* from re-marking journal entries.
    A position closed before the date has zero remaining quantity, so it
    contributes nothing — which is exactly why the period-to-period change in
    this figure carries no perpetual-gap phantom.
    """
    positions = [p for p in _active_positions(conn) if p.open_date <= as_of_date]
    if not positions:
        return Decimal("0")
    consumed = _consumed_by_position(conn, positions, as_of_date)
    rates = _load_rates(conn, {p.currency for p in positions}, as_of_date)

    # Sign by the account's actual balance DIRECTION (debit +, credit -), not
    # its chart account_type: a liability-typed account holding a receivable
    # (debit) contributes positively to net assets, exactly as the balance
    # sheet treats it.  One currency/direction per B/S account, so an
    # account-level sign is unambiguous.
    direction = position_balance_directions(conn, {p.account_code for p in positions}, as_of_date)

    total = Decimal("0")
    for pos in positions:
        if pos.currency == "EUR":  # degenerate: already in the trivial EUR GL
            continue
        rem = _remaining_with_consumed(pos, consumed, as_of_date)
        if rem <= Decimal("0"):
            continue
        rate = _rate_for_position(pos, rates.get(pos.currency), as_of_date)
        carrying = position_carrying_value(rem, pos.revaluation_rule, pos.cost_rate_eur, rate)
        total += direction.get(pos.account_code, Decimal("1")) * carrying
    return total


def funding_into_positions(conn: Connection, from_date: str, to_date: str) -> Decimal:
    """Net **EUR** capital that flowed into non-EUR positions during the period.

    For every entry that touches a non-EUR position account, sum the EUR value
    of its **EUR / untagged** non-position legs as (credit - debit): the EUR
    cash or EUR counterpart that funded the position movement.  Crediting EUR
    to acquire a non-EUR asset is positive; debiting EUR on disposal is
    negative.  This is the capital-flow term that separates *revaluation* from
    *investment* in the non-EUR contribution to the result:

        non-EUR P&L = Δ(net_position_carrying) − funding_into_positions

    Only EUR legs count.  Non-EUR P&L legs (e.g. an interest income or a
    realised gain in a foreign currency) are NOT funding — they are the economic result
    that flowed through the position and are recognised at their **anchor**
    value (the position's carrying movement) by ``position_pnl_breakdown``.
    Position-to-position legs net to zero here, so a realised result emerges
    from Δ(net_position_carrying).
    """
    pos_accounts = {p.account_code for p in _active_positions(conn)}
    if not pos_accounts:
        return Decimal("0")
    placeholders = ",".join("?" for _ in pos_accounts)
    rows = conn.execute(
        "SELECT jel.account_code, jel.debit, jel.credit, jel.original_currency "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        # EUR / untagged legs only — non-EUR legs are recognised via carrying.
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "AND jel.entry_id IN ("
        "  SELECT entry_id FROM journal_entry_lines "
        f"  WHERE account_code IN ({placeholders}) "
        "  AND original_currency IS NOT NULL AND original_currency != 'EUR'"
        ")",
        [from_date, to_date, *pos_accounts],
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        if r["account_code"] in pos_accounts:
            continue  # position legs are captured by net_position_carrying
        amt = Decimal(r["credit"]) - Decimal(r["debit"])
        total += amt.quantize(Decimal("0.01"))
    return total


def _account_carrying_rates(conn: Connection, as_of_date: str) -> dict[str, Decimal]:
    """EUR-per-native carrying rate for each non-EUR position account.

    The rate at which a movement on that account enters/leaves EUR carrying.
    For an account whose open positions are all ``mark_to_market`` this IS the
    currency's published closing rate, returned exactly as stored — never
    re-derived.  Deriving it as ``carrying_value_eur / |net
    native balance|`` approximates the same number but picks up two parasites:
    the cent-quantization of each position's carrying, and any drift between
    the account's native GL balance and its position quantities.  Both are
    invisible on a large balance, but a near-empty transit account amplifies
    them into whole euros on every P&L leg anchored through it — e.g. a
    transit account holding a few units, with a sub-cent drift in its GL
    balance, gives a divided rate a hair under the ECB closing rate and
    mis-anchors the interest crossing it by a few euros — an amount a reader
    recomputing ``native × closing rate`` cannot explain.

    ``frozen`` / ``impairment_only`` / mixed-rule accounts keep the division:
    their carrying genuinely embeds cost or LCM history that no published rate
    reproduces.  Accounts with no remaining balance are absent; callers fall
    back to the currency's closing rate.  Always positive (EUR per unit of
    foreign currency).
    """
    totals, details = all_position_carrying(conn, as_of_date)
    if not totals:
        return {}

    open_ids = [pc.position_id for pcs in details.values() for pc in pcs]
    rules: dict[int, str] = {}
    if open_ids:
        ph = ",".join("?" for _ in open_ids)
        for r in conn.execute(
            f"SELECT id, revaluation_rule FROM positions WHERE id IN ({ph})",
            open_ids,
        ).fetchall():
            rules[r["id"]] = r["revaluation_rule"]
    mtm_currency: dict[str, str] = {}
    for acct, pcs in details.items():
        if pcs and all(rules.get(pc.position_id) == "mark_to_market" for pc in pcs):
            currencies = {pc.currency for pc in pcs}
            if len(currencies) == 1:
                mtm_currency[acct] = next(iter(currencies))
    closing = _load_rates(conn, set(mtm_currency.values()), as_of_date) if mtm_currency else {}

    rates: dict[str, Decimal] = {}
    division_accounts = [a for a in totals if mtm_currency.get(a) not in closing]
    native: dict[str, Decimal] = {}
    if division_accounts:
        ph = ",".join("?" for _ in division_accounts)
        for r in conn.execute(
            "SELECT jel.account_code, "
            "  COALESCE(SUM(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)), 0) net "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "WHERE jel.original_currency IS NOT NULL AND jel.original_currency != 'EUR' "
            f"AND je.entry_date <= ? AND jel.account_code IN ({ph}) "
            "GROUP BY jel.account_code",
            [as_of_date, *division_accounts],
        ).fetchall():
            native[r["account_code"]] = Decimal(str(r["net"]))
    for acct, carrying in totals.items():
        cur = mtm_currency.get(acct)
        if cur is not None and cur in closing:
            rates[acct] = closing[cur]
            continue
        nat = native.get(acct)
        if nat is not None and nat != Decimal("0"):
            rates[acct] = carrying / abs(nat)
    return rates


def position_pnl_details(
    conn: Connection,
    from_date: str,
    to_date: str,
) -> list[PositionPnlDetail]:
    """Per-atom non-EUR P&L detail for one financial year.

    The atoms of :func:`position_pnl_breakdown`, one :class:`PositionPnlDetail`
    per anchor leg / realisation / held impairment / residual, so the ledger
    and trial balance can show *rows* that aggregate exactly to the breakdown.
    ``position_pnl_breakdown`` is a per-account sum of ``natural_amount`` over
    this list — the two cannot diverge.
    """
    closing = load_closing(conn)
    year = closing.year_of(to_date)
    if (from_date, to_date) != closing.bounds(year):
        raise ValidationError(
            f"position_pnl_details requires a single full financial year "
            f"(got {from_date}..{to_date})"
        )

    rate_date = to_date
    prior_rate_date = closing.end(year - 1)

    total = (
        net_position_carrying(conn, rate_date)
        - net_position_carrying(conn, prior_rate_date)
        - funding_into_positions(conn, from_date, to_date)
    )

    details: list[PositionPnlDetail] = []

    def _residual(amount: Decimal) -> None:
        """Route the residual écart de conversion to 755 (gain) / 655 (loss)."""
        if amount > Decimal("0"):
            details.append(
                PositionPnlDetail(
                    account_code=FX_GAIN_ACCOUNT,
                    date=rate_date,
                    description=M_(
                        "Translation difference (position register)",
                        fr="Écart de conversion (registre des positions)",
                    ),
                    debit=Decimal("0"),
                    credit=amount,
                    natural_amount=amount,
                    source="revaluation",
                )
            )
        elif amount < Decimal("0"):
            details.append(
                PositionPnlDetail(
                    account_code=FX_LOSS_ACCOUNT,
                    date=rate_date,
                    description=M_(
                        "Translation difference (position register)",
                        fr="Écart de conversion (registre des positions)",
                    ),
                    debit=-amount,
                    credit=Decimal("0"),
                    natural_amount=-amount,
                    source="revaluation",
                )
            )

    pos_accounts = position_tracked_accounts(conn)
    if not pos_accounts:
        # No positions => no non-EUR; any residual is a pure FX line.
        _residual(total)
        return details

    carry_rate = _account_carrying_rates(conn, rate_date)
    fallback: dict[str, Decimal] = {}  # currency → year-end rate, primed lazily

    # --- A. anchor flows from entries holding a non-EUR class 6/7 leg ---
    rows = conn.execute(
        "SELECT je.id AS eid, je.entry_date AS edate, jel.id AS lid, "
        "  jel.account_code AS code, a.account_type AS atype, "
        "  jel.debit, jel.credit, jel.original_currency AS cur "
        "FROM journal_entries je "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "AND je.id IN ("
        "  SELECT jl.entry_id FROM journal_entry_lines jl "
        "  JOIN accounts aa ON aa.code = jl.account_code "
        "  WHERE aa.account_type IN ('income', 'expense') "
        "  AND jl.original_currency IS NOT NULL AND jl.original_currency != 'EUR'"
        ") "
        "ORDER BY je.id",
        (from_date, to_date),
    ).fetchall()

    by_entry: dict[int, list] = {}
    for r in rows:
        by_entry.setdefault(r["eid"], []).append(r)

    a_equity = Decimal("0")
    for legs in by_entry.values():
        known_net = Decimal("0")  # Σ(debit_eur − credit_eur) over EUR + position legs
        pnl_legs = []
        for ln in legs:
            cur = ln["cur"]
            is_eur = cur is None or cur == "EUR"
            atype = ln["atype"]
            dmc = Decimal(ln["debit"]) - Decimal(ln["credit"])
            if atype in ("income", "expense") and not is_eur:
                pnl_legs.append(ln)
                continue
            if is_eur:
                known_net += dmc
            else:
                rate = carry_rate.get(ln["code"])
                if rate is None:
                    if cur not in fallback:
                        fallback.update(_load_rates(conn, {cur}, rate_date))
                    rate = fallback.get(cur, Decimal("1"))
                known_net += dmc * rate
        if not pnl_legs:
            continue
        target = -known_net  # the non-EUR P&L legs must net to this (debit−credit)
        native_total = sum(
            (Decimal(ln["debit"]) - Decimal(ln["credit"]) for ln in pnl_legs),
            Decimal("0"),
        )
        for ln in pnl_legs:
            nat = Decimal(ln["debit"]) - Decimal(ln["credit"])
            if native_total != Decimal("0"):
                share = nat / native_total
            else:
                share = Decimal("1") / Decimal(len(pnl_legs))
            # This leg's EUR (debit − credit), cent-quantized ONCE per journal
            # line — the attribution atom.  Per-account totals and a_equity are
            # sums of these identical atoms (the sub-cent remainder flows into
            # the C residual), so regrouping lines across accounts is
            # result-neutral by construction.  Never coarsen this
            # to a per-account or per-report rounding.
            leg_dmc = (target * share).quantize(Decimal("0.01"))
            natural = leg_dmc if ln["atype"] == "expense" else -leg_dmc
            details.append(
                PositionPnlDetail(
                    account_code=ln["code"],
                    date=ln["edate"],
                    description=M_(
                        "EUR anchor value ({currency})",
                        fr="Valeur d'ancrage EUR ({currency})",
                        currency=ln["cur"],
                    ),
                    debit=leg_dmc if leg_dmc > Decimal("0") else Decimal("0"),
                    credit=-leg_dmc if leg_dmc < Decimal("0") else Decimal("0"),
                    natural_amount=natural,
                    source="anchor",
                    entry_id=ln["eid"],
                    line_id=ln["lid"],
                    currency=ln["cur"],
                    native_amount=nat,
                )
            )
            a_equity += -leg_dmc  # equity impact (income +, expense −)

    # --- B. realisations recognised at closure ---
    income_accounts = {
        REALIZATION_GAIN_ACCOUNT,
        FX_GAIN_ACCOUNT,
        IMPAIRMENT_REVERSAL_ACCOUNT,
    }
    b_equity = Decimal("0")
    for rz in position_realizations(conn, from_date, to_date):
        is_income = rz.pnl_account in income_accounts
        details.append(
            PositionPnlDetail(
                account_code=rz.pnl_account,
                date=rz.closure_date,
                description=rz.description,
                debit=Decimal("0") if is_income else rz.amount,
                credit=rz.amount if is_income else Decimal("0"),
                natural_amount=rz.amount,
                source="realization",
                entry_id=rz.settlement_entry_id,
                position_id=rz.position_id,
            )
        )
        if is_income:
            b_equity += rz.amount
        else:
            b_equity += -rz.amount

    # --- D. impairment_only held write-downs/reversals → 651/7562 ---
    # A held impairment_only position carried below cost is a réduction de
    # valeur (651); a recovery (capped at cost) is a reprise (7562).  Only the
    # quantity still held at year-end revalues here; disposed quantity is the
    # realisation in B.  Routing these out of the 655/755 residual gives the
    # Belgian-GAAP rubric without changing the result (net-neutral).
    imp_positions = [
        p
        for p in _active_positions(conn)
        if p.revaluation_rule == "impairment_only"
        and p.open_date <= to_date
        and (p.closed_date is None or p.closed_date >= from_date)
    ]
    imp_equity = Decimal("0")
    if imp_positions:
        imp_ccys = {p.currency for p in imp_positions if p.currency != "EUR"}
        rnow = _load_rates(conn, imp_ccys, rate_date)
        rprior = _load_rates(conn, imp_ccys, prior_rate_date)
        imp_types = _account_types(conn, {p.account_code for p in imp_positions})
        imp_consumed = _consumed_by_position(conn, imp_positions, to_date)
        for pos in imp_positions:
            if pos.currency == "EUR" or pos.currency not in rnow:
                continue
            rem_end = _remaining_with_consumed(pos, imp_consumed, to_date)
            if rem_end <= Decimal("0"):
                continue  # fully disposed — realisation B handles it
            carrying_end = position_carrying_value(
                rem_end, "impairment_only", pos.cost_rate_eur, rnow[pos.currency]
            )
            prior_rate = rprior.get(pos.currency)
            if pos.open_date <= prior_rate_date and prior_rate is not None:
                carrying_start = position_carrying_value(
                    rem_end, "impairment_only", pos.cost_rate_eur, prior_rate
                )
            else:
                carrying_start = (rem_end * pos.cost_rate_eur).quantize(Decimal("0.01"))
            base = carrying_end - carrying_start  # asset-signed
            is_liability = imp_types.get(pos.account_code) in ("liability", "equity")
            equity_impact = -base if is_liability else base
            if equity_impact == Decimal("0"):
                continue
            desc = pos.description or M_("{currency} position", currency=pos.currency)
            if equity_impact < Decimal("0"):
                details.append(
                    PositionPnlDetail(
                        account_code=IMPAIRMENT_EXPENSE_ACCOUNT,
                        date=rate_date,
                        description=M_(
                            "Write-down {description} #{id}",
                            fr="Réduction de valeur {description} #{id}",
                            description=desc,
                            id=pos.id,
                        ),
                        debit=-equity_impact,
                        credit=Decimal("0"),
                        natural_amount=-equity_impact,
                        source="impairment",
                        position_id=pos.id,
                        currency=pos.currency,
                        native_amount=rem_end,
                    )
                )
            else:
                details.append(
                    PositionPnlDetail(
                        account_code=IMPAIRMENT_REVERSAL_ACCOUNT,
                        date=rate_date,
                        description=M_(
                            "Write-down reversal {description} #{id}",
                            fr="Reprise de réduction de valeur {description} #{id}",
                            description=desc,
                            id=pos.id,
                        ),
                        debit=Decimal("0"),
                        credit=equity_impact,
                        natural_amount=equity_impact,
                        source="impairment",
                        position_id=pos.id,
                        currency=pos.currency,
                        native_amount=rem_end,
                    )
                )
            imp_equity += equity_impact

    # --- C. residual revaluation → écarts de conversion (655/755) ---
    _residual(total - a_equity - b_equity - imp_equity)

    return details


def position_pnl_breakdown(
    conn: Connection,
    from_date: str,
    to_date: str,
) -> dict[str, Decimal]:
    """Per-account non-EUR P&L for one financial year, sourced solely from the
    position register and settlement anchors — never the year-end FXJ rate.

    Returns ``{account_code: amount}`` where ``amount`` is in each account's
    natural P&L direction (income: positive = gain; expense: positive = cost).
    The grand total (income amounts − expense amounts) equals

        Δ(net_position_carrying) − funding_into_positions

    i.e. the *entire* non-EUR contribution to the result.  Distribution:

    - **A. anchor flows** — every non-EUR class 6/7 line is valued at the EUR
      carrying movement of what it settles against (the residual that balances
      its entry in EUR: EUR legs at face, position legs at carrying), and
      attributed to its real account (6181, 7561, 752, …).
    - **B. realisations** — non-monetary disposals → 752/652, monetary → 655/755.
    - **C. residual revaluation** = total − A − B → 655/755 (pure rate effect on
      held balances).

    Net-neutral by construction: the total is fixed; only the per-account split
    differs from re-marking class 6/7 at the closing rate.

    Aggregated from :func:`position_pnl_details` — one cent-quantized atom per
    journal line / realisation / impairment / residual — so ledger rows built
    from the details reconcile to this breakdown exactly.
    """
    return pnl_breakdown_of(position_pnl_details(conn, from_date, to_date))


def pnl_breakdown_of(details) -> dict[str, Decimal]:
    """The per-account breakdown of a list of :class:`PositionPnlDetail` atoms.

    The one aggregation behind :func:`position_pnl_breakdown`, so a caller that
    already holds the details (``reports`` memoises them per year) derives the
    same breakdown without computing the register twice.
    """
    out: dict[str, Decimal] = {}
    for d in details:
        out[d.account_code] = out.get(d.account_code, Decimal("0")) + d.natural_amount
    return {k: v.quantize(Decimal("0.01")) for k, v in out.items() if v != 0}


# ---------------------------------------------------------------------------
# Detail view
# ---------------------------------------------------------------------------


def position_yearly_pnl(
    conn: Connection,
    position_id: int,
) -> list[PositionYearDetail]:
    """Carrying value and P&L of a single position, exercise by exercise."""
    pos = get_position(conn, position_id)
    if pos is None:
        raise KomptineError(f"Position {position_id} not found")

    closing = load_closing(conn)
    open_year = closing.year_of(pos.open_date)
    if pos.closed_date is not None:
        end_year = closing.year_of(pos.closed_date)
    else:
        import datetime

        end_year = closing.year_of(datetime.date.today().isoformat())

    years = list(range(open_year, end_year + 1))
    if not years:
        return []

    all_dates = {closing.end(y) for y in (open_year - 1, *years)}
    rates_by_date: dict[str, Decimal] = {}
    for rd in all_dates:
        loaded = _load_rates(conn, {pos.currency}, rd)
        if pos.currency in loaded:
            rates_by_date[rd] = loaded[pos.currency]

    results: list[PositionYearDetail] = []
    cumulative_pnl = Decimal("0")

    for year in years:
        rate_date = closing.end(year)
        rate = rates_by_date.get(rate_date)

        remaining = _remaining_at_date(conn, pos, rate_date)
        market = (remaining * rate).quantize(Decimal("0.01")) if rate is not None else None

        if rate is not None:
            carrying = position_carrying_value(
                remaining,
                pos.revaluation_rule,
                pos.cost_rate_eur,
                rate,
            )
        else:
            carrying = (remaining * pos.cost_rate_eur).quantize(Decimal("0.01"))

        # Prior year carrying.
        prior_date = closing.end(year - 1)
        prior_remaining = _remaining_at_date(conn, pos, prior_date)
        prior_rate = rates_by_date.get(prior_date)

        if year == open_year:
            prior_carrying = Decimal("0")
        elif prior_rate is not None:
            prior_carrying = position_carrying_value(
                prior_remaining,
                pos.revaluation_rule,
                pos.cost_rate_eur,
                prior_rate,
            )
        else:
            prior_carrying = (prior_remaining * pos.cost_rate_eur).quantize(Decimal("0.01"))

        period_pnl = carrying - prior_carrying

        if period_pnl != Decimal("0"):
            if pos.revaluation_rule == "impairment_only":
                pnl_account = (
                    IMPAIRMENT_EXPENSE_ACCOUNT
                    if period_pnl < Decimal("0")
                    else IMPAIRMENT_REVERSAL_ACCOUNT
                )
            else:
                pnl_account = FX_GAIN_ACCOUNT if period_pnl > Decimal("0") else FX_LOSS_ACCOUNT
        else:
            pnl_account = None

        cumulative_pnl += period_pnl

        results.append(
            PositionYearDetail(
                year=year,
                rate_eur=rate,
                market_value_eur=market,
                carrying_value_eur=carrying,
                period_pnl=period_pnl,
                pnl_account=pnl_account,
                cumulative_pnl=cumulative_pnl,
            )
        )

    return results


# ---------------------------------------------------------------------------
# Coverage check
# ---------------------------------------------------------------------------


def coverage_check(
    conn: Connection,
    as_of_date: str,
) -> list[dict]:
    """Compare position quantities against journal native amounts.

    Returns a list of mismatches: ``{account_code, currency, journal_qty,
    position_qty, delta}``.  Empty list means full coverage.
    """
    # Journal native amounts per (account, currency) on class 1-5.
    journal_rows = conn.execute(
        "SELECT jel.account_code, jel.original_currency AS currency, "
        "SUM(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)) AS net "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE jel.original_currency IS NOT NULL "
        "AND jel.original_currency != 'EUR' "
        "AND je.entry_date <= ? "
        "AND a.account_type IN ('asset', 'liability', 'equity') "
        "GROUP BY jel.account_code, jel.original_currency",
        (as_of_date,),
    ).fetchall()

    journal_map: dict[tuple[str, str], Decimal] = {}
    for r in journal_rows:
        key = (r["account_code"], r["currency"])
        journal_map[key] = abs(Decimal(str(r["net"]))).quantize(Decimal("0.00000001"))

    # Position remaining quantities per (account, currency).  EUR positions
    # are degenerate (no non-EUR exposure to cover) and excluded — the journal
    # side already counts only non-EUR balances.
    positions = [
        p
        for p in _active_positions(conn)
        if p.open_date <= as_of_date and (p.closed_date is None or p.closed_date > as_of_date)
    ]
    consumed = _consumed_by_position(conn, positions, as_of_date)
    pos_map: dict[tuple[str, str], Decimal] = {}
    for pos in positions:
        if pos.currency == "EUR":
            continue
        remaining = _remaining_with_consumed(pos, consumed, as_of_date)
        key = (pos.account_code, pos.currency)
        pos_map[key] = pos_map.get(key, Decimal("0")) + remaining

    all_keys = set(journal_map) | set(pos_map)
    mismatches = []
    for key in sorted(all_keys):
        j_qty = journal_map.get(key, Decimal("0"))
        p_qty = pos_map.get(key, Decimal("0"))
        delta = j_qty - p_qty
        if abs(delta) > Decimal("0.01"):
            mismatches.append(
                {
                    "account_code": key[0],
                    "currency": key[1],
                    "journal_qty": j_qty,
                    "position_qty": p_qty,
                    "delta": delta,
                }
            )

    return mismatches


# ---------------------------------------------------------------------------
# Compute helpers (for dashboard/detail views)
# ---------------------------------------------------------------------------


def compute_all_position_values(
    conn: Connection,
    as_of_date: str,
) -> dict[int, tuple[Decimal, Decimal, Decimal, Decimal]]:
    """Compute (market, carrying, impairment, period_pnl) for all open positions.

    Returns ``{position_id: (market, carrying, impairment, period_pnl)}``.
    """
    closing = load_closing(conn)
    period_year = closing.year_of(as_of_date)
    rate_date = closing.end(period_year)
    prior_rate_date = closing.end(period_year - 1)

    positions = [
        p
        for p in _active_positions(conn)
        if p.open_date <= as_of_date and (p.closed_date is None or p.closed_date > as_of_date)
    ]
    if not positions:
        return {}

    currencies = {p.currency for p in positions}
    current_rates = _load_rates(conn, currencies, rate_date)
    prior_rates = _load_rates(conn, currencies, prior_rate_date)
    consumed_now = _consumed_by_position(conn, positions, as_of_date)
    consumed_prior = _consumed_by_position(conn, positions, prior_rate_date)

    result: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    for pos in positions:
        if pos.currency not in current_rates:
            continue

        remaining = _remaining_with_consumed(pos, consumed_now, as_of_date)
        if remaining <= Decimal("0"):
            continue

        cur_rate = current_rates[pos.currency]
        market = (remaining * cur_rate).quantize(Decimal("0.01"))
        carrying = position_carrying_value(
            remaining,
            pos.revaluation_rule,
            pos.cost_rate_eur,
            cur_rate,
        )
        cost = (remaining * pos.cost_rate_eur).quantize(Decimal("0.01"))
        impairment = max(Decimal("0"), cost - carrying)

        # Period P&L = carrying change from prior year-end.
        prior_remaining = _remaining_with_consumed(pos, consumed_prior, prior_rate_date)
        prior_rate = prior_rates.get(pos.currency)
        if closing.year_of(pos.open_date) >= period_year:
            prior_carrying = Decimal("0")
        elif prior_rate is not None and prior_remaining > Decimal("0"):
            prior_carrying = position_carrying_value(
                prior_remaining,
                pos.revaluation_rule,
                pos.cost_rate_eur,
                prior_rate,
            )
        else:
            prior_carrying = (prior_remaining * pos.cost_rate_eur).quantize(Decimal("0.01"))

        pnl = carrying - prior_carrying

        result[pos.id] = (market, carrying, impairment, pnl)

    return result
