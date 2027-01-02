"""Foreign exchange rate management and year-end revaluation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from komptine.branding import display_name
from komptine.db import Connection
from komptine.exceptions import MissingRateError, ValidationError
from komptine.exercise import exercise_end, exercise_of, load_closing


@dataclass(frozen=True)
class ExchangeRate:
    """An exchange rate entry."""

    id: int
    from_currency: str
    to_currency: str
    rate_date: str
    rate: Decimal
    source: str | None


REPORTING_CURRENCY = "EUR"


def to_reporting_currency(
    amount: Decimal,
    currency: str,
    rate_date: str,
    conn: Connection,
) -> Decimal:
    """Convert an amount to the reporting currency at the rate of ``rate_date``, a closing date.

    This is the single conversion point for all FX operations.
    """
    if currency == REPORTING_CURRENCY:
        return amount

    row = conn.execute(
        "SELECT rate FROM exchange_rates "
        "WHERE from_currency = ? AND to_currency = ? AND rate_date = ?",
        (currency, REPORTING_CURRENCY, rate_date),
    ).fetchone()

    if row is None:
        raise MissingRateError(currency, rate_date)

    rate = Decimal(row["rate"])
    return (amount * rate).quantize(Decimal("0.01"))


def get_rate(
    conn: Connection,
    from_currency: str,
    to_currency: str,
    rate_date: str,
) -> Decimal:
    """Exchange rate effective on ``rate_date`` (nearest published on or before).

    Unlike :func:`to_reporting_currency`, which takes the rate of a closing date itself,
    this returns the most recent rate dated on or before ``rate_date`` — suitable
    for recognising a transaction at its own date (e.g. VAT at the invoice date,
    where ECB daily rates are seeded). Raises :class:`MissingRateError` when no
    rate on or before that date exists.
    """
    if from_currency == to_currency:
        return Decimal("1")

    row = conn.execute(
        "SELECT rate FROM exchange_rates "
        "WHERE from_currency = ? AND to_currency = ? AND rate_date <= ? "
        "ORDER BY rate_date DESC LIMIT 1",
        (from_currency, to_currency, rate_date),
    ).fetchone()

    if row is None:
        raise MissingRateError(from_currency, rate_date)

    return Decimal(row["rate"])


def _latest_locked_year(conn: Connection) -> int:
    """Rates through this year feed locked figures, including carried results."""
    from komptine.year_close import year_lock

    years = conn.execute(
        "SELECT year FROM year_snapshots WHERE superseded_at IS NULL "
        "UNION SELECT year FROM annual_filings WHERE bnb_filed_at IS NOT NULL"
    ).fetchall()
    return max((r["year"] for r in years if year_lock(conn, r["year"]) is not None), default=0)


def set_rate(
    conn: Connection,
    from_currency: str,
    to_currency: str,
    rate_date: str,
    rate: Decimal,
    source: str | None = None,
) -> ExchangeRate:
    """Insert or update an exchange rate.

    A closed or BNB-filed year keeps its own and earlier rates: prior carrying,
    nearest-prior lookups and cumulative results all feed its figures. Through
    the latest locked year a rate may be written again with the same value,
    never added or changed (YearClosedError).
    """
    from komptine.exceptions import YearClosedError

    if rate <= Decimal("0"):
        msg = f"Rate must be positive, got {rate}"
        raise ValidationError(msg)

    # Upsert
    existing = conn.execute(
        "SELECT id, rate FROM exchange_rates "
        "WHERE from_currency = ? AND to_currency = ? AND rate_date = ?",
        (from_currency, to_currency, rate_date),
    ).fetchone()
    unchanged = existing is not None and Decimal(str(existing["rate"])) == rate
    if not unchanged:
        locked_year = _latest_locked_year(conn)
        if exercise_of(conn, rate_date) <= locked_year:
            raise YearClosedError(locked_year)

    if existing:
        conn.execute(
            "UPDATE exchange_rates SET rate = ?, source = ? WHERE id = ?",
            (str(rate), source, existing["id"]),
        )
        conn.commit()
        return ExchangeRate(
            id=existing["id"],
            from_currency=from_currency,
            to_currency=to_currency,
            rate_date=rate_date,
            rate=rate,
            source=source,
        )

    cursor = conn.execute(
        "INSERT INTO exchange_rates "
        "(from_currency, to_currency, rate_date, rate, source) "
        "VALUES (?, ?, ?, ?, ?)",
        (from_currency, to_currency, rate_date, str(rate), source),
    )
    conn.commit()
    return ExchangeRate(
        id=cursor.lastrowid,
        from_currency=from_currency,
        to_currency=to_currency,
        rate_date=rate_date,
        rate=rate,
        source=source,
    )


_RATE_PRECISION = Decimal("0.00000001")


def set_yearly_reporting_rates(
    conn: Connection,
    year: int,
    eur_usd: Decimal,
    btc_usd: Decimal | None = None,
    source: str = "manual",
) -> None:
    """Store the rates of a fiscal year's closing date.

    The source-of-truth rates (EUR→USD, and optionally BTC→USD) are saved
    verbatim.  Derived X→EUR rates are computed and also saved so
    :func:`to_reporting_currency` works with a single multiplication:

    - ``USD→EUR`` = ``1 / eur_usd``
    - ``BTC→EUR`` = ``btc_usd / eur_usd`` (when BTC rate given)
    """
    if eur_usd <= Decimal("0"):
        raise ValidationError("eur_usd must be positive")
    rate_date = exercise_end(conn, year)

    set_rate(conn, "EUR", "USD", rate_date, eur_usd, source)
    usd_eur = (Decimal(1) / eur_usd).quantize(_RATE_PRECISION)
    set_rate(
        conn,
        "USD",
        "EUR",
        rate_date,
        usd_eur,
        f"{source} (derived from EUR/USD)",
    )

    if btc_usd is not None:
        if btc_usd <= Decimal("0"):
            raise ValidationError("btc_usd must be positive")
        set_rate(conn, "BTC", "USD", rate_date, btc_usd, source)
        btc_eur = (btc_usd / eur_usd).quantize(_RATE_PRECISION)
        set_rate(
            conn,
            "BTC",
            "EUR",
            rate_date,
            btc_eur,
            f"{source} (derived from BTC/USD and EUR/USD)",
        )


#: The ECB's euro foreign exchange reference rate for the US dollar (USD per EUR) on the
#: last publication day of each year: public reference data, the same for every company.
#: No market price is shipped: a crypto-asset's year-end rate is the company's own to
#: record (``set_yearly_reporting_rates``, ``komptine fx set-year-end``).
ECB_YEAR_END_EUR_USD: dict[int, Decimal] = {
    2021: Decimal("1.1326"),
    2022: Decimal("1.0666"),
    2023: Decimal("1.105"),
    2024: Decimal("1.0389"),
    2025: Decimal("1.175"),
}


def seed_known_year_end_rates(conn: Connection) -> int:
    """Seed the ECB's year-end EUR/USD rates komptine ships where they are missing.

    Stores each year's EUR/USD and the USD/EUR derived from it
    (:data:`ECB_YEAR_END_EUR_USD`). A year is seeded only when the company holds
    neither of those two year-end rates and the year is after every closed or
    BNB-filed year: a company's own rates are never overwritten, and a locked
    year keeps the historical rates its figures depend on.

    Returns the number of years seeded; a second run seeds none. Those rates are of
    31 December: a company closing on another date is refused, and told what to record.
    """
    closing = load_closing(conn)
    if not closing.is_calendar:
        raise ValidationError(
            f"the ECB year-end rates {display_name()} ships are those of 31 December: for a "
            f"financial year closing on {closing.month_day}, record the rate of each closing "
            "date (komptine fx set-yearly) or import the ECB's daily rates (komptine fx "
            "import-ecb)"
        )
    locked_year = _latest_locked_year(conn)
    seeded = 0
    for year, eur_usd in ECB_YEAR_END_EUR_USD.items():
        if year <= locked_year:
            continue
        held = conn.execute(
            "SELECT 1 FROM exchange_rates WHERE rate_date = ? AND "
            "from_currency || '/' || to_currency IN ('EUR/USD', 'USD/EUR')",
            (f"{year}-12-31",),
        ).fetchone()
        if held:
            continue
        set_yearly_reporting_rates(conn, year, eur_usd, source="komptine seed")
        seeded += 1
    return seeded


@dataclass(frozen=True)
class CurrencyBalanceRow:
    """Year-end balance for one currency on one side of the balance sheet."""

    currency: str
    assets: Decimal
    assets_eur: Decimal
    liabilities: Decimal
    liabilities_eur: Decimal


def balance_by_currency(conn: Connection, year: int) -> list[CurrencyBalanceRow]:
    """Compute year-end balances grouped by currency, split asset vs liability.

    Equity accounts are grouped with liabilities (standard accounting identity).
    Returns one row per currency with non-zero exposure.
    """
    as_of = exercise_end(conn, year)

    rows = conn.execute(
        "SELECT COALESCE(jel.original_currency, 'EUR') AS ccy, "
        "a.account_type, "
        "SUM(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)) AS balance "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE je.entry_date <= ? "
        "AND a.account_type IN ('asset', 'liability', 'equity') "
        "GROUP BY COALESCE(jel.original_currency, 'EUR'), a.account_type "
        "HAVING ABS(balance) > 0.005 "
        "ORDER BY ccy, a.account_type",
        (as_of,),
    ).fetchall()

    # Build {currency: {side: balance}} map
    agg: dict[str, dict[str, Decimal]] = {}
    for r in rows:
        ccy = r["ccy"]
        if ccy not in agg:
            agg[ccy] = {"assets": Decimal("0"), "liabilities": Decimal("0")}
        bal = Decimal(str(r["balance"]))
        if r["account_type"] == "asset":
            agg[ccy]["assets"] += bal
        else:
            agg[ccy]["liabilities"] += bal

    # Convert to EUR where needed
    rates: dict[str, Decimal] = {}
    for ccy in agg:
        if ccy == REPORTING_CURRENCY:
            rates[ccy] = Decimal("1")
        else:
            rate_row = conn.execute(
                "SELECT rate FROM exchange_rates "
                "WHERE from_currency = ? AND to_currency = ? AND rate_date = ?",
                (ccy, REPORTING_CURRENCY, as_of),
            ).fetchone()
            if rate_row is None:
                raise MissingRateError(ccy, as_of)
            rates[ccy] = Decimal(rate_row["rate"])

    results: list[CurrencyBalanceRow] = []
    for ccy in sorted(agg, key=lambda c: (c != "EUR", c)):
        d = agg[ccy]
        rate = rates[ccy]
        results.append(
            CurrencyBalanceRow(
                currency=ccy,
                assets=d["assets"].quantize(Decimal("0.01")),
                assets_eur=(d["assets"] * rate).quantize(Decimal("0.01")),
                liabilities=d["liabilities"].quantize(Decimal("0.01")),
                liabilities_eur=(d["liabilities"] * rate).quantize(Decimal("0.01")),
            )
        )

    return results


def list_rates(
    conn: Connection,
    year: int | None = None,
) -> list[ExchangeRate]:
    """List exchange rates, optionally filtered by year."""
    query = "SELECT id, from_currency, to_currency, rate_date, rate, source FROM exchange_rates"
    params: list = []
    if year is not None:
        query += " WHERE rate_date LIKE ?"
        params.append(f"{year}-%")
    query += " ORDER BY rate_date, from_currency"

    rows = conn.execute(query, params).fetchall()
    return [
        ExchangeRate(
            id=r["id"],
            from_currency=r["from_currency"],
            to_currency=r["to_currency"],
            rate_date=r["rate_date"],
            rate=Decimal(r["rate"]),
            source=r["source"],
        )
        for r in rows
    ]


def import_ecb_csv(
    conn: Connection,
    path: str,
    *,
    currencies: set[str] | None = None,
    since: str | None = None,
) -> dict:
    """Import the ECB ``eurofxref-hist.csv`` full daily history (all currencies).

    The CSV (one row per day, one column per currency, quotes = CURRENCY per
    1 EUR, ``N/A`` for unpublished) is inverted into the stored
    ``from_currency`` -> EUR convention, exactly like :func:`import_ecb_sdmx`.
    ``currencies`` restricts the import (e.g. only the currencies documents
    actually carry); ``since`` drops observations before that ISO date (the
    file reaches back to 1999 — the books need nothing before the first
    exercise, and every rate consumer must stay bounded).
    Default imports every column and every day. Bulk-upserted in chunks.
    """
    import csv as _csv
    from decimal import Decimal, InvalidOperation

    rows: list[tuple[str, str, str, str, str]] = []
    seen: set[str] = set()
    with open(path, newline="", encoding="utf-8") as fh:
        reader = _csv.DictReader(fh)
        for line in reader:
            day = (line.get("Date") or "").strip()
            if not day or (since and day < since):
                continue
            for ccy, value in line.items():
                ccy = (ccy or "").strip()
                if not ccy or ccy == "Date" or (currencies and ccy not in currencies):
                    continue
                value = (value or "").strip()
                if not value or value.upper() == "N/A":
                    continue
                try:
                    rate = (Decimal("1") / Decimal(value)).quantize(Decimal("1E-12"))
                except (InvalidOperation, ZeroDivisionError):
                    continue
                rows.append((ccy, "EUR", day, str(rate), "ecb"))
                seen.add(ccy)
    if not rows:
        msg = f"{path}: no usable Date/currency observations (not eurofxref-hist.csv?)"
        raise ValidationError(msg)
    left_out = _bulk_upsert_rates(conn, rows)
    days = sorted(r[2] for r in rows)
    return {
        "rows": len(rows) - left_out,
        "closed_year_rows": left_out,
        "currencies": sorted(seen),
        "first": days[0],
        "last": days[-1],
    }


def _bulk_upsert_rates(conn: Connection, rows: list[tuple[str, str, str, str, str]]) -> int:
    """Upsert rows after the latest closed or BNB-filed year.

    Returns the number of rows left out: locked figures keep their historical
    rates, whatever the file says.
    """
    locked_year = _latest_locked_year(conn)
    closing = load_closing(conn)
    kept = [r for r in rows if closing.year_of(r[2]) > locked_year]
    left_out = len(rows) - len(kept)
    rows = kept
    chunk_size = 400
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i : i + chunk_size]
        placeholders = ", ".join(["(?, ?, ?, ?, ?)"] * len(chunk))
        conn.execute(
            "INSERT INTO exchange_rates (from_currency, to_currency, rate_date, rate, source) "  # noqa: S608
            f"VALUES {placeholders} "
            "ON CONFLICT(from_currency, to_currency, rate_date) "
            "DO UPDATE SET rate = excluded.rate, source = excluded.source",
            [p for row in chunk for p in row],
        )
    conn.commit()
    return left_out


def import_ecb_sdmx(conn: Connection, path: str) -> dict:
    """Import an ECB SDMX-ML CompactData FX history file (e.g. ``data/usd.xml``).

    The ECB publishes euro *reference* rates quoted as CURRENCY per 1 EUR
    (``CURRENCY_DENOM="EUR"``, e.g. USD 1.1789); ``exchange_rates`` stores the
    inverse convention (``from_currency`` -> EUR, e.g. USD->EUR 0.8482), so each
    observation is inverted on import. Rows are bulk-upserted in chunks (a
    per-row upsert would take ~20 min against the remote DB for a 27-year daily
    history); existing rows for the same (from, to, date) are overwritten with
    the ECB value. Works for any currency the file carries.

    Returns ``{"rows": n, "closed_year_rows": n, "currencies": [...], "first": date,
    "last": date}``: rows through the latest closed or filed year are left out
    and counted, including earlier open years.
    """
    import xml.etree.ElementTree as ET
    from decimal import Decimal

    tree = ET.parse(path)
    rows: list[tuple[str, str, str, str, str]] = []
    currencies: set[str] = set()
    for node in tree.iter():
        if node.tag.rsplit("}", 1)[-1] != "Series":
            continue
        ccy = node.get("CURRENCY")
        if not ccy or node.get("CURRENCY_DENOM") != "EUR":
            continue
        for obs in node:
            if obs.tag.rsplit("}", 1)[-1] != "Obs":
                continue
            day = obs.get("TIME_PERIOD")
            value = obs.get("OBS_VALUE")
            if not day or not value:
                continue
            rate = (Decimal("1") / Decimal(value)).quantize(Decimal("1E-12"))
            rows.append((ccy, "EUR", day, str(rate), "ecb"))
            currencies.add(ccy)

    if not rows:
        msg = f"{path}: no EUR-denominated Series/Obs found (not an ECB SDMX file?)"
        raise ValidationError(msg)

    left_out = _bulk_upsert_rates(conn, rows)
    days = sorted(r[2] for r in rows)
    return {
        "rows": len(rows) - left_out,
        "closed_year_rows": left_out,
        "currencies": sorted(currencies),
        "first": days[0],
        "last": days[-1],
    }
