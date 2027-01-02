"""Web dashboard: financial reports, document links and the year-end pages."""

from __future__ import annotations

import contextlib
import datetime
import html
import json
import re
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from komptine import branding, i18n
from komptine.branding import display_name, session_cookie, year_cookie
from komptine.company import is_sole_proprietor
from komptine.db import (
    Connection,
    OperationalError,
    RenderCacheConnection,
    get_connection,
    sql_cents,
    sql_money_sum,
)
from komptine.exercise import exercise_end, exercise_start, load_closing
from komptine.i18n import N_
from komptine.utils import export_file, export_response

if TYPE_CHECKING:
    from komptine.accounts import DocExemptInfo

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_STATIC_DIR = Path(__file__).parent / "static"
templates = Jinja2Templates(
    directory=str(_TEMPLATES_DIR), context_processors=[i18n.template_context]
)
branding.install(templates.env)
i18n.install(templates.env)

_CSS_VERSION = str(
    max(
        int((_STATIC_DIR / "style.css").stat().st_mtime),
        int((_STATIC_DIR / "ledger.css").stat().st_mtime),
        int((_STATIC_DIR / "app.js").stat().st_mtime),
    )
)

try:
    _GIT_COMMIT = subprocess.check_output(
        ["git", "rev-parse", "--short=7", "HEAD"],
        cwd=Path(__file__).parent,
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()
except Exception:
    _GIT_COMMIT = ""


def _t(request: Request, message: str, /, *, ctx: str | None = None, **values: object) -> str:
    """``message`` in the language of the request's page (:func:`komptine.i18n.translate`)."""
    return i18n.translate(i18n.request_language(request), message, ctx=ctx, **values)


def _localized(request: Request, data: object) -> object:
    """``data`` for a page's script, every engine message in it in the page's language."""
    return i18n.localize_data(i18n.request_language(request), data)


# Register custom Jinja2 filters
def _money_filter(v: object) -> str:
    """Format a value as a money string with thousand separators."""
    d = v if isinstance(v, Decimal) else Decimal(str(v))
    return f"{d:,.2f}"


def _euros_filter(v: object) -> str:
    """Format a value as a European-style money string (spaces as thousands separator)."""
    if v is None:
        return "—"
    d = v if isinstance(v, Decimal) else Decimal(str(v))
    formatted = f"{abs(d):,.2f}".replace(",", " ")
    return f"({formatted})" if d < 0 else formatted


def _euros_full_filter(v: object) -> str:
    """Like _euros_filter but preserves significant decimals beyond 2 (e.g. BTC)."""
    if v is None:
        return "—"
    d = v if isinstance(v, Decimal) else Decimal(str(v))
    _sign, _digits, exponent = d.as_tuple()
    dec_places = max(2, -exponent if exponent < 0 else 0)
    formatted = f"{abs(d):,.{dec_places}f}".replace(",", " ")
    return f"({formatted})" if d < 0 else formatted


_CURRENCY_SYMBOLS = {
    "EUR": "€",
    "USD": "$",
    "GBP": "£",
    "CHF": "CHF",
    "JPY": "¥",
    "SEK": "kr",
    "NOK": "kr",
    "DKK": "kr",
    "PLN": "zł",
    "CZK": "Kč",
}


def _currency_symbol(code: str) -> str:
    """Return the display symbol for a currency code."""
    return _CURRENCY_SYMBOLS.get(code, code)


def _filesize_filter(value: int | None) -> str:
    """Format bytes as human-readable size."""
    if value is None:
        return "—"
    v = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(v) < 1024:
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} TB"


def _format_vat(raw: str) -> str:
    """Format a stored VAT number for display: core digits only (e.g. 123456789)."""
    from komptine.utils import VatNumber

    vn = VatNumber.parse(raw)
    return vn.canonical if vn else raw


templates.env.filters["money"] = _money_filter
templates.env.filters["euros"] = _euros_filter
templates.env.filters["euros_full"] = _euros_full_filter
templates.env.filters["currency_symbol"] = _currency_symbol
templates.env.filters["filesize"] = _filesize_filter
templates.env.filters["format_vat"] = _format_vat

router = APIRouter(prefix="/dashboard", include_in_schema=False)


def _conn(request: Request) -> Connection:
    """Get a render-scoped DB connection for one dashboard request.

    Wraps the request's Turso connection in a :class:`RenderCacheConnection` so
    that the many identical SELECTs a single report render issues are served
    from an in-memory cache instead of repeated ~85 ms network round-trips.
    The wrapper is per-request (never shared) and flushes its cache on any
    write, so POST handlers still read their own writes correctly.
    """
    return RenderCacheConnection(get_connection())


def _available_years(conn: Connection) -> list[int]:
    """Get the exercises that have any data (journal entries or bank transactions)."""
    closing = load_closing(conn)
    rows = conn.execute(
        f"SELECT DISTINCT {closing.sql_year('entry_date')} AS year "
        "FROM journal_entries "
        "UNION "
        f"SELECT DISTINCT {closing.sql_year('tx_date')} AS year "
        "FROM bank_transactions "
        "ORDER BY year DESC"
    ).fetchall()
    years = [r["year"] for r in rows]
    if not years:
        years = [closing.year_of(datetime.date.today().isoformat())]
    return years


def _bank_account_names(conn: Connection) -> dict[tuple[str, str], str]:
    """Get a mapping of (IBAN, currency) → label from bank_accounts table."""
    result: dict[tuple[str, str], str] = {}
    rows = conn.execute(
        "SELECT iban, currency, label FROM bank_accounts WHERE label IS NOT NULL"
    ).fetchall()
    for r in rows:
        if r["label"]:
            result[(r["iban"], r["currency"])] = r["label"]
    return result


def _company_name(conn: Connection) -> str:
    """Get the company name from the database, or a default."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
    return row["value"] if row else display_name()


def _legal_form(conn: Connection) -> str:
    """BNB model for a company eligible for annual accounts."""
    row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    if row and row["value"] in ("kap", "app"):
        return row["value"]
    return "kap"


def _require_corporate(request: Request, conn: Connection) -> None:
    """Reject direct links, downloads and form submissions before reading filing data."""
    from fastapi import HTTPException

    if is_sole_proprietor(conn):
        raise HTTPException(409, _t(request, "This page is unavailable for sole proprietors."))


def _base_context(
    conn: Connection,
    request: Request,
    active: str,
) -> dict:
    """Build the shared template context (company, year, years, active)."""
    year, years = _get_year(request, conn)
    from komptine.auth import (
        get_authenticated_user,
        is_fiscaliste,
        is_superuser,
    )

    auth_user = get_authenticated_user(request)

    closing = load_closing(conn)

    def first_day(of: int | str) -> str:
        """The first day of an exercise, for a page's dates and links."""
        return closing.start(int(of)) if str(of).isdigit() else f"{of}-01-01"

    def last_day(of: int | str) -> str:
        """The closing date of an exercise, for a page's dates and links."""
        return closing.end(int(of)) if str(of).isdigit() else f"{of}-12-31"

    return {
        "first_day": first_day,
        # MM-DD when the company closes on another date than 31 December, else None.
        "other_closing": None if closing.is_calendar else closing.month_day,
        "last_day": last_day,
        "company": _company_name(conn),
        "sole_proprietor": is_sole_proprietor(conn),
        "year": year,
        "years": years,
        "active": active,
        "zero": Decimal("0"),
        "auth_user": auth_user,
        "is_superuser": is_superuser(auth_user),
        "is_fiscaliste": is_fiscaliste(auth_user),
        "css_version": _CSS_VERSION,
        "git_commit": _GIT_COMMIT,
    }


def _kept_year(conn: Connection) -> int:
    """The year the dashboard opens on when none is chosen.

    In local mode (a workspace `komptine setup` created, its books kept with the playbook)
    the year being kept, :func:`komptine.doctor.busiest_open_year` — not the latest year with
    data: the first statement of the next year is imported to close a year, so its few
    movements would otherwise open the dashboard on an empty year. Not
    :func:`komptine.doctor.default_year`: its pending year end applies to the playbook.

    Every other company keeps the rule it always had, the latest year with data
    (``_available_years``, the current year when there is none): its years are closed
    outside komptine, so the open year with the most movements can lie years back.
    """
    from komptine.db import is_local

    if is_local():
        from komptine.doctor import busiest_open_year

        return busiest_open_year(conn, datetime.date.today())
    return _available_years(conn)[0]


def _get_year(request: Request, conn: Connection) -> tuple[int | str, list[int]]:
    """Parse the year query param and return (year, available_years).

    Priority: query param > cookie > the year being kept (:func:`_kept_year`).
    Only the query param can set "all" (cookie never stores it).
    """
    years = _available_years(conn)
    raw = request.query_params.get("year")
    if raw == "all":
        year: int | str = "all"
    else:
        if raw is None:
            raw = request.cookies.get(year_cookie())
        try:
            year = int(raw) if raw is not None else _kept_year(conn)
        except ValueError:
            year = _kept_year(conn)
        if year not in years:
            years = sorted(set(years + [year]), reverse=True)
    return year, years


# ---------------------------------------------------------------------------
# Document linking query
# ---------------------------------------------------------------------------


@dataclass
class LinkedDocument:
    """A document with its journal entry and allocation links."""

    id: str
    document_date: str
    supplier_or_customer: str
    document_number: str
    document_type: str
    amount_incl_vat: Decimal
    currency: str
    status: str  # matched, partial, booked, unmatched
    journal_entries: list[dict]
    allocations: list[dict]
    vat_lines: list[dict]
    duplicate_of: str | None
    has_file: bool = False
    source_file: str = ""
    file_key: str = ""
    filename: str = ""
    structured_comm: str = ""
    supplier_vat: str = ""
    entity_id: int | None = None
    # Total already explained: allocations + entry_document_links (coverage page).
    allocated_total: Decimal = Decimal("0")
    not_invoice_or_assimilated: bool = False


def _get_linked_documents(
    conn: Connection,
    year: int,
    doc_filter: str = "all",
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[LinkedDocument]:
    """Query documents for a year with their journal entry and allocation links."""
    if from_date is None:
        from_date = exercise_start(conn, year)
    if to_date is None:
        to_date = exercise_end(conn, year)

    # Base document query with optional type filter
    type_clause = ""
    if doc_filter == "purchase":
        type_clause = "AND d.document_type = 'purchase_invoice'"
    elif doc_filter == "sale":
        type_clause = "AND d.document_type = 'sale_invoice'"
    elif doc_filter == "credit_note":
        type_clause = (
            "AND d.document_type IN ('credit_note_purchase_reversal', 'credit_note_sale_reversal')"
        )

    docs = conn.execute(
        "SELECT d.id, d.document_date, d.supplier_or_customer, d.document_number, "
        "d.document_type, d.amount_incl_vat, d.currency, d.duplicate_of, d.file_key, "
        "d.source_file, d.structured_comm, d.supplier_vat, d.entity_id, "
        "d.not_invoice_or_assimilated, e.name AS entity_name, "
        "df.filename AS file_filename "
        "FROM documents d "
        "LEFT JOIN entities e ON e.id = d.entity_id "
        "LEFT JOIN document_files df ON df.id = d.file_key "
        "WHERE d.is_void = 0 AND d.document_date >= ? AND d.document_date <= ? "
        f"{type_clause} "
        "ORDER BY d.created_at DESC, d.id DESC",
        (from_date, to_date),
    ).fetchall()

    doc_ids = [r["id"] for r in docs]
    if not doc_ids:
        return []

    # Batch-fetch journal entry links via allocations
    placeholders = ",".join("?" for _ in doc_ids)
    je_rows = conn.execute(
        "SELECT DISTINCT a.document_id, je.id as entry_id, je.entry_date, "
        "je.journal_code, je.description "
        "FROM allocations a "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        f"WHERE a.document_id IN ({placeholders})",
        doc_ids,
    ).fetchall()

    je_by_doc: dict[str, list[dict]] = defaultdict(list)
    seen_entries: set[tuple[str, int]] = set()
    for r in je_rows:
        key = (r["document_id"], r["entry_id"])
        if key not in seen_entries:
            seen_entries.add(key)
            je_by_doc[r["document_id"]].append(
                {
                    "entry_id": r["entry_id"],
                    "entry_date": r["entry_date"],
                    "journal_code": r["journal_code"],
                    "description": r["description"],
                }
            )

    # Batch-fetch allocation links with bank transaction details
    alloc_rows = conn.execute(
        "SELECT a.document_id, a.bank_transaction_id as bank_tx_id, a.allocated_amount, "
        "bt.tx_date, bt.counterparty_name, bt.amount as tx_amount "
        "FROM allocations a "
        "LEFT JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        f"WHERE a.document_id IN ({placeholders})",
        doc_ids,
    ).fetchall()

    alloc_by_doc: dict[str, list[dict]] = defaultdict(list)
    for r in alloc_rows:
        alloc_by_doc[r["document_id"]].append(
            {
                "bank_tx_id": r["bank_tx_id"],
                "amount": Decimal(str(r["allocated_amount"])),
                "tx_date": r["tx_date"],
                "counterparty": r["counterparty_name"] or "",
                "tx_amount": r["tx_amount"],
            }
        )

    # Batch-fetch entry_document_links
    edl_rows = conn.execute(
        "SELECT document_id, allocated_amount "
        f"FROM entry_document_links WHERE document_id IN ({placeholders})",
        doc_ids,
    ).fetchall()
    edl_by_doc: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    for r in edl_rows:
        edl_by_doc[r["document_id"]] += Decimal(str(r["allocated_amount"]))

    # Batch-fetch VAT lines
    vat_rows = conn.execute(
        "SELECT document_id, vat_rate, base_amount, vat_amount, vat_grid_code "
        f"FROM document_vat_lines WHERE document_id IN ({placeholders})",
        doc_ids,
    ).fetchall()

    vat_by_doc: dict[str, list[dict]] = defaultdict(list)
    for r in vat_rows:
        vat_by_doc[r["document_id"]].append(
            {
                "rate": r["vat_rate"],
                "base": r["base_amount"],
                "vat": r["vat_amount"],
                "grid": r["vat_grid_code"],
            }
        )

    # Build results
    results = []
    for d in docs:
        doc_id = d["id"]
        entries = je_by_doc.get(doc_id, [])
        allocs = alloc_by_doc.get(doc_id, [])
        edl_total = edl_by_doc.get(doc_id, Decimal("0"))

        allocated_total = sum((Decimal(str(a["amount"])) for a in allocs), Decimal("0")) + edl_total
        if allocs or edl_total > Decimal("0"):
            doc_ccy = d["currency"] or "EUR"
            if doc_ccy != "EUR":
                status = "matched"
            else:
                doc_abs = abs(Decimal(str(d["amount_incl_vat"])))
                status = "matched" if allocated_total >= doc_abs else "partial"
        elif entries:
            status = "booked"
        else:
            status = "unmatched"

        if doc_filter == "unmatched" and status != "unmatched":
            continue
        if doc_filter == "matched" and status != "matched":
            continue
        if doc_filter == "not_matched" and status == "matched":
            continue

        results.append(
            LinkedDocument(
                id=doc_id,
                document_date=d["document_date"],
                supplier_or_customer=d["entity_name"] or d["supplier_or_customer"],
                document_number=d["document_number"],
                document_type=d["document_type"],
                amount_incl_vat=Decimal(str(d["amount_incl_vat"])),
                currency=d["currency"] or "EUR",
                status=status,
                journal_entries=entries,
                allocations=allocs,
                vat_lines=vat_by_doc.get(doc_id, []),
                duplicate_of=d["duplicate_of"],
                has_file=bool(d["file_key"]),
                source_file=d["source_file"] or "",
                file_key=d["file_key"] or "",
                filename=d["file_filename"] or "",
                structured_comm=d["structured_comm"] or "",
                supplier_vat=d["supplier_vat"] or "",
                entity_id=d["entity_id"],
                allocated_total=allocated_total,
                not_invoice_or_assimilated=bool(d["not_invoice_or_assimilated"]),
            )
        )

    return results


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def dashboard_index(request: Request):
    """Render the Overview home page, or redirect fiscaliste to annual accounts."""
    from komptine.auth import get_authenticated_user, is_fiscaliste
    from komptine.doctor import diagnose
    from komptine.reports import profit_and_loss
    from komptine.vat_filing import filing_mode

    user = get_authenticated_user(request)
    if is_fiscaliste(user):
        return RedirectResponse(url="/dashboard/pnl", status_code=302)

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "home")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]
        ctx["year"] = year

        # Empty books compute too (zero figures, step 00 next): an error here is a real
        # one and surfaces, as it does on the pages these figures come from.
        ctx["pnl"] = profit_and_loss(conn, exercise_start(conn, year), exercise_end(conn, year))
        ctx["diagnosis"] = diagnose(conn, year, today=datetime.date.today(), linked_conn=None)
        ctx["vat_filing_mode"] = filing_mode(conn)

        # Quick actionable counts for the selected year
        year_start = exercise_start(conn, year)
        year_end = exercise_end(conn, year)
        tx_rows = conn.execute(
            _BANK_TX_BASE_SQL + "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
            "GROUP BY bt.id ORDER BY bt.tx_date, bt.id",
            [year_start, year_end],
        ).fetchall()
        from komptine.accounts import get_doc_exempt_info

        enriched = _enrich_bank_txs(tx_rows, _bank_account_names(conn), get_doc_exempt_info(conn))
        undocumented_tx = sum(
            1 for tx in enriched if tx["doc_status"] in ("Undocumented", "Partial")
        )
        unbooked_tx = sum(1 for tx in enriched if not tx["target_account"])

        unmatched_docs = conn.execute(
            "SELECT COUNT(*) AS n FROM documents d "
            "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
            "AND d.duplicate_of IS NULL "
            "AND d.document_date >= ? AND d.document_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM allocations a WHERE a.document_id = d.id) "
            "AND NOT EXISTS (SELECT 1 FROM entry_document_links e WHERE e.document_id = d.id)",
            (year_start, year_end),
        ).fetchone()["n"]

        documents_in_year = conn.execute(
            "SELECT COUNT(*) AS n FROM documents "
            "WHERE is_void = 0 AND document_date >= ? AND document_date <= ?",
            (year_start, year_end),
        ).fetchone()["n"]

        pending_addressee = conn.execute(
            "SELECT COUNT(*) AS n FROM documents "
            "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 "
            "AND addressee_entity_id IS NULL",
        ).fetchone()["n"]

        unparsed_files = conn.execute(
            "SELECT COUNT(*) AS n FROM document_files df "
            "WHERE df.skip_parse = 0 "
            "AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.id = df.id)",
        ).fetchone()["n"]

        has_tasks = bool(
            undocumented_tx
            or unmatched_docs
            or unbooked_tx
            or pending_addressee
            or (ctx["is_superuser"] and unparsed_files)
        )
        ctx["counts"] = {
            "undocumented_tx": undocumented_tx,
            "unbooked_tx": unbooked_tx,
            "unmatched_docs": unmatched_docs,
            "pending_addressee": pending_addressee,
            "unparsed_files": unparsed_files,
            "has_tasks": has_tasks,
            # Nothing of the year imported yet: not « all clear », but where to start.
            "empty_year": not enriched and not documents_in_year,
        }
        return templates.TemplateResponse(request, "home.html", context=ctx)
    finally:
        conn.close()


@router.get("/balance-sheet", response_class=HTMLResponse)
def dashboard_balance_sheet(request: Request):
    """Render the balance sheet for a given year."""
    from komptine.reports import compte_courant_by_currency, filed_balance_sheet

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "balance-sheet")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]
        year_end = exercise_end(conn, year)
        ctx["bs"] = filed_balance_sheet(conn, year_end)
        ctx["cc_rows"] = compte_courant_by_currency(conn, year_end)
        return templates.TemplateResponse(request, "balance_sheet.html", context=ctx)
    finally:
        conn.close()


def _parse_fy_start(conn: Connection, request: Request, year: int) -> str | None:
    """Resolve the ``fy_start`` query param to the first day of that year, or None.

    A long first exercise is opened by passing ``fy_start=YYYY`` — **a year,
    nothing else**.  The day is the closing date's (1 January unless the company
    closes on another one): the year-group model (``company_info.pnl_year_groups``)
    is whole-year granular, so a mid-year start has no meaning in the accounts and would
    silently disagree with every other view (Cadre I, the by-year matrix, the
    XBRL contexts).  A full date would be pasted into ``f"{fy_start}-01-01"``,
    producing the malformed ``2018-10-01-01-01`` which, compared as TEXT
    against ISO dates, sorts just after ``2018-10-01`` and starts the period a
    day late; only a year is accepted.

    Anything that is not four digits is a 400 — no coercion, no guessing.
    """
    from fastapi import HTTPException

    raw = (request.query_params.get("fy_start") or "").strip()
    if not raw:
        return None
    if not re.fullmatch(r"\d{4}", raw):
        raise HTTPException(
            400,
            f"Invalid fy_start {raw!r} — expected a year (YYYY). A fiscal exercise "
            "starts on 1 January, or the day after the company's closing date.",
        )
    if int(raw) > year:
        raise HTTPException(400, f"fy_start {raw} is after {year} — the period would be empty.")
    return exercise_start(conn, int(raw))


def _fy_start_link_year(conn: Connection, from_date: str, year: int) -> int | None:
    """The ``fy_start=YYYY`` a template must emit to reproduce ``from_date``.

    Templates link between pages by re-emitting the range start, and
    :func:`_parse_fy_start` accepts four digits and nothing else — so a link
    carrying the RESOLVED date (``fy_start=2018-01-01``) is a 400 on the app's
    own navigation (on a company with a merged first exercise it
    fired with no user input at all, the range being auto-derived).  None when
    the range is the plain calendar year and no parameter is needed.
    """
    start_year = load_closing(conn).year_of(from_date)
    return start_year if start_year != year else None


@router.get("/pnl", response_class=HTMLResponse)
def dashboard_pnl(request: Request):
    """Render the income statement for a given year.

    A long first exercise (``company_info.pnl_year_groups``) is ONE income
    statement spanning its member years, and its tax lands on the end year.
    So the range is derived from ``exercise_for_year`` exactly as
    ``/dashboard/biztax`` already does: a stub year redirects to
    the end year, and the end year opens on the exercise's first January, so
    the revenue and the tax cover the same exercise and the net result agrees
    with Cadre I.  ``fy_start`` stays available as an explicit override for a
    company whose grouping is not recorded.
    """
    from komptine.biztax import exercise_for_year
    from komptine.reports import profit_and_loss

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "pnl")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]
        override = _parse_fy_start(conn, request, year)
        if override is None and isinstance(ctx["year"], int):
            exercise = exercise_for_year(conn, year)
            if exercise[-1] != year:
                return RedirectResponse(f"/dashboard/pnl?year={exercise[-1]}", status_code=303)
            from_date = exercise_start(conn, exercise[0])
        else:
            from_date = override or exercise_start(conn, year)
        pnl = profit_and_loss(conn, from_date, exercise_end(conn, year))
        ctx["pnl"] = pnl
        ctx["fy_start"] = from_date
        ctx["fy_start_year"] = _fy_start_link_year(conn, from_date, year)
        ctx["income_rows"] = [r for r in pnl.rows if r.account_code.startswith("7")]
        ctx["expense_rows"] = [r for r in pnl.rows if r.account_code.startswith("6")]
        return templates.TemplateResponse(request, "pnl.html", context=ctx)
    finally:
        conn.close()


def _pnl_by_entity_matrix(conn: Connection, years: list[int]) -> dict:
    """Build a per-entity × per-year P&L net-contribution matrix.

    Computes :func:`komptine.reports.pnl_by_entity` for each calendar year and
    pivots the results so that each entity becomes a row with one net amount
    per year (plus an all-years total).  Per-year column totals mirror the
    single-year report's reconciliation: entity-attributed net, derived
    adjustment and final net result.  Entity rows are sorted by descending
    absolute all-years net contribution.
    """
    from komptine.reports import pnl_by_entity

    zero = Decimal("0")
    # Share one P&L cache across all years so the recursive carried-loss
    # replay (profit_and_loss → prior years) runs once, not once per year.
    pnl_cache: dict = {}
    reports = {
        year: pnl_by_entity(
            conn, exercise_start(conn, year), exercise_end(conn, year), _pnl_cache=pnl_cache
        )
        for year in years
    }

    # Pivot entity rows. Key on entity_id; group every unattributed (None) row
    # under a single key while keeping the human-readable name.
    nets: dict[object, dict[int, Decimal]] = {}
    names: dict[object, str] = {}
    for year, report in reports.items():
        for row in report.rows:
            key = row.entity_id if row.entity_id is not None else "__none__"
            names[key] = row.entity_name
            nets.setdefault(key, {})[year] = row.net

    entities = [
        {
            "entity_id": key if key != "__none__" else None,
            "entity_name": names[key],
            "nets": per_year,
            "total": sum(per_year.values(), zero),
        }
        for key, per_year in nets.items()
    ]
    entities.sort(key=lambda e: abs(e["total"]), reverse=True)

    return {
        "years": years,
        "entities": entities,
        "entity_net_by_year": {y: r.entity_net for y, r in reports.items()},
        "derived_by_year": {y: r.derived_adjustment for y, r in reports.items()},
        "net_result_by_year": {y: r.net_result for y, r in reports.items()},
        "total_entity_net": sum((r.entity_net for r in reports.values()), zero),
        "total_derived": sum((r.derived_adjustment for r in reports.values()), zero),
        "total_net_result": sum((r.net_result for r in reports.values()), zero),
    }


@router.get("/pnl-by-entity", response_class=HTMLResponse)
def dashboard_pnl_by_entity(request: Request):
    """Render the income statement broken down by entity.

    For a single year (``?year=YYYY``) this shows the per-entity net
    contribution for that year.  For ``?year=all`` it renders a matrix with
    one column per fiscal year so the contribution of each entity can be
    tracked over time.

    The single-year range is the fiscal EXERCISE, derived exactly as
    ``/dashboard/pnl`` derives it (``exercise_for_year``): this is
    the same income statement cut a different way, so a merged first exercise
    must not give two pages two answers.
    """
    from komptine.biztax import exercise_for_year
    from komptine.reports import pnl_by_entity

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "pnl-entity")
        if ctx["year"] == "all":
            ctx["matrix"] = _pnl_by_entity_matrix(conn, ctx["years"])
            return templates.TemplateResponse(request, "pnl_by_entity_all.html", context=ctx)
        year = ctx["year"]
        override = _parse_fy_start(conn, request, year)
        if override is None:
            exercise = exercise_for_year(conn, year)
            if exercise[-1] != year:
                return RedirectResponse(
                    f"/dashboard/pnl-by-entity?year={exercise[-1]}", status_code=303
                )
            from_date = exercise_start(conn, exercise[0])
        else:
            from_date = override
        ctx["report"] = pnl_by_entity(conn, from_date, exercise_end(conn, year))
        ctx["fy_start"] = from_date
        ctx["fy_start_year"] = _fy_start_link_year(conn, from_date, year)
        return templates.TemplateResponse(request, "pnl_by_entity.html", context=ctx)
    finally:
        conn.close()


def _pnl_year_columns(conn: Connection, years: list[int]) -> list[dict]:
    """Build the ordered list of P&L columns (oldest left, newest right).

    Each column covers one calendar year by default.  Companies whose statutory
    exercise spans more than one calendar year (e.g. a long first exercise) can
    merge those years into a single column via the ``pnl_year_groups`` key in
    ``company_info`` — a JSON list of year lists, e.g. ``[[2018, 2019]]``.  A
    merged column is computed over the combined date range so its carried-loss
    and tax provision reflect the exercise as a whole.
    """
    asc = sorted(years)
    row = conn.execute("SELECT value FROM company_info WHERE key = 'pnl_year_groups'").fetchone()
    grouped: dict[int, list[int]] = {}
    if row and row["value"]:
        for group in json.loads(row["value"]):
            members = sorted(int(y) for y in group)
            for y in members:
                grouped[y] = members

    columns: list[dict] = []
    seen: set[int] = set()
    for year in asc:
        if year in seen:
            continue
        members = [y for y in grouped.get(year, [year]) if y in years]
        seen.update(members)
        label = str(members[0]) if len(members) == 1 else f"{members[0]}–{members[-1]}"
        columns.append(
            {
                "key": str(members[-1]),
                "label": label,
                "years": members,
                "start": exercise_start(conn, members[0]),
                "end": exercise_end(conn, members[-1]),
            }
        )
    return columns


def _pnl_by_year_matrix(conn: Connection, years: list[int]) -> dict:
    """Build a per-account × per-column P&L matrix.

    Computes :func:`komptine.reports.profit_and_loss` for each display column and
    pivots so that each account becomes a row with one amount per column (plus
    an all-years total).  Columns run oldest→newest (2025 right-most) and may
    merge calendar years per :func:`_pnl_year_columns`.  Per-column totals
    mirror the single-period report's subtotals.
    """
    from komptine.exceptions import MissingRateError
    from komptine.reports import profit_and_loss

    zero = Decimal("0")
    all_columns = _pnl_year_columns(conn, years)
    pnl_cache: dict = {}

    # A column whose fiscal year has not yet closed has no year-end FX rate, so a
    # non-EUR position revaluation raises MissingRateError (fail-loud, by design —
    # see positions._load_rates).  Rather than crash
    # the whole multi-year view, drop just that column and surface the missing
    # rate as a banner so the user knows exactly what to seed.  Every other
    # (closed) year still renders, and a genuinely missing historical rate for a
    # closed year still crashes here — it must be seeded, not silently omitted.
    columns: list[dict] = []
    reports = {}
    unavailable_columns: list[dict] = []
    for col in all_columns:
        try:
            reports[col["key"]] = profit_and_loss(conn, col["start"], col["end"], _cache=pnl_cache)
            columns.append(col)
        except MissingRateError as exc:
            unavailable_columns.append({"label": col["label"], "reason": str(exc)})

    amounts: dict[str, dict[str, Decimal]] = {}
    labels: dict[str, str] = {}
    for key, report in reports.items():
        for row in report.rows:
            labels[row.account_code] = row.account_label
            # Accumulate rather than assign: profit_and_loss() already collapses
            # same-code rows (GL + read-time "derived" legs), but summing here is
            # defence-in-depth so a report that introduces duplicate
            # codes can never silently undercount a column.
            per_col = amounts.setdefault(row.account_code, {})
            per_col[key] = per_col.get(key, zero) + row.amount

    accounts = [
        {
            "account_code": code,
            "account_label": labels[code],
            "amounts": per_col,
            "total": sum(per_col.values(), zero),
        }
        for code, per_col in amounts.items()
    ]
    accounts.sort(key=lambda a: a["account_code"])

    income_rows = [a for a in accounts if a["account_code"].startswith("7")]
    expense_rows = [a for a in accounts if a["account_code"].startswith("6")]

    # Point the nav pills (single-year P&L, balance sheet) at the latest year that
    # can actually be rendered — never at an omitted open year whose own page would
    # hit the same MissingRateError.
    rendered_years = [y for col in columns for y in col["years"]]
    latest_year = max(rendered_years) if rendered_years else max(years)

    return {
        "columns": columns,
        "unavailable_columns": unavailable_columns,
        "latest_year": latest_year,
        "income_rows": income_rows,
        "expense_rows": expense_rows,
        "total_income_by_col": {k: r.total_income for k, r in reports.items()},
        "total_expenses_by_col": {k: r.total_expenses for k, r in reports.items()},
        "result_before_tax_by_col": {k: r.result_before_tax for k, r in reports.items()},
        "tax_provision_by_col": {k: r.tax_provision for k, r in reports.items()},
        "fiscal_losses_used_by_col": {
            k: sum((d.losses_consumed for d in r.tax_details), zero) for k, r in reports.items()
        },
        "net_result_by_col": {k: r.net_result for k, r in reports.items()},
        "total_income": sum((r.total_income for r in reports.values()), zero),
        "total_expenses": sum((r.total_expenses for r in reports.values()), zero),
        "total_net_result": sum((r.net_result for r in reports.values()), zero),
    }


@router.get("/pnl-by-year", response_class=HTMLResponse)
def dashboard_pnl_by_year(request: Request):
    """Render the income statement with one column per fiscal year."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "pnl")
        ctx["matrix"] = _pnl_by_year_matrix(conn, ctx["years"])
        return templates.TemplateResponse(request, "pnl_by_year.html", context=ctx)
    finally:
        conn.close()


@router.get("/journal", response_class=HTMLResponse)
def dashboard_journal(request: Request):
    """Render the journal entries list for a given year, filterable by code."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "journal")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]
        code_filter = request.query_params.get("code", "all").upper()

        # Native amounts of every currency (a crypto entry's BTC to eight
        # decimals): not sql_money_sum's whole cents.
        query = (
            "SELECT je.id, je.entry_date, je.journal_code, je.description, "
            "je.bank_transaction_id, "
            "COALESCE(SUM(CAST(jel.debit AS REAL)), 0) AS total_debit "
            "FROM journal_entries je "
            "LEFT JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "WHERE je.entry_date >= ? AND je.entry_date <= ?"
        )
        params: list = [exercise_start(conn, year), exercise_end(conn, year)]
        if code_filter != "ALL":
            query += " AND je.journal_code = ?"
            params.append(code_filter)
        query += " GROUP BY je.id ORDER BY je.entry_date, je.id"

        rows = conn.execute(query, params).fetchall()
        entries = [
            {
                "id": r["id"],
                "entry_date": r["entry_date"],
                "journal_code": r["journal_code"],
                "description": r["description"],
                "bank_transaction_id": r["bank_transaction_id"],
                "total": Decimal(str(r["total_debit"])),
            }
            for r in rows
        ]

        # Counts per journal code across the year (for filter tab labels)
        counts_rows = conn.execute(
            "SELECT journal_code, COUNT(*) AS n FROM journal_entries "
            "WHERE entry_date >= ? AND entry_date <= ? GROUP BY journal_code",
            (exercise_start(conn, year), exercise_end(conn, year)),
        ).fetchall()
        counts = {r["journal_code"]: r["n"] for r in counts_rows}
        total_count = sum(counts.values())

        # Deleted-entry audit log (entry_deletions) for this year
        deletions = conn.execute(
            "SELECT id, original_entry_id, entry_date, journal_code, "
            "description, reason, deleted_at "
            "FROM entry_deletions "
            "WHERE entry_date >= ? AND entry_date <= ? "
            "ORDER BY deleted_at DESC LIMIT 50",
            (exercise_start(conn, year), exercise_end(conn, year)),
        ).fetchall()

        # Active accounts for the "add entry" modal dropdown
        acct_rows = conn.execute(
            "SELECT code, label, account_type FROM accounts WHERE is_active = 1 ORDER BY code"
        ).fetchall()
        accounts = [
            {"code": r["code"], "label": r["label"], "type": r["account_type"]} for r in acct_rows
        ]

        # Currencies with any exchange rate → EUR (for the currency dropdown)
        fx_rows = conn.execute(
            "SELECT DISTINCT from_currency FROM exchange_rates "
            "WHERE to_currency = 'EUR' ORDER BY from_currency"
        ).fetchall()
        fx_currencies = [r["from_currency"] for r in fx_rows]

        # Derived depreciation (AMO atoms) — same rows the journal export
        # appends, so the page and the download cannot diverge.  Shown for
        # ALL/OD/AMO filters; empty when the year is fully booked.
        derived_dep = []
        if code_filter in ("ALL", "OD", "AMO"):
            try:
                from komptine.fixed_assets import derived_depreciation_atoms

                for atom in derived_depreciation_atoms(
                    conn, exercise_start(conn, year), exercise_end(conn, year)
                ):
                    acct_row = conn.execute(
                        "SELECT label FROM accounts WHERE code = ?",
                        (atom.account_code,),
                    ).fetchone()
                    derived_dep.append(
                        {
                            "account_code": atom.account_code,
                            "label": acct_row["label"] if acct_row else atom.account_code,
                            "total": atom.debit if atom.debit else atom.credit,
                            "debit": atom.debit,
                            "credit": atom.credit,
                            "entry_date": atom.entry_date,
                            "journal_code": atom.journal_code,
                            "description": atom.description,
                        }
                    )
            except Exception:
                pass

        ctx["entries"] = entries
        ctx["code_filter"] = code_filter
        ctx["counts"] = counts
        ctx["total_count"] = total_count
        ctx["deletions"] = [dict(d) for d in deletions]
        ctx["derived_dep"] = derived_dep
        ctx["accounts"] = accounts
        ctx["fx_currencies"] = fx_currencies
        return templates.TemplateResponse(request, "journal.html", context=ctx)
    finally:
        conn.close()


@router.get("/fixed-assets", response_class=HTMLResponse)
def dashboard_fixed_assets(request: Request):
    """Render the fixed-asset register with per-asset depreciation (issue #5)."""
    from komptine.fixed_assets import (
        accumulated_depreciation,
        annual_depreciation,
        depreciation_for_year,
        list_assets,
        pending_fixed_assets,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "fixed-assets")
        ctx["error"] = request.query_params.get("error")
        year = ctx["year"]
        # The register is cumulative, so a concrete-year view shows it as it
        # stood at that year end: later acquisitions belong to a later exercise,
        # would make the cost/accumulated/NBV totals disagree with that year's
        # balance sheet.  The
        # year-agnostic "all years" view deliberately keeps the whole register.
        assets = list_assets(
            conn, acquired_through=exercise_end(conn, year) if isinstance(year, int) else None
        )

        # Batch-fetch document IDs linked to bank transactions via allocations
        bt_ids = [a.bank_transaction_id for a in assets if a.bank_transaction_id]
        doc_by_bt: dict[int, str] = {}
        if bt_ids:
            placeholders = ",".join("?" * len(bt_ids))
            alloc_rows = conn.execute(
                f"SELECT bank_transaction_id, document_id FROM allocations "
                f"WHERE bank_transaction_id IN ({placeholders})",
                bt_ids,
            ).fetchall()
            for ar in alloc_rows:
                doc_by_bt[ar["bank_transaction_id"]] = ar["document_id"]

        rows = []
        total_cost_gross = Decimal("0")
        total_cost_net = Decimal("0")
        total_year_expense = Decimal("0")
        total_accumulated = Decimal("0")
        for a in assets:
            if isinstance(year, int):
                year_expense = depreciation_for_year(a, year)
                accumulated = accumulated_depreciation(a, year)
            else:
                year_expense = Decimal("0")
                accumulated = Decimal("0")
            rows.append(
                {
                    "id": a.id,
                    "label": a.label,
                    "acquisition_date": a.acquisition_date,
                    "cost_gross": a.acquisition_cost,
                    "cost_net": a.net_acquisition_cost,
                    "recoverable_vat": a.recoverable_vat,
                    "life": a.useful_life_years,
                    "annual": annual_depreciation(a),
                    "year_expense": year_expense,
                    "accumulated": accumulated,
                    "net_book_value": a.net_acquisition_cost - accumulated,
                    "asset_account": a.asset_account,
                    "accumulated_account": a.accumulated_account,
                    "depreciation_account": a.depreciation_account,
                    "is_void": a.is_void,
                    "deduction_category": a.deduction_category,
                    "first_annuity": a.first_annuity,
                    "bank_transaction_id": a.bank_transaction_id,
                    "document_id": doc_by_bt.get(a.bank_transaction_id),
                }
            )
            total_cost_gross += a.acquisition_cost
            total_cost_net += a.net_acquisition_cost
            total_year_expense += year_expense
            total_accumulated += accumulated
        ctx["rows"] = rows
        ctx["total_cost_gross"] = total_cost_gross
        ctx["total_cost_net"] = total_cost_net
        ctx["total_year_expense"] = total_year_expense
        ctx["total_accumulated"] = total_accumulated
        ctx["total_nbv"] = total_cost_net - total_accumulated
        # The pending list exists only to drive the registration form, which is
        # superuser-only, so normal users (read-only on this page) don't get it.
        ctx["pending"] = pending_fixed_assets(conn) if ctx["is_superuser"] else []

        # Sanity check: register vs OUV opening balances
        ouv_row = conn.execute(
            "SELECT MIN(je.entry_date) AS ouv_date "
            "FROM journal_entries je WHERE je.journal_code = 'OUV'"
        ).fetchone()
        ouv_date = ouv_row["ouv_date"] if ouv_row else None

        ouv_rows = (
            conn.execute(
                "SELECT jel.account_code, jel.debit, jel.credit "
                "FROM journal_entry_lines jel "
                "JOIN journal_entries je ON jel.entry_id = je.id "
                "WHERE je.journal_code = 'OUV' "
                "  AND je.entry_date = ? "
                "  AND substr(jel.account_code, 1, 1) = '2'",
                (ouv_date,),
            ).fetchall()
            if ouv_date
            else []
        )
        ouv_cost: dict[str, Decimal] = {}
        ouv_accum: dict[str, Decimal] = {}
        for r in ouv_rows:
            code = r["account_code"]
            debit = Decimal(str(r["debit"]))
            credit = Decimal(str(r["credit"]))
            if debit > 0:
                ouv_cost[code] = ouv_cost.get(code, Decimal("0")) + debit
            if credit > 0:
                ouv_accum[code] = ouv_accum.get(code, Decimal("0")) + credit

        reg_cost: dict[str, Decimal] = {}
        reg_accum: dict[str, Decimal] = {}
        ouv_year = load_closing(conn).year_of(ouv_date) if ouv_date else 0
        ouv_start = exercise_start(conn, ouv_year) if ouv_date else ""
        for a in assets:
            # Carry-over = acquired before the OUV year
            if a.acquisition_date >= ouv_start:
                continue
            reg_cost[a.asset_account] = (
                reg_cost.get(a.asset_account, Decimal("0")) + a.acquisition_cost
            )
            acc = accumulated_depreciation(a, ouv_year - 1)
            reg_accum[a.accumulated_account] = (
                reg_accum.get(a.accumulated_account, Decimal("0")) + acc
            )

        sanity_all = []
        for code in sorted(set(list(ouv_cost) + list(reg_cost))):
            rc = reg_cost.get(code, Decimal("0"))
            oc = ouv_cost.get(code, Decimal("0"))
            sanity_all.append(
                {"account": code, "type": "cost", "register": rc, "ouv": oc, "diff": rc - oc}
            )
        for code in sorted(set(list(ouv_accum) + list(reg_accum))):
            ra = reg_accum.get(code, Decimal("0"))
            oa = ouv_accum.get(code, Decimal("0"))
            sanity_all.append(
                {"account": code, "type": "accum", "register": ra, "ouv": oa, "diff": ra - oa}
            )
        ctx["sanity_all"] = sanity_all

        return templates.TemplateResponse(request, "fixed_assets.html", context=ctx)
    finally:
        conn.close()


@router.post("/fixed-assets/register", response_class=RedirectResponse)
async def dashboard_register_fixed_asset(request: Request):
    """Handle the form POST from the pending FA table."""
    from urllib.parse import quote

    from komptine.accounts import contra_account_sql
    from komptine.exceptions import ValidationError
    from komptine.fixed_assets import add_asset, depreciation_accounts_for

    _require_superuser(request)
    form = await request.form()
    bank_tx_id = int(form["bank_transaction_id"])
    useful_life_years = int(form["useful_life_years"])
    if useful_life_years not in (3, 5, 10):
        return RedirectResponse("/dashboard/fixed-assets", status_code=303)

    conn = _conn(request)
    try:
        je_row = conn.execute(
            "SELECT id, entry_date FROM journal_entries WHERE bank_transaction_id = ? LIMIT 1",
            (bank_tx_id,),
        ).fetchone()
        if je_row is None:
            return RedirectResponse("/dashboard/fixed-assets", status_code=303)

        # A contra debit (2409, 2419, the older 2x9) is a disposal or a
        # write-back, never the asset to register (accounts.is_contra_account).
        line = conn.execute(
            "SELECT account_code, debit FROM journal_entry_lines "
            "WHERE entry_id = ? AND CAST(debit AS REAL) > 0 "
            "  AND substr(account_code, 1, 2) IN "
            "    ('20','21','22','23','24','25','26','27','28') "
            f"  AND NOT {contra_account_sql('account_code')} "
            "ORDER BY id LIMIT 1",
            (je_row["id"],),
        ).fetchone()
        if line is None:
            return RedirectResponse("/dashboard/fixed-assets", status_code=303)

        depr_acct, accum_acct = depreciation_accounts_for(line["account_code"])

        tx_row = conn.execute(
            "SELECT bt.counterparty_name, e.name AS entity_name "
            "FROM bank_transactions bt "
            "LEFT JOIN entities e ON e.id = bt.entity_id "
            "WHERE bt.id = ?",
            (bank_tx_id,),
        ).fetchone()
        label = (tx_row["entity_name"] or tx_row["counterparty_name"]) if tx_row else None
        if not label:
            label = f"Asset from BT {bank_tx_id}"

        try:
            add_asset(
                conn,
                label=label,
                asset_account=line["account_code"],
                depreciation_account=depr_acct,
                accumulated_account=accum_acct,
                acquisition_date=je_row["entry_date"],
                acquisition_cost=Decimal(str(line["debit"])),
                useful_life_years=useful_life_years,
                bank_transaction_id=bank_tx_id,
                # The box a sole proprietor's page shows; a company's books refuse it.
                full_first_year=form.get("full_first_year") == "1",
            )
        except ValidationError as exc:
            return RedirectResponse(
                f"/dashboard/fixed-assets?error={quote(str(exc))}",
                status_code=303,
            )
        return RedirectResponse("/dashboard/fixed-assets", status_code=303)
    finally:
        conn.close()


@router.post("/fixed-assets/rename", response_class=RedirectResponse)
async def dashboard_rename_fixed_asset(request: Request):
    """Rename a fixed asset (label is free-text metadata, not derived)."""
    from urllib.parse import quote

    from komptine.exceptions import ValidationError
    from komptine.fixed_assets import update_asset

    _require_superuser(request)
    form = await request.form()
    asset_id = int(form["asset_id"])
    label = (form.get("label") or "").strip()

    conn = _conn(request)
    try:
        if not label:
            return RedirectResponse(
                "/dashboard/fixed-assets?error=" + quote(_t(request, "Asset name cannot be empty")),
                status_code=303,
            )
        try:
            update_asset(conn, asset_id, label=label)
        except ValidationError as exc:
            return RedirectResponse(
                f"/dashboard/fixed-assets?error={quote(str(exc))}",
                status_code=303,
            )
        return RedirectResponse("/dashboard/fixed-assets", status_code=303)
    finally:
        conn.close()


@router.post("/fixed-assets/deregister", response_class=RedirectResponse)
async def dashboard_deregister_fixed_asset(request: Request):
    """Void a fixed asset so it returns to the pending list."""
    from komptine.fixed_assets import void_asset

    _require_superuser(request)
    form = await request.form()
    asset_id = int(form["asset_id"])

    conn = _conn(request)
    try:
        void_asset(conn, asset_id)
        return RedirectResponse("/dashboard/fixed-assets", status_code=303)
    finally:
        conn.close()


@router.get("/fx")
def dashboard_fx(request: Request):
    """Redirect legacy /fx to the merged positions page."""
    year = request.query_params.get("year", "")
    qs = f"?year={year}" if year else ""
    return RedirectResponse(url=f"/dashboard/positions{qs}", status_code=301)


@router.get("/positions", response_class=HTMLResponse)
def dashboard_positions(request: Request):
    """Render the merged positions & FX page."""
    from komptine.exceptions import MissingRateError
    from komptine.fx import balance_by_currency, list_rates
    from komptine.positions import (
        all_position_carrying,
        compute_all_position_values,
        coverage_check,
        list_positions,
        position_pnl_breakdown,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "positions")
        year = int(ctx["year"] if ctx["year"] != "all" else ctx["years"][0])
        ctx["year"] = year
        valuation_date = exercise_end(conn, year)

        # ── Positions ──────────────────────────────────────────
        show_closed = request.query_params.get("show_closed", "0") == "1"
        positions = list_positions(
            conn,
            include_closed=show_closed,
            open_as_of=None if show_closed else valuation_date,
        )
        ctx["show_closed"] = show_closed
        vals = compute_all_position_values(conn, valuation_date)
        rows = []
        total_cost = Decimal("0")
        total_carrying = Decimal("0")
        total_market = Decimal("0")

        for pos in positions:
            v = vals.get(pos.id)
            row = {
                "id": pos.id,
                "account_code": pos.account_code,
                "currency": pos.currency,
                "open_date": pos.open_date,
                "quantity": pos.quantity,
                "remaining_quantity": pos.remaining_quantity,
                "cost_eur": pos.cost_eur,
                "cost_rate_eur": pos.cost_rate_eur,
                "rule": pos.revaluation_rule,
                "paired_position_id": pos.paired_position_id,
                "description": pos.description or "",
                "closed_date": pos.closed_date,
                "is_void": pos.is_void,
                "market_value": v[0] if v else None,
                "carrying_value": v[1] if v else None,
                "impairment": v[2] if v else None,
                "period_pnl": v[3] if v else None,
            }
            rows.append(row)
            if not pos.is_void and not pos.closed_date and v:
                total_cost += pos.cost_eur
                total_carrying += v[1]
                total_market += v[0]

        ctx["positions"] = rows
        ctx["total_cost"] = total_cost
        ctx["total_carrying"] = total_carrying
        ctx["total_market"] = total_market

        # Per-account EUR carrying — the sole source of non-EUR B/S value.
        carrying_totals, _ = all_position_carrying(conn, valuation_date)
        ctx["carrying_by_account"] = dict(sorted(carrying_totals.items()))

        # ── Coverage check ─────────────────────────────────────
        ctx["coverage_mismatches"] = coverage_check(conn, valuation_date)

        # ── FX rates ────────────────────────────────────────────
        rates = list_rates(conn)
        ctx["rates"] = [
            {
                "rate_date": r.rate_date,
                "pair": f"{r.from_currency}→{r.to_currency}",
                "rate": r.rate,
                "source": r.source or "",
            }
            for r in rates
        ]

        # ── I/S impact (position register breakdown) ───────────
        # Non-EUR P&L is sourced SOLELY from the register and settlement
        # anchors (position_pnl_breakdown): real class 6-7 accounts at their
        # anchor value, pure revaluation on 655/755, realisations on 752/652.
        from_date = exercise_start(conn, year)
        to_date = exercise_end(conn, year)
        breakdown = position_pnl_breakdown(conn, from_date, to_date)
        is_account_rows = []
        net_fx = Decimal("0")
        for code in sorted(breakdown):
            amt = breakdown[code]
            if amt == Decimal("0"):
                continue
            acct = conn.execute(
                "SELECT label, account_type FROM accounts WHERE code = ?", (code,)
            ).fetchone()
            is_expense = acct["account_type"] == "expense" if acct else code[0] == "6"
            is_account_rows.append(
                {
                    "account_code": code,
                    "label": acct["label"] if acct else code,
                    "amount": amt,
                    "is_expense": is_expense,
                }
            )
            net_fx += -amt if is_expense else amt
        ctx["is_account_rows"] = is_account_rows
        ctx["net_fx"] = net_fx

        currency_balances: list = []
        with contextlib.suppress(MissingRateError):
            currency_balances = balance_by_currency(conn, year)
        ctx["currency_balances"] = currency_balances

        return templates.TemplateResponse(request, "positions.html", context=ctx)
    finally:
        conn.close()


@router.get("/position/{position_id}", response_class=HTMLResponse)
def dashboard_position_detail(request: Request, position_id: int):
    """Render detail page for a single position with year-by-year P&L."""
    from komptine.positions import get_position, list_closures, position_yearly_pnl

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "positions")

        pos = get_position(conn, position_id)
        if pos is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Position not found")

        yearly = position_yearly_pnl(conn, position_id)

        acct_label = ""
        row = conn.execute(
            "SELECT label FROM accounts WHERE code = ?", (pos.account_code,)
        ).fetchone()
        if row:
            acct_label = row["label"]

        paired = None
        if pos.paired_position_id is not None:
            paired = get_position(conn, pos.paired_position_id)
        else:
            rev = conn.execute(
                "SELECT id FROM positions WHERE paired_position_id = ?",
                (position_id,),
            ).fetchone()
            if rev is not None:
                paired = get_position(conn, rev["id"])

        closures = list_closures(conn, position_id)

        ctx["pos"] = pos
        ctx["acct_label"] = acct_label
        ctx["paired"] = paired
        ctx["closures"] = closures
        ctx["yearly"] = [
            {
                "year": y.year,
                "rate_eur": y.rate_eur,
                "market_value_eur": y.market_value_eur,
                "carrying_value_eur": y.carrying_value_eur,
                "period_pnl": y.period_pnl,
                "pnl_account": y.pnl_account,
                "cumulative_pnl": y.cumulative_pnl,
            }
            for y in yearly
        ]

        return templates.TemplateResponse(request, "position_detail.html", context=ctx)
    finally:
        conn.close()


def _compute_wage_debug(conn, year: int, wage_redist: dict | None) -> dict | None:
    """Compute wage reconciliation data for the year-end page.

    Returns None when there is no redistribution entry (nothing to reconcile).

    The period is the fiscal exercise ``year`` belongs to
    (``biztax.exercise_for_year``), matching :func:`year_close.wage_reconciliation`.
    It is not parsed out of the redistribution entry's DESCRIPTION
    ("Ventilation rémunérations 2018–2019"): a free-text label must not be
    load-bearing, and a member year owning no redistribution still has an answer.
    """
    if not wage_redist:
        return None

    from komptine.biztax import exercise_for_year

    redist_entry_id = wage_redist["entry_id"]
    exercise = exercise_for_year(conn, year)
    start = exercise_start(conn, exercise[0])
    end = exercise_end(conn, exercise[-1])

    zero = Decimal("0")

    # 1. Bank payments to account 62 (non-OD, non-OUV entries)
    bank_row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.debit')}, 0) as d, "
        f"       COALESCE({sql_money_sum('jel.credit')}, 0) as c "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.account_code = '62' "
        "AND je.journal_code NOT IN ('OD', 'OUV') "
        "AND je.entry_date >= ? AND je.entry_date <= ?",
        (start, end),
    ).fetchone()
    bank_debit = Decimal(str(bank_row["d"])).quantize(Decimal("0.01"))
    bank_credit = Decimal(str(bank_row["c"])).quantize(Decimal("0.01"))
    bank_net = bank_debit - bank_credit

    # 2. OD entries on account 62 or wage-related liability accounts,
    #    excluding the redistribution entry itself
    od_rows = conn.execute(
        "SELECT je.id, je.description, jel.account_code, a.label, "
        "       CAST(jel.debit AS TEXT) as d, CAST(jel.credit AS TEXT) as c "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE je.journal_code = 'OD' "
        "AND je.id != ? "
        "AND je.entry_date >= ? AND je.entry_date <= ? "
        "AND (jel.account_code LIKE '62%' "
        "     OR jel.account_code IN ('444', '453', '456'))",
        (redist_entry_id, start, end),
    ).fetchall()

    od_adjustments = []
    total_od_impact_62 = zero
    total_od_provisions = zero
    for r in od_rows:
        d = Decimal(r["d"])
        c = Decimal(r["c"])
        net = d - c
        acct = r["account_code"]
        od_adjustments.append(
            {
                "entry_id": r["id"],
                "description": r["description"],
                "account": acct,
                "label": r["label"],
                "debit": d,
                "credit": c,
                "net": net,
            }
        )
        if acct == "62":
            total_od_impact_62 += net
        if acct in ("444", "453", "456"):
            total_od_provisions += c - d

    # 3. What the redistribution actually clears off 62 — its net movement on
    #    that account, which is the only quantity comparable to the theoretical
    #    62 balance below. NOT the sum of the debit column: the breakdown also
    #    carries CREDIT lines (740/744 subsidies and ONSS reductions, 44x/45x
    #    provisions) and a 411 debit, so a one-sided sum overstates by every
    #    credit in the breakdown and the checksum could never go green — it was
    #    red even on a redistribution that clears its
    #    theoretical to the cent. The template already labelled
    #    this "credits 62 for"; only the value disagreed.
    redist_total = zero
    for ln in wage_redist["lines"]:
        if ln["account"] == "62":
            redist_total += Decimal(ln["credit"]) - Decimal(ln["debit"])

    # 4. VAT expansion residual on account 62
    try:
        from komptine.journal import vat_expansion_adjustments

        adj, *_ = vat_expansion_adjustments(
            conn,
            from_date=start,
            to_date=end,
            exclude_ouv=True,
        )
        vat_adj_62 = adj.get("62", (zero, zero))
        vat_residual = vat_adj_62[0] - vat_adj_62[1]
    except Exception:
        vat_residual = zero

    secretariat_theoretical = bank_net + total_od_impact_62

    return {
        "start": start,
        "end": end,
        "bank_net": bank_net,
        "bank_debit": bank_debit,
        "bank_credit": bank_credit,
        "od_adjustments": od_adjustments,
        "total_od_impact_62": total_od_impact_62,
        "total_od_provisions": total_od_provisions,
        "secretariat_theoretical": secretariat_theoretical,
        "redist_total": redist_total,
        "vat_residual": vat_residual,
        "redist_matches": abs(secretariat_theoretical - redist_total) < Decimal("0.02"),
    }


@router.get("/year-end/readiness-check")
def dashboard_year_end_readiness(request: Request, year: int):
    """The pre-close readiness check (``GET /fiscal-periods/readiness-check``) for the Year
    End page's script, its checks in the page's language."""
    from komptine.year_close import readiness_check

    conn = _conn(request)
    try:
        return _localized(request, readiness_check(conn, year))
    finally:
        conn.close()


@router.get("/year-end", response_class=HTMLResponse)
def dashboard_year_end(request: Request):
    """Render the year-end page with accruals, wage redistribution, and snapshot status."""
    from komptine.accounts import list_accounts
    from komptine.year_close import (
        _class62_balance,
        accrual_drift_audit,
        class62_activity,
        get_filing_info,
        get_snapshot_info,
        get_wage_redistribution,
        list_accruals,
        list_snapshots,
        load_no_payroll_declaration,
        no_deposit_approval,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "year-end")
        year = ctx["year"]
        ctx["snapshot"] = get_snapshot_info(conn, year) if isinstance(year, int) else None
        ctx["snapshot_history"] = list_snapshots(conn, year) if isinstance(year, int) else []
        if not ctx["sole_proprietor"]:
            ctx["filing"] = get_filing_info(conn, year) if isinstance(year, int) else None
            ctx["no_deposit"] = no_deposit_approval(conn, year) if isinstance(year, int) else None
        ctx["accruals"] = list_accruals(conn, year) if isinstance(year, int) else []
        ctx["accrual_drift"] = accrual_drift_audit(conn, year) if isinstance(year, int) else []
        ctx["accounts"] = list_accounts(conn, active_only=True)
        ctx["wage_redist"] = get_wage_redistribution(conn, year) if isinstance(year, int) else None
        # "Did this company pay wages this year?" — a fact the books cannot show
        # (a company without staff still pays the social secretariat on 62), so
        # the year-end page is where it gets answered.
        ctx["no_payroll_declaration"] = (
            load_no_payroll_declaration(conn, year) if isinstance(year, int) else None
        )
        ctx["class62_activity"] = (
            class62_activity(conn, year).get(year) if isinstance(year, int) else None
        )
        ctx["accounts_62x"] = [
            a for a in ctx["accounts"] if a.code.startswith("62") and a.code != "62"
        ]
        ctx["accounts_45x"] = [
            a for a in ctx["accounts"] if a.code.startswith("45") and a.code != "45"
        ]
        if isinstance(year, int):
            from komptine.biztax import exercise_for_year
            from komptine.exceptions import KomptineError
            from komptine.year_close import wage_reconciliation

            ctx["wage_debug"] = _compute_wage_debug(conn, year, ctx["wage_redist"])
            # The ventilation is one year-end entry covering the whole fiscal
            # exercise, so the 62 balance only nets to zero over that window —
            # a member year of a merged long first exercise read on its own
            # shows the other half's residual as a gap.
            exercise = exercise_for_year(conn, year)
            ctx["balance_62"] = str(
                _class62_balance(
                    conn, exercise_start(conn, exercise[0]), exercise_end(conn, exercise[-1])
                )
            )
            try:
                # No from_date: wage_reconciliation resolves the same exercise
                # window itself, and keys waivers to the exercise's end year.
                ctx["wage_recon"] = wage_reconciliation(conn, year)
            except KomptineError:
                ctx["wage_recon"] = None  # no payroll entity configured
        else:
            ctx["wage_debug"] = None
            ctx["balance_62"] = "0"
            ctx["wage_recon"] = None
        return templates.TemplateResponse(request, "year_end.html", context=ctx)
    finally:
        conn.close()


@router.get("/dna", response_class=HTMLResponse)
def dashboard_dna(request: Request):
    """Render the DNA (Dépenses Non Admises) income deductibility report."""
    from komptine.reports import dna_report

    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "biztax")
        year = ctx["year"]
        if isinstance(year, int):
            ctx["dna"] = dna_report(conn, year)
        else:
            ctx["dna"] = None
        return templates.TemplateResponse(request, "dna.html", context=ctx)
    finally:
        conn.close()


@router.get("/biztax", response_class=HTMLResponse)
def dashboard_biztax(request: Request):
    """Render the Biztax (ISoc/VenB) corporate tax return page.

    A stub year inside a long first exercise (``pnl_year_groups``) files no
    return of its own — the whole exercise is declared on its END year — so
    such a year redirects there instead of rendering a bogus calendar-year
    return. Books with no journal entry up to the year have no return
    yet: the page says so (:func:`komptine.biztax.nothing_to_compute`).
    """
    from komptine.biztax import (
        compute_tax_return,
        exercise_for_year,
        load_all_biztax_filing_data,
        nothing_to_compute,
    )

    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "biztax")
        year = ctx["year"]
        # The exercise is DERIVED from company_info.pnl_year_groups here, so
        # fy_start has no meaning — and silently ignoring a parameter the user
        # passed is the same class of lie as the malformed fy_start it replaced.
        if request.query_params.get("fy_start"):
            from fastapi import HTTPException

            raise HTTPException(
                400,
                "fy_start is not accepted here — the BizTax page derives the fiscal "
                "exercise from company_info.pnl_year_groups. Select the exercise's "
                "end year; a stub year redirects to it.",
            )
        ctx["nothing_to_compute"] = (
            nothing_to_compute(conn, year) if isinstance(year, int) else None
        )
        if isinstance(year, int) and not ctx["nothing_to_compute"]:
            exercise = exercise_for_year(conn, year)
            if exercise[-1] != year:
                return RedirectResponse(f"/dashboard/biztax?year={exercise[-1]}", status_code=303)
            ctx["exercise_years"] = exercise
            ctx["tax_return"] = compute_tax_return(conn, year)
            ctx["fd"] = load_all_biztax_filing_data(conn, year)
            # The same check the 275U writer refuses on, so the
            # page and the form cannot tell the user different things: the
            # figures are shown either way, with the reasons they may not yet
            # be filed shown beside them.
            from komptine.form275u import check_emittable

            ctx["form275u_blockers"] = check_emittable(conn, year, ctx["tax_return"].cadre_vi)
        else:
            ctx["tax_return"] = None
            ctx["fd"] = {}
            ctx["form275u_blockers"] = []
        return templates.TemplateResponse(request, "biztax.html", context=ctx)
    finally:
        conn.close()


#: The « Conseil fiscal » page shows a text an agent wrote, possibly quoting documents:
#: nothing on it may be fetched from elsewhere. Images only from this server (the advice
#: renders its images as links anyway), no frames, no plugins, forms and requests to
#: this server only. Scripts and styles stay 'unsafe-inline' because the base template
#: and the menu carry inline ones (the advice itself never holds HTML: render_advice
#: shows it as text); the fonts are served from here too (``static/fonts``).
TAX_ADVICE_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline';"
    " style-src 'self' 'unsafe-inline';"
    " font-src 'self'; img-src 'self' data:; connect-src 'self';"
    " form-action 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
)


@router.get("/tax-advice", response_class=HTMLResponse)
def dashboard_tax_advice(request: Request):
    """The year's tax advice, as the agent keeping the books published it.

    Superuser and user only (in ``_NORMAL_USER_PREFIXES``; the fiscaliste is refused
    in-route too). Served with
    :data:`TAX_ADVICE_CSP`.
    """
    from komptine.tax_advice import advice_years, load_advice, render_advice

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "tax-advice")
        year = ctx["year"]
        published = load_advice(conn, year) if isinstance(year, int) else None
        ctx["advice"] = published
        ctx["advice_html"] = render_advice(published.content) if published else None
        ctx["advice_years"] = advice_years(conn)
        response = templates.TemplateResponse(request, "tax_advice.html", context=ctx)
        response.headers["Content-Security-Policy"] = TAX_ADVICE_CSP
        return response
    finally:
        conn.close()


@router.get("/biztax.pdf")
def dashboard_biztax_pdf(request: Request):
    """Export the ISoc computation as a French PDF.

    One PDF per fiscal exercise of the company's ISoc computation: the figures of
    the return. The dashboard's working notes (badges, recorded legal bases,
    warnings, the enrolled-tax register) are not part of it (see
    ``komptine.biztax_pdf``).

    **Superuser only**. A stub year inside a merged exercise redirects to the
    exercise end year, like the page. Returns 409 with the issue when the
    writer refuses (incomplete identity, failed cross-check, missing art. 218
    rate while tax is due).
    """
    import re

    from fastapi import HTTPException

    from komptine.auth import get_authenticated_user, is_superuser
    from komptine.biztax import exercise_for_year
    from komptine.biztax_pdf import write_biztax_pdf_file
    from komptine.exceptions import ValidationError
    from komptine.form275f import company_275f_info

    if not is_superuser(get_authenticated_user(request)):
        raise HTTPException(403, _t(request, "Superusers only."))
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        year_param = request.query_params.get("year")
        if not year_param or not year_param.isdigit():
            raise HTTPException(
                400, _t(request, "year (the end of the exercise) is required, e.g. ?year=2023")
            )
        year = int(year_param)
        exercise = exercise_for_year(conn, year)
        if exercise[-1] != year:
            return RedirectResponse(f"/dashboard/biztax.pdf?year={exercise[-1]}", status_code=303)
        tmp = export_file(".pdf")
        try:
            write_biztax_pdf_file(conn, tmp, year)
        except ValidationError as exc:
            return PlainTextResponse(str(exc), status_code=409)
        company = company_275f_info(conn)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", company["name"]).strip("-") or "societe"
        return export_response(
            tmp,
            media_type="application/pdf",
            filename=f"{slug}_ISoc_{year}_Detail-calcul.pdf",
        )
    finally:
        conn.close()


@router.get("/enrolled-tax", response_class=HTMLResponse)
def dashboard_enrolled_tax(request: Request):
    """Render the "Impôts enrôlés (SPF)" page — the AER register.

    An avertissement-extrait de rôle feeds **nothing**: not the declaration
    and not the accounts either.  The provision is computed from the books for
    every year; where a réclamation window has lapsed, the excess is recognised
    as a booked write-off overlay on top of it, sized from the AER.  This page
    is that register — what komptine computes, what the SPF enrolled, and the
    delta between them — read side by side without either one driving the other.
    """
    import datetime as _dt

    from komptine.biztax import (
        aer_status,
        compute_fiscal_tax,
        fiscal_exercises_through,
        load_enrolled_tax,
        load_tax_write_off,
        reclamation_deadline,
        write_off_due,
    )

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "enrolled-tax")
        year, years = ctx["year"], ctx["years"]
        # Inventory runs from the first fiscal exercise through the SELECTED
        # year (the year selector's meaning everywhere else) — the loss chain
        # replays them all anyway, and a later year that cannot be computed
        # yet (e.g. a missing year-end FX rate) must not take the page down
        # for the years that can.
        through = year if isinstance(year, int) else (max(years) if years else None)
        today = _dt.date.today()
        cache: dict = {}
        rows = []
        if through is not None:
            for exercise in fiscal_exercises_through(conn, through):
                end_year = exercise[-1]
                # The two figures are read INDEPENDENTLY and only compared
                # here, in the view — the engine never sees the register.
                ft = compute_fiscal_tax(conn, end_year, _cache=cache)
                aer = load_enrolled_tax(conn, end_year)
                # Three-state write-off answer: none / due-not-
                # booked / booked.  Once booked, the register row is the truth
                # (frozen figures + the entry link) — the page must never keep
                # advertising a write-off "due" that has already been posted.
                wo_booked = load_tax_write_off(conn, end_year)
                wo_due = write_off_due(ft.total_with_majoration, aer, today=today)
                rows.append(
                    {
                        "year": end_year,
                        "exercise_years": ft.exercise_years,
                        "computed_total": ft.computed_total,
                        "enrolled": aer,
                        "delta": (aer.amount - ft.computed_total) if aer else None,
                        "status": aer_status(aer, today=today),
                        "deadline": (
                            reclamation_deadline(aer.dispatch_date)
                            if aer and aer.dispatch_date
                            else None
                        ),
                        "write_off": None if wo_booked else wo_due,
                        "write_off_booked": wo_booked,
                        "write_off_state": (
                            "booked" if wo_booked else ("due" if wo_due else "none")
                        ),
                    }
                )
        ctx["rows"] = list(reversed(rows))
        return templates.TemplateResponse(request, "enrolled_tax.html", context=ctx)
    finally:
        conn.close()


async def _save_enrolled_tax_form(request: Request) -> int:
    """Apply an enrolled-assessment form post; return the year it targeted.

    ``enrolled_tax`` bypasses the BizTax filed lock — an avertissement-extrait
    de rôle records what the administration assessed, which by nature arrives
    after (or without) the company's filing — and every change is audit-logged.
    """
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.biztax import (
        clear_enrolled_tax,
        load_enrolled_tax,
        save_enrolled_tax,
        truthy_flag,
    )

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        old = load_enrolled_tax(conn, year)
        old_repr = f"{old.amount} ({old.reference})" if old else None
        if form.get("clear"):
            clear_enrolled_tax(conn, year, username=username, reason=str(form.get("reason") or ""))
            new_repr = None
        else:
            save_enrolled_tax(
                conn,
                year,
                amount=form["amount"],
                reference=form["reference"],
                note=form.get("note", ""),
                dispatch_date=(form.get("dispatch_date") or "").strip() or None,
                contested=truthy_flag(form.get("contested")),
                borne_amount=(form.get("borne_amount") or "").strip() or None,
            )
            new = load_enrolled_tax(conn, year)
            new_repr = f"{new.amount} ({new.reference})"
        log_audit(
            conn,
            username,
            "update",
            "biztax_filing",
            f"{year}:enrolled_tax",
            {"enrolled_tax": {"old": old_repr, "new": new_repr}},
        )
        conn.commit()
        return year
    finally:
        conn.close()


@router.post("/enrolled-tax", response_class=RedirectResponse)
async def dashboard_save_enrolled_tax(request: Request):
    """Save or clear the enrolled assessment (AER) for a year."""
    year = await _save_enrolled_tax_form(request)
    return RedirectResponse(f"/dashboard/enrolled-tax?year={year}", status_code=303)


@router.post("/enrolled-tax/write-off", response_class=RedirectResponse)
async def dashboard_post_tax_write_off(request: Request):
    """Book the write-off overlay a lapsed AER calls for.

    Thin form wrapper over ``biztax.post_tax_write_off`` — the amount is
    recomputed there from the register and the fiscal engine, never taken
    from the form; only the year, the mandatory basis and an optional
    booked-year override travel.  Refusals (not lapsed, already booked,
    nothing due, no basis) come back as 400 with the writer's message.
    """
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.biztax import post_tax_write_off

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        booked_year_raw = str(form.get("booked_year") or "").strip()
        try:
            post_tax_write_off(
                conn,
                year,
                username=username,
                basis=str(form.get("basis") or ""),
                booked_year=int(booked_year_raw) if booked_year_raw else None,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(f"/dashboard/enrolled-tax?year={year}", status_code=303)
    finally:
        conn.close()


@router.post("/enrolled-tax/write-off/delete", response_class=RedirectResponse)
async def dashboard_delete_tax_write_off(request: Request):
    """Reverse a booked write-off — register row and OD entry together."""
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.biztax import delete_tax_write_off

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        try:
            delete_tax_write_off(
                conn, year, username=username, reason=str(form.get("reason") or "")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse(f"/dashboard/enrolled-tax?year={year}", status_code=303)
    finally:
        conn.close()


@router.post("/biztax/filing/loss-deduction", response_class=RedirectResponse)
async def dashboard_save_loss_deduction(request: Request):
    """Set or clear the art. 206/3 §1 prior-loss deduction block for a year.

    Registered before the generic ``{section}`` route, which refuses the
    section: the flag changes the taxable base, so it goes through the
    validating writer (a basis is mandatory) rather than a raw form dump.
    Subject to the BizTax filed lock like every other declaration input, and
    audit-logged — a block silently appearing or lifting would move the tax.
    """
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.biztax import (
        clear_loss_deduction_block,
        load_loss_deduction_block,
        save_loss_deduction_block,
        truthy_flag,
    )

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        old = load_loss_deduction_block(conn, year)
        old_repr = f"{old.blocked} ({old.basis})" if old else None
        blocked = truthy_flag(form.get("blocked"))
        basis = str(form.get("basis") or "").strip()
        if not blocked and not basis:
            # Neither ticked nor documented: drop the record entirely rather
            # than storing an empty "not blocked" row.
            if old is not None:  # nothing stored: nothing to withdraw, no reason asked
                clear_loss_deduction_block(
                    conn, year, username=username, reason=str(form.get("reason") or "")
                )
            new_repr = None
        else:
            save_loss_deduction_block(
                conn,
                year,
                blocked=blocked,
                basis=basis,
                reference=str(form.get("reference") or ""),
                note=str(form.get("note") or ""),
            )
            new = load_loss_deduction_block(conn, year)
            new_repr = f"{new.blocked} ({new.basis})"
        log_audit(
            conn,
            username,
            "update",
            "biztax_filing",
            f"{year}:loss_deduction",
            {"loss_deduction": {"old": old_repr, "new": new_repr}},
        )
        conn.commit()
        return RedirectResponse(f"/dashboard/biztax?year={year}", status_code=303)
    finally:
        conn.close()


@router.post("/biztax/filing/va-majoration", response_class=RedirectResponse)
async def dashboard_save_va_majoration(request: Request):
    """Set or clear the art. 218 majoration parameters for a year.

    Registered before the generic ``{section}`` route, which refuses the
    section: the rate sizes a real liability and the art. 218 §2 exemption is
    guarded against the derived three-period window, so it goes through the
    validating writer rather than a raw form dump.  Filed-lock guarded and
    audit-logged.
    """
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.biztax import (
        clear_va_majoration,
        load_va_majoration_setting,
        save_va_majoration,
        truthy_flag,
    )

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        old = load_va_majoration_setting(conn, year)
        old_repr = f"{old.rate_pct}% exempt={old.exempt}" if old else None
        rate_pct = str(form.get("rate_pct") or "").strip()
        if not rate_pct:
            # No rate typed: drop the record rather than store a rateless row.
            if old is not None:  # nothing stored: nothing to withdraw, no reason asked
                clear_va_majoration(
                    conn, year, username=username, reason=str(form.get("reason") or "")
                )
            new_repr = None
        else:
            try:
                save_va_majoration(
                    conn,
                    year,
                    rate_pct=rate_pct,
                    basis=str(form.get("basis") or ""),
                    exempt=truthy_flag(form.get("exempt")),
                    exempt_basis=str(form.get("exempt_basis") or ""),
                    note=str(form.get("note") or ""),
                )
            except ValueError as exc:
                from fastapi import HTTPException

                raise HTTPException(400, str(exc)) from exc
            new = load_va_majoration_setting(conn, year)
            new_repr = f"{new.rate_pct}% exempt={new.exempt}"
        log_audit(
            conn,
            username,
            "update",
            "biztax_filing",
            f"{year}:va_majoration",
            {"va_majoration": {"old": old_repr, "new": new_repr}},
        )
        conn.commit()
        return RedirectResponse(f"/dashboard/biztax?year={year}", status_code=303)
    finally:
        conn.close()


@router.post("/biztax/filing/sme-rate", response_class=RedirectResponse)
async def dashboard_save_sme_rate(request: Request):
    """Set or clear the per-year art. 215 al. 3 reduced-rate decision.

    Registered before the generic ``{section}`` route, which refuses the
    section: the decision picks the rate the tax is computed at, so it goes
    through the validating writer (a basis is mandatory, and the stored flag
    is a real boolean rather than whatever the form dumped).  Filed-lock
    guarded and audit-logged.
    """
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.biztax import (
        SME_RATE_SECTION,
        clear_sme_rate,
        load_biztax_filing_data,
        save_sme_rate,
        truthy_flag,
    )

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)

        def _repr(data: dict | None) -> str | None:
            if not data:
                return None
            return f"{data.get('applies')} ({data.get('basis')})"

        old_repr = _repr(load_biztax_filing_data(conn, year, SME_RATE_SECTION))
        # An HTML checkbox posts nothing when unticked, so "off" is a real
        # answer here — but only a documented one: with no basis typed the
        # record is dropped rather than stored as an ungrounded "not SME".
        applies = truthy_flag(form.get("applies"))
        basis = str(form.get("basis") or "").strip()
        if not basis:
            if old_repr is not None:  # nothing stored: nothing to withdraw, no reason asked
                clear_sme_rate(conn, year, username=username, reason=str(form.get("reason") or ""))
            new_repr = None
        else:
            save_sme_rate(
                conn,
                year,
                applies=applies,
                basis=basis,
                note=str(form.get("note") or ""),
            )
            new_repr = _repr(load_biztax_filing_data(conn, year, SME_RATE_SECTION))
        log_audit(
            conn,
            username,
            "update",
            "biztax_filing",
            f"{year}:sme_rate",
            {"sme_rate": {"old": old_repr, "new": new_repr}},
        )
        conn.commit()
        return RedirectResponse(f"/dashboard/biztax?year={year}", status_code=303)
    finally:
        conn.close()


#: The sections the BizTax page's forms post to the generic route below. The others
#: have their own audited routes and writers; anything else, the retired enrolled-tax
#: alias included, is refused rather than stored as an unaudited row.
_GENERIC_FILING_SECTIONS = frozenset({"IV", "V", "VI_carryforward", "IX", "X", "XI"})


@router.post("/biztax/filing/{section}", response_class=RedirectResponse)
async def dashboard_save_biztax_filing(request: Request, section: str):
    """Save manual biztax filing section data from the dashboard form."""
    from fastapi import HTTPException

    from komptine.biztax import save_biztax_filing_data

    if section not in _GENERIC_FILING_SECTIONS:
        raise HTTPException(
            400, f"BizTax section {section!r} is not edited here: it has a dedicated writer or none"
        )
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        data = {k: v for k, v in form.items() if k != "year"}
        try:
            save_biztax_filing_data(conn, year, section, data)
        except ValueError as exc:  # junk Cadre X amounts
            raise HTTPException(400, str(exc)) from exc
        conn.commit()
        return RedirectResponse(
            f"/dashboard/biztax?year={year}",
            status_code=303,
        )
    finally:
        conn.close()


@router.get("/biztax/fill-sheet", response_class=HTMLResponse)
def dashboard_biztax_fill_sheet(request: Request):
    """The ISoc return on the official 275.1.A / 275U codes, ready to type.

    komptine has no XBRL export (it never had the SPF taxonomy — see
    ``komptine.biztax_fillsheet``): the return is typed on the BizTax website,
    and this page says what goes in each code, in the website's amount
    format. A stub year of a long first exercise redirects to the exercise
    end year, like the BizTax page; books with no journal entry up to the year
    redirect to the BizTax page, which says there is nothing to compute yet.

    Superuser only, like the BizTax page it is derived from: ``/dashboard/biztax``
    is in no allowlist of auth.py, so every other role is refused before this runs; the
    in-route gate refuses the fiscaliste too.
    """
    _require_accounting_user(request)
    from komptine.biztax import exercise_for_year, nothing_to_compute
    from komptine.biztax_fillsheet import compute_fill_sheet, linked_company_connection

    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "biztax-fill-sheet")
        year = ctx["year"]
        if not isinstance(year, int):
            return HTMLResponse(
                html.escape(_t(request, "Select a specific year first.")), status_code=400
            )
        if nothing_to_compute(conn, year):
            return RedirectResponse(f"/dashboard/biztax?year={year}", status_code=303)
        exercise = exercise_for_year(conn, year)
        if exercise[-1] != year:
            return RedirectResponse(
                f"/dashboard/biztax/fill-sheet?year={exercise[-1]}", status_code=303
            )
        with linked_company_connection(conn, year) as linked_conn:
            ctx["sheet"] = compute_fill_sheet(conn, year, linked_conn=linked_conn)
        return templates.TemplateResponse(request, "biztax_fill_sheet.html", context=ctx)
    finally:
        conn.close()


@router.get("/vehicles", response_class=HTMLResponse)
def dashboard_vehicles(request: Request):
    """Render the vehicle register and CO2-based deductibility page."""
    from komptine.vehicles import (
        compute_vehicle_deductibility,
        compute_vehicle_dna,
        list_expense_accounts,
        list_vehicles,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vehicles")
        year = ctx["year"]
        # A concrete-year view lists only the vehicles held during that year —
        # one acquired later (or disposed of earlier) is not part of that year's
        # register.  The
        # year-agnostic view keeps the full fleet.
        vehicles = list_vehicles(
            conn,
            include_inactive=True,
            held_from=exercise_start(conn, year) if isinstance(year, int) else None,
            held_through=exercise_end(conn, year) if isinstance(year, int) else None,
        )
        vehicle_data = []
        for v in vehicles:
            d = {
                "id": v.id,
                "license_plate": v.license_plate,
                "description": v.description,
                "fuel_type": v.fuel_type,
                "co2_gkm": v.co2_gkm,
                "acquisition_date": v.acquisition_date,
                "disposal_date": v.disposal_date,
                "is_active": v.is_active,
                "expense_accounts": list_expense_accounts(conn, v.id),
            }
            if isinstance(year, int) and not ctx["sole_proprietor"]:
                d["deductibility_pct"] = compute_vehicle_deductibility(v, year)
            vehicle_data.append(d)
        ctx["vehicles"] = vehicle_data
        if isinstance(year, int) and not ctx["sole_proprietor"]:
            ctx["vehicle_dna"] = compute_vehicle_dna(conn, year)
        else:
            ctx["vehicle_dna"] = None

        acct_rows = conn.execute(
            "SELECT code, label FROM accounts WHERE code LIKE '6%' ORDER BY code"
        ).fetchall()
        ctx["expense_account_options"] = [
            {"code": r["code"], "label": r["label"]} for r in acct_rows
        ]

        return templates.TemplateResponse(request, "vehicles.html", context=ctx)
    finally:
        conn.close()


@router.post("/vehicles/add", response_class=RedirectResponse)
async def dashboard_add_vehicle(request: Request):
    """Add a new vehicle from the dashboard form, audited as the API does."""
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.vehicles import add_vehicle

    conn = _conn(request)
    try:
        form = await request.form()
        co2 = form.get("co2_gkm")
        fields = {
            "description": str(form["description"]),
            "fuel_type": str(form["fuel_type"]),
            "acquisition_date": str(form["acquisition_date"]),
            "co2_gkm": int(co2) if co2 else None,
            "license_plate": str(form["license_plate"]) if form.get("license_plate") else None,
            "order_date": str(form["order_date"]) if form.get("order_date") else None,
        }
        vehicle_id = add_vehicle(conn, _commit=False, **fields)
        log_audit(
            conn,
            require_authenticated_user(request),
            "create",
            "vehicle",
            vehicle_id,
            {"vehicle": {"old": None, "new": fields}},
        )
        conn.commit()
        year = form.get("year", "")
        return RedirectResponse(
            f"/dashboard/vehicles?year={year}" if year else "/dashboard/vehicles",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/vehicles/{vehicle_id}/add-account", response_class=RedirectResponse)
async def dashboard_add_vehicle_account(request: Request, vehicle_id: str):
    """Map an expense account to a vehicle, audited as the API does."""
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.vehicles import add_expense_account

    conn = _conn(request)
    try:
        form = await request.form()
        account_code = str(form["account_code"])
        add_expense_account(conn, vehicle_id, account_code, _commit=False)
        mapping = {"vehicle_id": vehicle_id, "account_code": account_code}
        log_audit(
            conn,
            require_authenticated_user(request),
            "create",
            "vehicle_expense_mapping",
            f"{vehicle_id}/{account_code}",
            {"mapping": {"old": None, "new": mapping}},
        )
        conn.commit()
        year = form.get("year", "")
        return RedirectResponse(
            f"/dashboard/vehicles?year={year}" if year else "/dashboard/vehicles",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/vehicles/{vehicle_id}/remove-account", response_class=RedirectResponse)
async def dashboard_remove_vehicle_account(request: Request, vehicle_id: str):
    """Remove an expense account mapping from a vehicle, audited as the API does."""
    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.vehicles import remove_expense_account

    conn = _conn(request)
    try:
        form = await request.form()
        account_code = str(form["account_code"])
        remove_expense_account(conn, vehicle_id, account_code, _commit=False)
        mapping = {"vehicle_id": vehicle_id, "account_code": account_code}
        log_audit(
            conn,
            require_authenticated_user(request),
            "delete",
            "vehicle_expense_mapping",
            f"{vehicle_id}/{account_code}",
            {"mapping": {"old": mapping, "new": None}},
        )
        conn.commit()
        year = form.get("year", "")
        return RedirectResponse(
            f"/dashboard/vehicles?year={year}" if year else "/dashboard/vehicles",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/vehicles/{vehicle_id}/delete", response_class=RedirectResponse)
async def dashboard_delete_vehicle(request: Request, vehicle_id: str):
    """Delete a vehicle, audited as the API does."""
    from dataclasses import asdict

    from fastapi import HTTPException

    from komptine.audit import log_audit
    from komptine.auth import require_authenticated_user
    from komptine.vehicles import delete_vehicle, get_vehicle

    conn = _conn(request)
    try:
        form = await request.form()
        vehicle = get_vehicle(conn, vehicle_id)
        if vehicle is None:
            raise HTTPException(404, f"Vehicle {vehicle_id!r} not found")
        username = require_authenticated_user(request)
        # One transaction: the unlinks, their audits, the deletion and its audit row.
        delete_vehicle(conn, vehicle_id, username=username, _commit=False)
        log_audit(
            conn,
            username,
            "delete",
            "vehicle",
            vehicle_id,
            {"vehicle": {"old": asdict(vehicle), "new": None}},
        )
        conn.commit()
        year = form.get("year", "")
        return RedirectResponse(
            f"/dashboard/vehicles?year={year}" if year else "/dashboard/vehicles",
            status_code=303,
        )
    finally:
        conn.close()


@router.get("/vat", response_class=HTMLResponse)
def dashboard_vat(request: Request):
    """Render the VAT reconciliation page (issue #8).

    Per-period submitted-vs-computed net VAT with cumulative totals,
    highlighting timing mismatches that should converge over time.
    """
    from komptine.vat import (
        ALL_GRIDS,
        _normalize_grid_keys,
        compute_vat_return,
        parse_submission_grids,
        reconciliation_summary,
        submission_is_filed,
        vat_balance_trend,
        vat_date_discrepancies,
    )
    from komptine.vat_filing import filing_mode

    zero_grids = {g: Decimal("0") for g in ALL_GRIDS}

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vat")
        # A company whose returns komptine prepares: the page points to them.
        ctx["vat_filing_mode"] = filing_mode(conn)
        # One dict for the whole page: the per-line VAT-deductibility map does
        # not depend on the period, so every quarter below reuses it.
        vat_cache: dict = {}
        rows = reconciliation_summary(conn, _cache=vat_cache)

        # Load submitted grids from vat_submissions
        sub_rows = conn.execute(
            "SELECT year, period, submission_date, grid_data, notes FROM vat_submissions "
            "WHERE period_type = 'quarter' ORDER BY year, period"
        ).fetchall()
        visible_periods = {(r.year, r.period) for r in rows}
        ctx["submission_notes"] = [
            sr for sr in sub_rows if sr["notes"] and (sr["year"], sr["period"]) in visible_periods
        ]
        # Filed quarters only: the template shows — for any other quarter.
        submitted_grids: dict[str, dict[str, Decimal]] = {}
        for sr in sub_rows:
            if not submission_is_filed(sr["grid_data"], submission_date=sr["submission_date"]):
                # Explicitly-not-filed marker row: no submitted grids, the
                # same as a quarter with no row at all.  A filed nil return
                # keeps its zeros.
                continue
            raw = _normalize_grid_keys(parse_submission_grids(sr["grid_data"]))
            submitted_grids[f"{sr['year']}-{sr['period']}"] = {
                g: Decimal(raw.get(g, "0")) for g in ALL_GRIDS
            }

        year_subtotals: dict[int, dict[str, Decimal | None]] = {}
        computed_grids: dict[str, dict[str, Decimal]] = {}
        computed_grid_yr: dict[int, dict[str, Decimal]] = {}
        submitted_grid_yr: dict[int, dict[str, Decimal]] = {}

        for r in rows:
            key = f"{r.year}-{r.period}"
            yr = year_subtotals.setdefault(
                r.year,
                {
                    "submitted_pay": Decimal("0"),
                    "submitted_recover": Decimal("0"),
                    "submitted_net": Decimal("0"),
                    "computed_pay": Decimal("0"),
                    "computed_recover": Decimal("0"),
                    "computed_net": Decimal("0"),
                    "period_delta": Decimal("0"),
                    "has_submitted": False,
                },
            )
            if r.submitted_net is not None:
                yr["has_submitted"] = True
                yr["submitted_pay"] += r.submitted_pay
                yr["submitted_recover"] += r.submitted_recover
                yr["submitted_net"] += r.submitted_net
            yr["computed_pay"] += r.computed_pay
            yr["computed_recover"] += r.computed_recover
            yr["computed_net"] += r.computed_net
            yr["period_delta"] += r.period_delta

            try:
                vr = compute_vat_return(conn, r.year, r.period, r.period_type, _cache=vat_cache)
                computed_grids[key] = vr.grids
            except Exception:
                computed_grids[key] = dict(zero_grids)

            cyr = computed_grid_yr.setdefault(r.year, dict(zero_grids))
            for g in ALL_GRIDS:
                cyr[g] += computed_grids[key].get(g, Decimal("0"))

            sg = submitted_grids.get(key, zero_grids)
            syr = submitted_grid_yr.setdefault(r.year, dict(zero_grids))
            for g in ALL_GRIDS:
                syr[g] += sg.get(g, Decimal("0"))

        all_discrepancies = []
        seen_disc: set[str] = set()
        for r in rows:
            for d in vat_date_discrepancies(conn, r.year, r.period):
                if d.document_id not in seen_disc:
                    seen_disc.add(d.document_id)
                    all_discrepancies.append(d)

        ctx["rows"] = rows
        ctx["year_subtotals"] = year_subtotals
        ctx["computed_grids"] = computed_grids
        ctx["submitted_grids"] = submitted_grids
        ctx["computed_grid_yr"] = computed_grid_yr
        ctx["submitted_grid_yr"] = submitted_grid_yr
        ctx["zero_grids"] = zero_grids
        ctx["discrepancies"] = all_discrepancies
        grand_total = {
            "submitted_pay": Decimal("0"),
            "submitted_recover": Decimal("0"),
            "submitted_net": Decimal("0"),
            "computed_pay": Decimal("0"),
            "computed_recover": Decimal("0"),
            "computed_net": Decimal("0"),
            "period_delta": Decimal("0"),
            "has_submitted": False,
        }
        for ys in year_subtotals.values():
            if ys["has_submitted"]:
                grand_total["has_submitted"] = True
                grand_total["submitted_pay"] += ys["submitted_pay"]
                grand_total["submitted_recover"] += ys["submitted_recover"]
                grand_total["submitted_net"] += ys["submitted_net"]
            grand_total["computed_pay"] += ys["computed_pay"]
            grand_total["computed_recover"] += ys["computed_recover"]
            grand_total["computed_net"] += ys["computed_net"]
            grand_total["period_delta"] += ys["period_delta"]
        ctx["grand_total"] = grand_total
        computed_grid_grand = dict(zero_grids)
        submitted_grid_grand = dict(zero_grids)
        for yr_grids in computed_grid_yr.values():
            for g in ALL_GRIDS:
                computed_grid_grand[g] += yr_grids.get(g, Decimal("0"))
        for yr_grids in submitted_grid_yr.values():
            for g in ALL_GRIDS:
                submitted_grid_grand[g] += yr_grids.get(g, Decimal("0"))
        ctx["computed_grid_grand"] = computed_grid_grand
        ctx["submitted_grid_grand"] = submitted_grid_grand
        ctx["total_submitted"] = rows[-1].cumulative_submitted if rows else Decimal("0")
        ctx["total_computed"] = rows[-1].cumulative_computed if rows else Decimal("0")
        ctx["cumulative_delta"] = rows[-1].cumulative_delta if rows else Decimal("0")

        trend_rows = vat_balance_trend(conn)
        ctx["net_vat_balance"] = trend_rows[-1].balance if trend_rows else Decimal("0")
        ctx["trend_rows"] = trend_rows

        return templates.TemplateResponse(request, "vat.html", context=ctx)
    finally:
        conn.close()


@router.get("/vat/filing", response_class=HTMLResponse)
def dashboard_vat_filing(request: Request):
    """The VAT returns komptine prepares: each quarter's status, then one quarter in full.

    For a company whose returns komptine files (``komptine.vat_filing``). The downloads are
    the API's (``/vat/export.xml`` and the listings'); komptine never files. Superuser only
    (absent from ``_NORMAL_USER_PREFIXES``), and the fiscaliste is refused in-route: the
    page names the customers.
    """
    from fastapi import HTTPException

    from komptine.exceptions import ValidationError
    from komptine.vat_filing import (
        GRID_NAMES,
        filing_mode,
        parse_quarter,
        prepare_return,
        quarters_overview,
    )
    from komptine.vat_listings import client_listing, intra_listing, period_over

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vat")
        mode = filing_mode(conn)
        ctx["mode"] = mode
        if mode is None:
            return templates.TemplateResponse(request, "vat_filing.html", context=ctx)
        today = datetime.date.today()
        quarters = quarters_overview(conn, today)
        requested = request.query_params.get("period")
        if requested:
            try:
                year, quarter = parse_quarter(requested)
            except ValidationError as exc:
                raise HTTPException(400, str(exc)) from exc
            if not mode.covers(year, quarter, "quarter"):
                raise HTTPException(
                    404, f"{display_name()} does not prepare the return of {requested}"
                )
        else:
            pending = [q for q in quarters if q.state != "filed"]
            chosen = pending[0] if pending else quarters[-1]
            year, quarter = chosen.year, chosen.quarter
        prepared = prepare_return(conn, year, quarter)
        ctx["quarters"] = quarters
        ctx["period"] = f"{year}-Q{quarter}"
        ctx["period_year"] = year
        ctx["period_quarter"] = quarter
        ctx["prepared"] = prepared
        # From the calendar, not the overview's state: a quarter waiting for the one
        # before can still be in progress. The listings' files wait for their period too.
        ctx["is_over"] = period_over(year, quarter, today)
        ctx["year_over"] = period_over(year, 4, today)
        ctx["grid_rows"] = [
            (grid, GRID_NAMES[grid], amount)
            for grid, amount in sorted(prepared.grids.items(), key=lambda item: int(item[0]))
            if amount
        ]
        ctx["intra"] = (
            intra_listing(conn, year, quarter)
            if any(prepared.grids[g] for g in ("44", "46", "48"))
            else None
        )
        ctx["client"] = client_listing(conn, year) if quarter == 4 else None
        return templates.TemplateResponse(request, "vat_filing.html", context=ctx)
    finally:
        conn.close()


@router.get("/vat/reclamation", response_class=HTMLResponse)
def dashboard_vat_reclamation(
    request: Request,
    year: Annotated[int, Query(ge=1000, le=9996)] | Literal["all"] | None = None,
    claim_year: Annotated[int, Query(ge=1000, le=9996)] | None = None,
):
    """Prepare the VAT claim for a chargeability year, defaulting to the window closing this year.

    The accountant's journal supplies candidate deductions in periods without a
    recorded return. The whole-ledger controls below help check earlier claims,
    archive coverage and expired deductions. Superuser on an authenticated instance.
    """
    from komptine.accountant_journal import journal_reclaimable_from_archive
    from komptine.vat import (
        DEDUCTION_WINDOW_YEARS,
        TIMEBAR_STATES,
        deduction_deadline,
        load_lost_deduction_confirmations,
        load_vat_write_offs,
        lost_vat_breakdown,
        parse_submission_grids,
        reconciliation_summary,
        submission_is_filed,
        unconfirmed_lost_candidates,
        vat_timebar_states,
        window_status,
    )
    from komptine.vat_claim_dossier import DossierUnavailableError, load_dossier
    from komptine.year_close import date_lock

    _require_superuser(request)
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vat")
        today = datetime.date.today()

        current_cohort = today.year - DEDUCTION_WINDOW_YEARS
        if claim_year is None:
            claim_year = year if isinstance(year, int) else current_cohort
        ctx["claim_year"] = claim_year
        ctx["claim_deadline"] = deduction_deadline(claim_year)
        ctx["claim_days_left"], ctx["claim_window"] = window_status(ctx["claim_deadline"], today)

        recorded = conn.execute(
            "SELECT period_type, period, submission_date, reference, grid_data "
            "FROM vat_submissions WHERE year = ? AND period_type IN ('quarter', 'month') "
            "ORDER BY period_type, period",
            (claim_year,),
        ).fetchall()
        ctx["claim_returns"] = [
            {
                "period": row["period"],
                "type": row["period_type"],
                "date": row["submission_date"],
                "reference": row["reference"],
                "grid_59": parse_submission_grids(row["grid_data"]).get("59"),
            }
            for row in recorded
            if submission_is_filed(row["grid_data"], submission_date=row["submission_date"])
        ]

        reclaim = journal_reclaimable_from_archive(conn, today=today)
        ctx["reclaim"] = reclaim
        ctx["claim_bookings"] = [
            booking
            for booking in reclaim["invoices"]
            if booking["chargeability_year"] == claim_year
        ]
        ctx["claim_group"] = next((g for g in reclaim["by_year"] if g["year"] == claim_year), None)
        ctx["claim_missing_vat"] = sum(
            (
                b["deducted_vat"]
                for b in ctx["claim_bookings"]
                if not b["has_copy"] and not b["to_reconcile"]
            ),
            Decimal("0"),
        )

        # All periods are retained for the comparison, including expired periods.
        recon_rows = []
        ctx["recon_decreases"] = Decimal("0")
        ctx["recon_increases"] = Decimal("0")
        for r in reconciliation_summary(conn):
            deadline = deduction_deadline(r.year)
            days_left, status = window_status(deadline, today)
            delta = r.period_delta if r.period_delta is not None else r.computed_net
            direction = "reclaim" if delta < 0 else ("pay" if delta > 0 else "none")
            if status != "expired" and r.submitted_net is not None:
                ctx["recon_decreases"] += max(-delta, Decimal("0"))
                ctx["recon_increases"] += max(delta, Decimal("0"))
            recon_rows.append(
                {
                    "period": f"{r.year}-Q{r.period}",
                    "filed": r.submitted_net is not None,
                    "submitted_net": r.submitted_net,
                    "computed_net": r.computed_net,
                    "delta": delta,
                    "direction": direction,
                    "deadline": deadline,
                    "days_left": days_left,
                    "status": status,
                }
            )
        ctx["recon_rows"] = recon_rows

        # View 3 — per-document time-bar state over the WHOLE ledger (art. 4 AR
        # n°3). Unlike views 1 and 2 this does not depend on the journal archive
        # existing: a document with no journal fact is reported as UNKNOWN rather
        # than omitted, and the coverage table states how much of each filed
        # period's grid 59 the archive can actually account for.
        timebar = vat_timebar_states(conn, today=today)
        ctx["timebar"] = timebar
        # The claim year has its own variable: ctx["year"] feeds every page's year cookie.
        ctx["claim_years"] = sorted(
            set(ctx["years"])
            | {claim_year, current_cohort}
            | {g["year"] for g in reclaim["by_year"]}
            | {d.chargeability_year for d in timebar.documents if d.chargeability_year is not None},
            reverse=True,
        )
        ctx["claim_to_review"] = [
            d
            for d in timebar.documents
            if d.chargeability_year == claim_year
            and d.counted
            and d.state in ("UNKNOWN", "E", "TIMING_UNKNOWN", "GRID_59_UNCONFIRMED")
        ]
        ctx["timebar_states"] = TIMEBAR_STATES
        ctx["timebar_totals"] = timebar.totals()
        ctx["timebar_by_window"] = timebar.totals_by_window()
        ctx["timebar_presence_only"] = timebar.presence_only_by_window()
        ctx["timebar_at_risk"] = timebar.at_risk()
        ctx["timebar_lost"] = sorted(timebar.lost(), key=lambda d: -d.vat_amount)[:25]
        ctx["timebar_unaccounted"] = timebar.unaccounted_total

        # State D booking: per expiry year, either the computed
        # pool (deductible/DNA split, ready to book) or the booked register
        # row linking its OD entry — the page must never keep advertising a
        # lost pool that has already been written off.
        booked_write_offs = load_vat_write_offs(conn)
        pools = lost_vat_breakdown(conn, today=today, report=timebar)
        # A write-off of a closed year cannot be cancelled (its entry cannot be
        # deleted): what differs is corrected in the open year.
        booked_dates = {
            row["id"]: row["entry_date"]
            for row in conn.execute(
                "SELECT id, entry_date FROM journal_entries "
                "WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps([w.entry_id for w in booked_write_offs.values()]),),
            )
        }
        ctx["vat_write_off_rows"] = [
            {
                "expiry_year": y,
                "pool": pools.get(y),
                "booked": booked_write_offs.get(y),
                "lock": (
                    date_lock(conn, booked_dates[booked_write_offs[y].entry_id])
                    if y in booked_write_offs
                    else None
                ),
            }
            for y in sorted(set(pools) | set(booked_write_offs))
        ]

        # Tier-2 queue: expired allocated UNKNOWN
        # documents in FILED quarters — each needs a recorded 'never deducted'
        # confirmation (mandatory basis) before its expiry year's pool can
        # include it. Confirmed ones are listed with their basis so the
        # decision stays visible until the year is booked.
        confirmations = load_lost_deduction_confirmations(conn)
        ctx["lost_candidates"] = sorted(
            unconfirmed_lost_candidates(timebar, confirmations),
            key=lambda d: (d.deadline or "", -d.vat_amount),
        )
        confirmed_ids = set(confirmations)
        ctx["lost_confirmed"] = sorted(
            (
                {"doc": d, "confirmation": confirmations[d.document_id]}
                for d in timebar.documents
                if d.document_id in confirmed_ids
            ),
            key=lambda r: (r["doc"].deadline or "", -r["doc"].vat_amount),
        )

        # Unresolved but still inside the window: the treatment can be established
        # and, if never deducted, claimed. Split on whether the document's own
        # quarter was filed — where it was, the VAT may already sit in that return
        # (komptine just lacks the journal), so it must not be read as unclaimed.
        # Headline sums cover COUNTED documents only (allocated to a bank tx or
        # an entry); presence-only ones are listed and summed apart, and undated
        # documents (own quarter unknowable) get their own figure so every
        # unresolved euro appears in exactly one of the three.
        unresolved = timebar.unresolved_in_window()
        ctx["timebar_unresolved"] = unresolved
        counted_unresolved = [d for d in unresolved if d.counted]
        ctx["timebar_unresolved_filed_vat"] = sum(
            (d.vat_amount for d in counted_unresolved if d.own_period_filed), Decimal("0")
        )
        ctx["timebar_unresolved_unfiled_vat"] = sum(
            (d.vat_amount for d in counted_unresolved if d.own_period_filed is False),
            Decimal("0"),
        )
        ctx["timebar_unresolved_undated_vat"] = sum(
            (d.vat_amount for d in counted_unresolved if d.own_period_filed is None),
            Decimal("0"),
        )
        ctx["timebar_unresolved_presence_vat"] = sum(
            (d.vat_amount for d in unresolved if not d.counted), Decimal("0")
        )
        e_open = timebar.non_deducted_in_window()
        ctx["timebar_e_open"] = e_open
        ctx["timebar_e_open_vat"] = sum((d.vat_amount for d in e_open), Decimal("0"))
        try:
            ctx["claim_dossier"] = load_dossier(conn, claim_year)
        except DossierUnavailableError:
            ctx["claim_dossier_unavailable"] = True
        return templates.TemplateResponse(request, "vat_reclamation.html", context=ctx)
    finally:
        conn.close()


@router.get("/vat/reclamation/{year}/pieces/{filename}")
def dashboard_vat_claim_pdf(request: Request, year: int, filename: str):
    """Download a PDF cited in the VAT claim dossier for this year."""
    from fastapi import HTTPException
    from fastapi.responses import FileResponse

    from komptine.utils import stored_file_headers
    from komptine.vat_claim_dossier import DossierUnavailableError, load_dossier

    _require_superuser(request)
    conn = _conn(request)
    try:
        dossier = load_dossier(conn, year)
    except DossierUnavailableError:
        dossier = None
    finally:
        conn.close()
    if dossier is None or filename not in dossier.pdfs:
        raise HTTPException(404, "Pièce indisponible.")
    return FileResponse(
        dossier.pdfs[filename],
        media_type="application/pdf",
        headers=stored_file_headers(filename, "application/pdf"),
    )


@router.post("/vat/write-off", response_class=RedirectResponse)
async def dashboard_post_vat_write_off(request: Request):
    """Book one expiry year's lost-VAT pool.

    Thin form wrapper over ``vat.post_vat_write_off`` — the pool and its
    deductible/DNA split are recomputed there from the live timebar, never
    taken from the form; only the expiry year and the mandatory basis travel.
    Refusals (window open, already booked, empty pool, no basis) come back
    as 400 with the writer's message.
    """
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.vat import post_vat_write_off

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        form = await request.form()
        expiry_year = int(form["expiry_year"])
        username = require_authenticated_user(request)
        try:
            post_vat_write_off(
                conn, expiry_year, username=username, basis=str(form.get("basis") or "")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse("/dashboard/vat/reclamation", status_code=303)
    finally:
        conn.close()


@router.post("/vat/write-off/delete", response_class=RedirectResponse)
async def dashboard_delete_vat_write_off(request: Request):
    """Reverse a booked VAT write-off — register row and OD entry together."""
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.vat import delete_vat_write_off

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        form = await request.form()
        expiry_year = int(form["expiry_year"])
        username = require_authenticated_user(request)
        try:
            delete_vat_write_off(
                conn, expiry_year, username=username, reason=str(form.get("reason") or "")
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse("/dashboard/vat/reclamation", status_code=303)
    finally:
        conn.close()


@router.post("/vat/confirm-lost", response_class=RedirectResponse)
async def dashboard_confirm_lost_deduction(request: Request):
    """Record that a filed-quarter document's VAT was never deducted (tier 2).

    Thin form wrapper over ``vat.confirm_lost_deduction`` — the document's
    eligibility (expired allocated UNKNOWN, filed quarter, year not booked)
    is re-derived there; only the document id and the mandatory basis travel.
    """
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.vat import confirm_lost_deduction

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        form = await request.form()
        username = require_authenticated_user(request)
        try:
            confirm_lost_deduction(
                conn,
                str(form["document_id"]),
                username=username,
                basis=str(form.get("basis") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse("/dashboard/vat/reclamation", status_code=303)
    finally:
        conn.close()


@router.post("/vat/confirm-lost/clear", response_class=RedirectResponse)
async def dashboard_clear_lost_deduction(request: Request):
    """Undo a 'never deducted' confirmation (mandatory reason, audited)."""
    from fastapi import HTTPException

    from komptine.auth import require_authenticated_user
    from komptine.vat import clear_lost_deduction_confirmation

    conn = _conn(request)
    try:
        _require_accounting_user(request)
        form = await request.form()
        username = require_authenticated_user(request)
        try:
            clear_lost_deduction_confirmation(
                conn,
                str(form["document_id"]),
                username=username,
                reason=str(form.get("reason") or ""),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return RedirectResponse("/dashboard/vat/reclamation", status_code=303)
    finally:
        conn.close()


@router.get("/vat/detail", response_class=HTMLResponse)
def dashboard_vat_detail(request: Request):
    """Render the VAT detail page for a single quarter."""
    from komptine.vat import vat_detail

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vat")
        params = request.query_params
        year, period, period_type = _vat_period(
            params.get("year", ctx["year"]),
            params.get("period", 1),
            params.get("period_type", "quarter"),
        )

        lines = vat_detail(conn, year, period, period_type)
        output_lines = [ln for ln in lines if ln.direction == "output"]
        input_lines = [ln for ln in lines if ln.direction == "input"]

        ctx["year"] = year
        ctx["period"] = period
        ctx["period_type"] = period_type
        ctx["output_lines"] = output_lines
        ctx["input_lines"] = input_lines
        ctx["output_total"] = sum(ln.vat_amount for ln in output_lines)
        ctx["input_total"] = sum(ln.vat_amount for ln in input_lines)
        ctx["net"] = ctx["output_total"] - ctx["input_total"]
        return templates.TemplateResponse(request, "vat_detail.html", context=ctx)
    finally:
        conn.close()


#: The periods a VAT page reads, and the last one of each in a year.
_VAT_PERIOD_TYPES = {"quarter": 4, "month": 12}


def _vat_period(year: object, period: object, period_type: str) -> tuple[int, int, str]:
    """A VAT page's ``year``, ``period`` and ``period_type``, checked.

    A year or period that is not a whole number, a quarter outside 1–4, a month outside
    1–12 or another ``period_type`` answers 400, before the date arithmetic of
    ``vat._get_period_dates`` (which would raise ``ValueError``, ``KeyError`` or
    ``IllegalMonthError``).
    """
    from fastapi import HTTPException

    try:
        year_number, period_number = int(year), int(period)
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            400, "year and period must be whole numbers, e.g. ?year=2025&period=1"
        ) from exc
    last = _VAT_PERIOD_TYPES.get(period_type)
    if last is None or not 1 <= period_number <= last:
        raise HTTPException(
            400,
            "period must be a quarter from 1 to 4 (period_type=quarter)"
            " or a month from 1 to 12 (period_type=month)",
        )
    return year_number, period_number, period_type


def _grid_detail_query(request: Request) -> tuple[int, int, str, str]:
    """``year``, ``period``, ``period_type`` and ``grid`` of a grid-detail request.

    A missing one answers 400; it raised a KeyError (500). A malformed or
    out-of-range one answers 400 too (:func:`_vat_period`).
    """
    from fastapi import HTTPException

    params = request.query_params
    try:
        year, period, grid = params["year"], params["period"], params["grid"]
    except KeyError as exc:
        raise HTTPException(400, "year, period and grid are required") from exc
    year_number, period_number, period_type = _vat_period(
        year, period, params.get("period_type", "quarter")
    )
    return year_number, period_number, period_type, grid


@router.get("/vat/grid-detail", response_class=HTMLResponse)
def dashboard_vat_grid_detail(request: Request):
    """Render the detail page for a single VAT grid code in a period."""
    from komptine.vat import GRID_LABELS, vat_grid_detail

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "vat")
        year, period, period_type, grid = _grid_detail_query(request)

        items = vat_grid_detail(conn, year, period, grid, period_type)
        total = sum(item.grid_contribution for item in items)

        ctx["year"] = year
        ctx["period"] = period
        ctx["period_type"] = period_type
        ctx["grid"] = grid
        ctx["grid_label"] = GRID_LABELS.get(grid) or _t(request, "Grid {grid}", grid=grid)
        ctx["items"] = items
        ctx["total"] = total
        return templates.TemplateResponse(request, "vat_grid_detail.html", context=ctx)
    finally:
        conn.close()


@router.get("/vat/grid-detail.xlsx")
def dashboard_vat_grid_detail_export(request: Request):
    """Export the VAT grid-detail items for a period to Excel."""

    from komptine.excel import write_vat_grid_detail_xlsx
    from komptine.vat import vat_grid_detail

    conn = _conn(request)
    try:
        year, period, period_type, grid = _grid_detail_query(request)

        items = vat_grid_detail(conn, year, period, grid, period_type)

        tmp = export_file(".xlsx")
        write_vat_grid_detail_xlsx(items, grid, tmp)
        period_label = f"{period_type[0].upper()}{period}"
        return export_response(
            tmp,
            media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            filename=f"vat_grid_{grid}_{year}_{period_label}.xlsx",
        )
    finally:
        conn.close()


@router.get("/documents", response_class=HTMLResponse)
def dashboard_documents(request: Request):
    """Render the documents view with journal/bank links."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "documents")
        all_years = ctx["year"] == "all"
        year = ctx["year"]
        years = ctx["years"]

        date_range = "all" if all_years else request.query_params.get("date_range", str(year))
        custom_from = request.query_params.get("from_date", "")
        custom_to = request.query_params.get("to_date", "")

        from_date: str | None = None
        to_date: str | None = None
        if date_range == "all":
            from_date = exercise_start(conn, min(years))
            to_date = exercise_end(conn, max(years))
        elif date_range == "custom" and custom_from and custom_to:
            from_date = custom_from
            to_date = custom_to
        elif date_range != "custom":
            try:
                range_year = int(date_range)
                from_date = exercise_start(conn, range_year)
                to_date = exercise_end(conn, range_year)
            except ValueError:
                pass

        all_docs = _get_linked_documents(
            conn,
            year,
            "all",
            from_date=from_date,
            to_date=to_date,
        )

        # Filtering (status/type/dupes pills) happens client-side, like /dashboard/bank.
        documents = all_docs
        if all_years:
            ctx["all_years_total"] = len(documents)
            documents = documents[:50]

        ctx["documents"] = documents
        ctx["date_range"] = date_range
        ctx["custom_from"] = custom_from
        ctx["custom_to"] = custom_to
        ctx["stats"] = {
            "total": len(all_docs),
            "matched": sum(1 for d in all_docs if d.status == "matched" and not d.duplicate_of),
            "partial": sum(1 for d in all_docs if d.status == "partial" and not d.duplicate_of),
            "booked": sum(1 for d in all_docs if d.status == "booked" and not d.duplicate_of),
            "unmatched": sum(1 for d in all_docs if d.status == "unmatched" and not d.duplicate_of),
            "duplicates": sum(1 for d in all_docs if d.duplicate_of),
        }
        return templates.TemplateResponse(request, "documents.html", context=ctx)
    finally:
        conn.close()


@router.get("/documents/search")
def dashboard_documents_search(request: Request):
    """Server-side search across all documents (used by all-years and fallback modes)."""
    conn = _conn(request)
    try:
        q = (request.query_params.get("q") or "").strip()
        doc_filter = request.query_params.get("filter", "all")
        hide_dupes = request.query_params.get("hide_dupes") == "1"
        only_dupes = request.query_params.get("only_dupes") == "1"

        if not q:
            return JSONResponse([])

        years = _available_years(conn)
        from_date = exercise_start(conn, min(years))
        to_date = exercise_end(conn, max(years))

        all_docs = _get_linked_documents(
            conn, min(years), "all", from_date=from_date, to_date=to_date
        )

        documents = all_docs
        if doc_filter == "purchase":
            documents = [d for d in documents if d.document_type == "purchase_invoice"]
        elif doc_filter == "sale":
            documents = [d for d in documents if d.document_type == "sale_invoice"]
        elif doc_filter == "credit_note":
            documents = [
                d
                for d in documents
                if d.document_type in ("credit_note_purchase_reversal", "credit_note_sale_reversal")
            ]
        elif doc_filter == "unmatched":
            documents = [d for d in documents if d.status == "unmatched"]
        elif doc_filter == "matched":
            documents = [d for d in documents if d.status == "matched"]
        elif doc_filter == "not_matched":
            documents = [d for d in documents if d.status != "matched"]
        if only_dupes:
            documents = [d for d in documents if d.duplicate_of]
        elif hide_dupes:
            documents = [d for d in documents if not d.duplicate_of]

        # 'entity=' field search: entity=ID (exact) or entity=name (substring),
        # mirroring the bank page's field-prefix syntax.
        entity_field = re.match(r"^entity\s*=\s*(.+)$", q, re.IGNORECASE)
        if entity_field:
            value = entity_field.group(1).strip()
            if value.isdigit():
                entity_id = int(value)
                matched = [d for d in documents if d.entity_id == entity_id]
            else:
                value_lower = value.lower()
                matched = [
                    d for d in documents if value_lower in (d.supplier_or_customer or "").lower()
                ]
        else:
            q_lower = q.lower()
            q_vat_norm = re.sub(r"[^A-Z0-9]", "", q.upper())
            if len(q_vat_norm) >= 2 and q_vat_norm[:2].isalpha():
                q_vat_norm = q_vat_norm[2:]
            if q_vat_norm.startswith("0") and len(q_vat_norm) == 10:
                q_vat_norm = q_vat_norm[1:]
            q_vat_norm = q_vat_norm.lower()

            matched = []
            for d in documents:
                searchable = " ".join(
                    [
                        d.supplier_or_customer or "",
                        d.document_number or "",
                        str(d.amount_incl_vat),
                        d.source_file,
                        d.id,
                        d.file_key,
                        d.duplicate_of or "",
                        d.structured_comm,
                        d.filename,
                    ]
                ).lower()
                if q_lower in searchable or (
                    q_vat_norm and q_vat_norm in (d.supplier_vat or "").lower()
                ):
                    matched.append(d)

        results = []
        for d in matched:
            results.append(
                {
                    "id": d.id,
                    "document_date": d.document_date,
                    "entity_id": d.entity_id,
                    "supplier_or_customer": d.supplier_or_customer,
                    "document_number": d.document_number,
                    "document_type": d.document_type,
                    "amount_incl_vat": str(d.amount_incl_vat),
                    "currency": d.currency,
                    "status": d.status,
                    "duplicate_of": d.duplicate_of,
                    "has_file": d.has_file,
                    "source_file": d.source_file,
                    "file_key": d.file_key,
                    "filename": d.filename,
                    "structured_comm": d.structured_comm,
                    "supplier_vat": d.supplier_vat,
                    "journal_entries": d.journal_entries,
                    "allocations": [
                        {
                            "bank_tx_id": a["bank_tx_id"],
                            "amount": str(a["amount"]),
                            "tx_date": a["tx_date"],
                            "counterparty": a["counterparty"],
                            "tx_amount": str(a["tx_amount"]),
                        }
                        for a in d.allocations
                    ],
                    "vat_lines": d.vat_lines,
                }
            )
        return JSONResponse(results)
    finally:
        conn.close()


@router.get("/documents/pending-addressee", response_class=HTMLResponse)
def dashboard_documents_pending_addressee(request: Request):
    """Review queue: documents with no addressee (beneficiary) assigned yet.

    A NULL ``addressee_entity_id`` means "for whose account is this?" has not
    been decided. These are surfaced here so each is explicitly attributed
    rather than silently defaulting to the own company.
    """
    from komptine.documents import list_documents_pending_addressee

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "documents")
        pending = list_documents_pending_addressee(conn)
        names = {
            r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entities").fetchall()
        }
        ctx["documents"] = [
            {
                "id": d.id,
                "document_date": d.document_date,
                "document_type": d.document_type,
                "supplier_or_customer": d.supplier_or_customer,
                "document_number": d.document_number,
                "amount_incl_vat": d.amount_incl_vat,
                "currency": d.currency,
                "entity_id": d.entity_id,
                "entity_name": names.get(d.entity_id),
            }
            for d in pending
        ]
        return templates.TemplateResponse(request, "documents_pending_addressee.html", context=ctx)
    finally:
        conn.close()


@router.get("/documents/upload", response_class=HTMLResponse)
def dashboard_upload_document(request: Request):
    """Render the document upload page with AI parsing."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "upload")
        return templates.TemplateResponse(request, "upload_document.html", context=ctx)
    finally:
        conn.close()


@router.get("/documents/bulk-upload", response_class=HTMLResponse)
def dashboard_bulk_upload(request: Request):
    """Render the bulk file upload page."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "upload")
        return templates.TemplateResponse(request, "bulk_upload.html", context=ctx)
    finally:
        conn.close()


@router.get("/files/unparsed", response_class=HTMLResponse)
def dashboard_unparsed_files(request: Request):
    """Render the unparsed files review page."""
    from pathlib import PurePosixPath

    from komptine.documents import list_unparsed_files

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "unparsed-files")
        all_files = list_unparsed_files(conn, include_skipped=True)  # shown dimmed, to unmark

        xml_slugs: set[str] = set()
        non_xml: list[dict] = []
        for f in all_files:
            stem = PurePosixPath(f["filename"]).stem
            if f["filename"].lower().endswith(".xml"):
                xml_slugs.add(stem)
            else:
                d = {
                    "id": f["id"],
                    "filename": f["filename"],
                    "file_size": f["file_size"],
                    "page_count": f["page_count"],
                    "skip_parse": f["skip_parse"],
                    "notes": f["notes"] or "",
                    "parse_error": f["parse_error"],
                    "created_at": f["created_at"],
                    "parse_attempt_count": f["parse_attempt_count"],
                }
                non_xml.append(d)

        for d in non_xml:
            stem = PurePosixPath(d["filename"]).stem
            d["has_xml"] = stem in xml_slugs

        skipped_count = sum(1 for d in non_xml if d["skip_parse"])
        ctx["files"] = non_xml
        ctx["skipped_count"] = skipped_count
        return templates.TemplateResponse(request, "unparsed_files.html", context=ctx)
    finally:
        conn.close()


@router.get("/files/parsed", response_class=HTMLResponse)
def dashboard_parsed_files(request: Request):
    """Render the parsed-but-undocumented files page."""
    from komptine.documents import list_parsed_undocumented_files

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "unparsed-files")
        files = list_parsed_undocumented_files(conn)
        ctx["files"] = files
        return templates.TemplateResponse(request, "parsed_files.html", context=ctx)
    finally:
        conn.close()


@router.put("/files/{file_id}/toggle-skip")
def dashboard_toggle_skip(request: Request, file_id: str):
    """Toggle skip_parse on a document file."""
    from komptine.documents import get_document_file, set_skip_parse
    from komptine.exceptions import KomptineError

    conn = _conn(request)
    try:
        df = get_document_file(conn, file_id)
        if df is None:
            raise KomptineError(f"File {file_id} not found")
        new_val = not df.skip_parse
        set_skip_parse(conn, file_id, new_val)
        return {"skip_parse": new_val}
    finally:
        conn.close()


@router.put("/files/{file_id}/notes")
def dashboard_set_file_notes(request: Request, file_id: str, body: dict):
    """Save notes on a document file."""
    from komptine.documents import get_document_file, set_file_notes
    from komptine.exceptions import KomptineError

    conn = _conn(request)
    try:
        df = get_document_file(conn, file_id)
        if df is None:
            raise KomptineError(f"File {file_id} not found")
        set_file_notes(conn, file_id, body["notes"])
        return {"notes": body["notes"]}
    finally:
        conn.close()


_BANK_TX_BASE_SQL = (
    "SELECT bt.id, bt.bank_account, bt.tx_date, bt.booking_date, "
    "bt.amount, bt.currency, bt.counterparty_name, "
    "bt.counterparty_account, bt.structured_comm, bt.free_comm, "
    "bt.bank_ref, bt.account_locked, bt.doc_not_required, bt.entity_id, "
    "e.name AS entity_name, "
    "COALESCE(agg.alloc_total, 0) AS alloc_total, "
    "COALESCE(agg.alloc_count, 0) AS alloc_count, "
    "COALESCE(off.offset_total, 0) AS offset_total, "
    "tgt.target_code, tgt.target_label, "
    "iv.source_bank_transaction_id AS implied_vat_source "
    "FROM bank_transactions bt "
    "LEFT JOIN entities e ON e.id = bt.entity_id "
    "LEFT JOIN ("
    "  SELECT bank_transaction_id, "
    f"    {sql_money_sum('allocated_amount')} AS alloc_total, "
    "    COUNT(*) AS alloc_count "
    "  FROM allocations GROUP BY bank_transaction_id"
    ") agg ON agg.bank_transaction_id = bt.id "
    "LEFT JOIN ("
    f"  SELECT bt_id, {sql_money_sum('amount')} AS offset_total FROM ("
    "    SELECT bank_transaction_id AS bt_id, amount FROM bank_transaction_offsets "
    "    UNION ALL "
    "    SELECT offset_transaction_id AS bt_id, amount FROM bank_transaction_offsets"
    "  ) GROUP BY bt_id"
    ") off ON off.bt_id = bt.id "
    "LEFT JOIN bank_transaction_implied_vat iv "
    "  ON iv.bank_transaction_id = bt.id "
    "LEFT JOIN ("
    "  SELECT je2.bank_transaction_id, "
    "    jel2.account_code AS target_code, "
    "    a2.label AS target_label "
    "  FROM journal_entries je2 "
    "  JOIN journal_entry_lines jel2 "
    "    ON jel2.entry_id = je2.id "
    "    AND jel2.account_code NOT LIKE '55%' "
    "  JOIN accounts a2 ON a2.code = jel2.account_code "
    "  WHERE jel2.id = ("
    "    SELECT MIN(jel3.id) "
    "    FROM journal_entry_lines jel3 "
    "    WHERE jel3.entry_id = je2.id "
    "      AND jel3.account_code NOT LIKE '55%'"
    "  )"
    ") tgt ON tgt.bank_transaction_id = bt.id "
)


def _enrich_bank_txs(
    tx_rows: list, iban_to_bank: dict[tuple[str, str], str], exempt: DocExemptInfo
) -> list[dict]:
    """Enrich raw bank transaction rows with doc status and target account info."""
    enriched = []
    for r in tx_rows:
        tx_id = r["id"]
        alloc_total = Decimal(str(r["alloc_total"]))
        offset_total = Decimal(str(r["offset_total"]))
        explained = alloc_total + offset_total
        amount = Decimal(r["amount"])
        has_doc = explained >= abs(amount)
        target_code = r["target_code"]
        target_account = None
        if target_code:
            target_account = {
                "code": target_code,
                "label": r["target_label"],
            }
        if r["doc_not_required"] or exempt.is_exempt(target_code, r["entity_id"]):
            doc_status = "N/A"
        elif has_doc:
            doc_status = "Documented" if alloc_total > Decimal("0") else "Offset"
        elif explained > Decimal("0"):
            doc_status = "Partial"
        elif r["implied_vat_source"]:
            doc_status = "Implied"
        else:
            doc_status = "Undocumented"
        enriched.append(
            {
                "id": tx_id,
                "tx_date": r["tx_date"],
                "booking_date": r["booking_date"],
                "amount": amount,
                "currency": r["currency"],
                "bank_account": r["bank_account"],
                "bank": iban_to_bank[(r["bank_account"], r["currency"])],
                "entity_id": r["entity_id"],
                "entity_name": r["entity_name"],
                "counterparty_name": r["entity_name"] or r["counterparty_name"],
                "counterparty_account": r["counterparty_account"],
                "structured_comm": r["structured_comm"],
                "free_comm": r["free_comm"],
                "bank_ref": r["bank_ref"],
                "doc_status": doc_status,
                "account_locked": bool(r["account_locked"]),
                "target_account": target_account,
                "alloc_count": int(r["alloc_count"]),
            }
        )
    return enriched


_BANK_FILTER_KEYS = ("doc", "attr", "direction", "lock", "fixed_assets")


def _bank_filter_params(request: Request) -> dict:
    """The bank-list filter parameters this request may apply."""
    return {k: request.query_params[k] for k in _BANK_FILTER_KEYS if k in request.query_params}


def _serialize_bank_tx(tx: dict) -> dict:
    """Serialize an enriched bank transaction to a JSON-safe dict."""
    return {
        "id": tx["id"],
        "tx_date": tx["tx_date"],
        "booking_date": tx["booking_date"],
        "amount": str(tx["amount"]),
        "currency": tx["currency"],
        "bank_account": tx["bank_account"],
        "bank": tx["bank"],
        "entity_id": tx["entity_id"],
        "entity_name": tx["entity_name"],
        "counterparty_name": tx["counterparty_name"],
        "counterparty_account": tx["counterparty_account"],
        "structured_comm": tx["structured_comm"],
        "free_comm": tx["free_comm"],
        "bank_ref": tx["bank_ref"],
        "doc_status": tx["doc_status"],
        "account_locked": tx["account_locked"],
        "target_code": tx["target_account"]["code"] if tx["target_account"] else None,
        "target_label": tx["target_account"]["label"] if tx["target_account"] else None,
        "alloc_count": tx["alloc_count"],
    }


def _filter_bank_txs(enriched: list[dict], tx_filter: str) -> list[dict]:
    """Apply a named filter to enriched bank transactions."""
    if tx_filter == "unallocated":
        return [t for t in enriched if t["doc_status"] in ("Undocumented", "Partial")]
    if tx_filter == "unattributed":
        return [t for t in enriched if not t["target_account"]]
    if tx_filter == "incoming":
        return [t for t in enriched if t["amount"] > Decimal("0")]
    if tx_filter == "outgoing":
        return [t for t in enriched if t["amount"] < Decimal("0")]
    if tx_filter == "open":
        return [t for t in enriched if t["alloc_count"] == 0 and t["doc_status"] == "Undocumented"]
    return enriched


def _apply_bank_filters(enriched: list[dict], params: dict) -> list[dict]:
    """Apply multiple filter params from the dashboard pill filters."""
    result = enriched
    doc = params.get("doc", "both")
    if doc == "undocumented":
        result = [t for t in result if t["doc_status"] == "Undocumented"]
    elif doc == "partial":
        result = [t for t in result if t["doc_status"] == "Partial"]
    elif doc == "documented":
        result = [t for t in result if t["doc_status"] not in ("Undocumented", "Partial")]

    attr = params.get("attr", "both")
    if attr == "unattributed":
        result = [t for t in result if not t["target_account"]]
    elif attr == "attributed":
        result = [t for t in result if t["target_account"]]

    direction = params.get("direction", "")
    if direction == "incoming":
        result = [t for t in result if t["amount"] > Decimal("0")]
    elif direction == "outgoing":
        result = [t for t in result if t["amount"] < Decimal("0")]

    lock = params.get("lock", "both")
    if lock == "locked":
        result = [t for t in result if t["account_locked"]]
    elif lock == "unlocked":
        result = [t for t in result if not t["account_locked"]]

    if params.get("fixed_assets") == "1":
        result = [
            t for t in result if t["target_account"] and t["target_account"]["code"].startswith("2")
        ]

    return result


@router.get("/bank", response_class=HTMLResponse)
def dashboard_bank(request: Request):
    """Render the bank transactions view."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "bank")
        all_years = ctx["year"] == "all"
        year = ctx["year"]

        if all_years:
            tx_rows = conn.execute(
                _BANK_TX_BASE_SQL + "GROUP BY bt.id ORDER BY bt.tx_date, bt.id"
            ).fetchall()
        else:
            tx_rows = conn.execute(
                _BANK_TX_BASE_SQL + "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
                "GROUP BY bt.id ORDER BY bt.tx_date, bt.id",
                [exercise_start(conn, year), exercise_end(conn, year)],
            ).fetchall()

        iban_to_bank = _bank_account_names(conn)
        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)

        enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)

        acct_rows = conn.execute(
            "SELECT code, label, account_type FROM accounts "
            "WHERE account_type IN ('expense', 'income', 'asset', 'liability', 'equity') "
            "AND code NOT LIKE '55%' "
            "ORDER BY code"
        ).fetchall()
        ctx["available_accounts"] = [
            {"code": r["code"], "label": r["label"], "type": r["account_type"]} for r in acct_rows
        ]

        ba_rows = conn.execute(
            "SELECT iban, currency, label FROM bank_accounts ORDER BY iban, currency"
        ).fetchall()
        ctx["bank_accounts"] = [
            {"iban": r["iban"], "bank": r["label"] or iban_to_bank[(r["iban"], r["currency"])]}
            for r in ba_rows
        ]

        transactions = enriched

        if all_years:
            ctx["all_years_total"] = len(transactions)
            transactions = transactions[-50:]
        elif len(enriched) > 50:
            ctx["total_count"] = len(enriched)
            transactions = enriched[:50]

        entity_rows = conn.execute("SELECT id, name FROM entities ORDER BY name").fetchall()
        ctx["all_entities"] = [{"id": r["id"], "name": r["name"]} for r in entity_rows]

        net = sum(t["amount"] for t in enriched)
        total_abs = sum(abs(t["amount"]) for t in enriched)
        coverage_statuses = ("Documented", "Undocumented")
        coverage_txs = [t for t in enriched if t["doc_status"] in coverage_statuses]
        documented_count = sum(1 for t in coverage_txs if t["doc_status"] == "Documented")
        documented_abs = sum(
            abs(t["amount"]) for t in coverage_txs if t["doc_status"] == "Documented"
        )
        coverage_total_count = len(coverage_txs)
        coverage_total_abs = sum(abs(t["amount"]) for t in coverage_txs)
        ctx["transactions"] = transactions
        ctx["stats"] = {
            "total": len(enriched),
            "documented_count": documented_count,
            "coverage_total_count": coverage_total_count,
            "partial": sum(1 for t in enriched if t["doc_status"] == "Partial"),
            "unallocated": sum(1 for t in enriched if t["doc_status"] == "Undocumented"),
            "unattributed": sum(1 for t in enriched if not t["target_account"]),
            "net": net,
            "total_abs": total_abs,
            "documented_abs": documented_abs,
            "coverage_total_abs": coverage_total_abs,
        }
        return templates.TemplateResponse(request, "bank.html", context=ctx)
    finally:
        conn.close()


_FIELD_SEARCH = {
    "entity": "COALESCE(e.name, '') LIKE ? ",
    "entity_id": "bt.entity_id = ? ",
    "account": "COALESCE(tgt.target_code, '') LIKE ? ",
    "comm": ("(COALESCE(bt.structured_comm, '') LIKE ?  OR COALESCE(bt.free_comm, '') LIKE ?) "),
}


def _parse_field_prefix(q: str) -> tuple[str | None, str]:
    """Parse 'field=value' search syntax. Returns (field, value) or (None, original)."""
    if "=" in q:
        field, _, value = q.partition("=")
        field = field.strip().lower()
        value = value.strip()
        if field == "entity" and value.isdigit():
            return "entity_id", value
        if field in _FIELD_SEARCH:
            return field, value
    return None, q


def _field_search_clause(field: str, q_like: str, q_norm_like: str) -> tuple[str, list]:
    """Build WHERE clause and params for a field-specific search."""
    clause = _FIELD_SEARCH[field]
    if field == "entity_id":
        return clause, [int(q_like.strip("%"))]
    param_count = clause.count("?")
    return clause, [q_like] * param_count


def _bank_search_where(q: str) -> tuple[str, list, str]:
    """Build the search predicate for a bank-search query.

    Returns ``(where_clause, params, extra_joins)`` where *where_clause* has no
    leading ``WHERE`` keyword and *extra_joins* are the JOINs the clause
    references. Shared by the search route and the view export so the search box
    is interpreted identically in both.
    """
    field, value = _parse_field_prefix(q)
    q_like = f"%{value}%"
    q_norm_like = f"%{value.replace(' ', '')}%"
    extra_joins = (
        "LEFT JOIN bank_accounts ba "
        "ON ba.iban = bt.bank_account AND ba.currency = bt.currency "
        "LEFT JOIN entity_vat_numbers evn ON evn.entity_id = bt.entity_id "
    )

    if field:
        where, params = _field_search_clause(field, q_like, q_norm_like)
        return where, params, extra_joins

    q_vat_norm = re.sub(r"[^A-Z0-9]", "", value.upper())
    if len(q_vat_norm) >= 2 and q_vat_norm[:2].isalpha():
        q_vat_norm = q_vat_norm[2:]
    if q_vat_norm.startswith("0") and len(q_vat_norm) == 10:
        q_vat_norm = q_vat_norm[1:]
    q_vat_like = f"%{q_vat_norm}%"
    where = (
        "("
        "  CAST(bt.id AS TEXT) LIKE ? "
        "  OR COALESCE(e.name, bt.counterparty_name, '') LIKE ? "
        "  OR COALESCE(bt.counterparty_account, '') LIKE ? "
        "  OR REPLACE(COALESCE(bt.counterparty_account, ''), ' ', '') LIKE ? "
        "  OR COALESCE(bt.structured_comm, '') LIKE ? "
        "  OR COALESCE(bt.free_comm, '') LIKE ? "
        "  OR CAST(bt.amount AS TEXT) LIKE ? "
        "  OR COALESCE(ba.label, '') LIKE ? "
        "  OR COALESCE(evn.vat_number, '') LIKE ? "
        "  OR COALESCE(tgt.target_code, '') LIKE ? "
        "  OR COALESCE(bt.bank_ref, '') LIKE ? "
        ") "
    )
    params = [
        q_like,
        q_like,
        q_like,
        q_norm_like,
        q_like,
        q_like,
        q_like,
        q_like,
        q_vat_like,
        q_like,
        q_like,
    ]
    return where, params, extra_joins


@router.get("/bank/search")
def dashboard_bank_search(request: Request):
    """Server-side search across all bank transactions (used by all-years mode)."""
    conn = _conn(request)
    try:
        q = (request.query_params.get("q") or "").strip()
        tx_filter = request.query_params.get("filter", "all")

        if not q:
            return JSONResponse([])

        where, params, extra_joins = _bank_search_where(q)

        search_sql = (
            _BANK_TX_BASE_SQL
            + extra_joins
            + "WHERE "
            + where
            + "GROUP BY bt.id ORDER BY bt.tx_date, bt.id"
        )

        tx_rows = conn.execute(search_sql, params).fetchall()

        iban_to_bank = _bank_account_names(conn)
        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)

        enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)
        filtered = _filter_bank_txs(enriched, tx_filter)

        return JSONResponse([_serialize_bank_tx(tx) for tx in filtered])
    finally:
        conn.close()


@router.get("/bank/sorted")
def dashboard_bank_sorted(request: Request):
    """Return all bank transactions sorted by amount (JSON)."""
    conn = _conn(request)
    try:
        year = request.query_params.get("year", "all")
        order = request.query_params.get("order", "asc")
        order_clause = (
            "ORDER BY ABS(bt.amount) ASC, bt.tx_date, bt.id"
            if order == "asc"
            else "ORDER BY ABS(bt.amount) DESC, bt.tx_date, bt.id"
        )

        if year == "all":
            tx_rows = conn.execute(_BANK_TX_BASE_SQL + "GROUP BY bt.id " + order_clause).fetchall()
        else:
            tx_rows = conn.execute(
                _BANK_TX_BASE_SQL + "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
                "GROUP BY bt.id " + order_clause,
                [exercise_start(conn, year), exercise_end(conn, year)],
            ).fetchall()

        iban_to_bank = _bank_account_names(conn)
        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)
        enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)

        return JSONResponse([_serialize_bank_tx(tx) for tx in enriched])
    finally:
        conn.close()


@router.get("/bank/page")
def dashboard_bank_page(request: Request):
    """Return a page of bank transactions as JSON for infinite scroll."""
    conn = _conn(request)
    try:
        year = request.query_params.get("year", "all")
        offset = int(request.query_params.get("offset", "0"))
        limit = int(request.query_params.get("limit", "50"))
        iban = request.query_params.get("iban", "")

        filter_params = _bank_filter_params(request)
        has_filters = bool(filter_params)

        if year == "all" and not has_filters:
            return JSONResponse([])

        if year == "all":
            where = ""
            params: list = []
        else:
            where = "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
            params = [exercise_start(conn, year), exercise_end(conn, year)]
        if iban:
            where += ("AND " if where else "WHERE ") + "bt.bank_account = ? "
            params.append(iban)

        sql = _BANK_TX_BASE_SQL + where + "GROUP BY bt.id ORDER BY bt.tx_date, bt.id "
        if has_filters:
            tx_rows = conn.execute(sql, params).fetchall()
        else:
            tx_rows = conn.execute(sql + "LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()

        iban_to_bank = _bank_account_names(conn)
        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)
        enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)

        if has_filters:
            enriched = _apply_bank_filters(enriched, filter_params)

        if has_filters:
            total = len(enriched)
        else:
            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM bank_transactions bt " + where,
                params,
            ).fetchone()
            total = total_row["cnt"]

        return JSONResponse(
            {
                "rows": [_serialize_bank_tx(tx) for tx in enriched],
                "total": total,
            }
        )
    finally:
        conn.close()


@router.get("/bank/export.xlsx")
def dashboard_bank_export(request: Request):
    """Export the currently-displayed bank view to Excel.

    Mirrors exactly what the page shows — the selected year, IBAN, pill filters
    (doc/attr/direction/lock/fixed_assets), and the search box — rather than the
    whole year. Reuses the same query, enrichment, and filter helpers as the
    bank page so the export and the view never drift.
    """

    from komptine.excel import write_bank_xlsx

    conn = _conn(request)
    try:
        year = request.query_params.get("year", "all")
        iban = request.query_params.get("iban", "")
        q = (request.query_params.get("q") or "").strip()
        filter_params = _bank_filter_params(request)

        where_parts: list[str] = []
        params: list = []
        extra_joins = ""
        if year != "all":
            where_parts.append("bt.tx_date >= ? AND bt.tx_date <= ?")
            params += [exercise_start(conn, year), exercise_end(conn, year)]
        if iban:
            where_parts.append("bt.bank_account = ?")
            params.append(iban)
        if q:
            search_where, search_params, extra_joins = _bank_search_where(q)
            where_parts.append(search_where)
            params += search_params

        where = ("WHERE " + " AND ".join(where_parts) + " ") if where_parts else ""
        sql = _BANK_TX_BASE_SQL + extra_joins + where + "GROUP BY bt.id ORDER BY bt.tx_date, bt.id"
        tx_rows = conn.execute(sql, params).fetchall()

        iban_to_bank = _bank_account_names(conn)
        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)
        enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)
        enriched = _apply_bank_filters(enriched, filter_params)

        tmp = export_file(".xlsx")
        write_bank_xlsx(enriched, tmp)
        label = year if year != "all" else "all"
        return export_response(
            tmp,
            media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            filename=f"bank_view_{label}.xlsx",
        )
    finally:
        conn.close()


@router.get("/bank/{tx_id}/expand")
def dashboard_bank_tx_expand(tx_id: int, request: Request):
    """Return allocations, offsets, and journal entries for a bank transaction (JSON)."""
    conn = _conn(request)
    try:
        allocs = conn.execute(
            "SELECT a.document_id, a.allocated_amount, "
            "d.supplier_or_customer, d.document_number, d.currency "
            "FROM allocations a "
            "LEFT JOIN documents d ON a.document_id = d.id "
            "WHERE a.bank_transaction_id = ?",
            [tx_id],
        ).fetchall()
        jes = conn.execute(
            "SELECT je.id AS entry_id, je.entry_date, "
            "je.journal_code, je.description "
            "FROM journal_entries je "
            "WHERE je.bank_transaction_id = ?",
            [tx_id],
        ).fetchall()
        offset_rows = conn.execute(
            "SELECT o.id, o.amount, o.note, "
            "CASE WHEN o.bank_transaction_id = ? "
            "  THEN o.offset_transaction_id ELSE o.bank_transaction_id END AS other_tx_id, "
            "bt.tx_date AS other_date, bt.counterparty_name AS other_cpty, "
            "bt.amount AS other_amount "
            "FROM bank_transaction_offsets o "
            "JOIN bank_transactions bt ON bt.id = "
            "  CASE WHEN o.bank_transaction_id = ? "
            "    THEN o.offset_transaction_id ELSE o.bank_transaction_id END "
            "WHERE o.bank_transaction_id = ? OR o.offset_transaction_id = ?",
            [tx_id, tx_id, tx_id, tx_id],
        ).fetchall()
        return JSONResponse(
            {
                "allocs": [
                    {
                        "id": r["document_id"],
                        "sup": r["supplier_or_customer"] or "",
                        "num": r["document_number"] or "",
                        "amt": str(r["allocated_amount"]),
                        "ccy": _currency_symbol(r["currency"] or "EUR"),
                    }
                    for r in allocs
                ],
                "offsets": [
                    {
                        "id": r["id"],
                        "other_tx_id": r["other_tx_id"],
                        "other_date": r["other_date"],
                        "other_cpty": r["other_cpty"] or "",
                        "other_amount": str(r["other_amount"]),
                        "amt": str(r["amount"]),
                        "note": r["note"] or "",
                    }
                    for r in offset_rows
                ],
                "jes": [
                    {
                        "id": r["entry_id"],
                        "dt": r["entry_date"],
                        "jc": r["journal_code"],
                        "desc": (r["description"] or ""),
                    }
                    for r in jes
                ],
            }
        )
    finally:
        conn.close()


def _bank_opening_balances(
    conn: Connection, year: int | str
) -> tuple[dict[tuple[str, str], Decimal], dict[tuple[str, str], Decimal], str]:
    """Opening + GL-closing balances per (IBAN, currency) for the sanity bank table.

    Openings are anchored on the JOURNAL whenever the GL account mapped via
    ``bank_accounts.account_code`` carries lines: opening = sum(debit - credit)
    of entries dated before Jan 1 of ``year`` PLUS ``OUV`` entries whatever
    their date — komptine has no per-year opening entries, and the opening entry
    may be dated inside the first fiscal year (same boundary convention as the
    FA movement schedule in bnb.py).  Journal lines on 55x FX accounts carry
    the native nominal (positions carry the EUR value), so each row is
    currency-correct.

    Accounts whose GL account carries no journal lines — and (IBAN, currency)
    pairs with no ``bank_accounts`` mapping at all — fall back to the legacy
    ``company_info`` seed chain: the per-year ``bank_opening_{year}`` JSON
    (EUR-only), else the oldest ``bank_opening_%`` seed plus the net of all
    prior-year bank transactions.  A seed is never added on top of a
    journal-anchored opening (the OUV entry already carries those balances).

    Returns ``(opening_by_key, gl_closing_by_key, opening_source)`` keyed by
    (IBAN, currency).  GL closings (entry_date <= 31/12 of ``year``, same OUV
    convention) exist only for journal-anchored keys — the caller renders the
    "Δ vs GL" cross-check only for those.
    """
    start = exercise_start(conn, year)
    end = exercise_end(conn, year)
    zero = Decimal("0")

    opening_by_key: dict[tuple[str, str], Decimal] = {}
    gl_closing_by_key: dict[tuple[str, str], Decimal] = {}

    key_by_account: dict[str, tuple[str, str]] = {
        r["account_code"]: (r["iban"], r["currency"])
        for r in conn.execute(
            "SELECT iban, currency, account_code FROM bank_accounts WHERE account_code IS NOT NULL"
        ).fetchall()
    }
    if key_by_account:
        codes = sorted(key_by_account)
        placeholders = ",".join("?" for _ in codes)
        opening_by_account: dict[str, Decimal] = {}
        closing_by_account: dict[str, Decimal] = {}
        line_rows = conn.execute(
            "SELECT jel.account_code, jel.debit, jel.credit, "
            "je.journal_code, je.entry_date "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            f"WHERE jel.account_code IN ({placeholders}) "
            "AND (je.journal_code = 'OUV' OR je.entry_date <= ?)",
            (*codes, end),
        ).fetchall()
        for r in line_rows:
            code = r["account_code"]
            movement = Decimal(str(r["debit"] or "0")) - Decimal(str(r["credit"] or "0"))
            closing_by_account[code] = closing_by_account.get(code, zero) + movement
            if r["journal_code"] == "OUV" or str(r["entry_date"]) < start:
                opening_by_account[code] = opening_by_account.get(code, zero) + movement
        for code, key in key_by_account.items():
            if code in closing_by_account:
                opening_by_key[key] = opening_by_account.get(code, zero)
                gl_closing_by_key[key] = closing_by_account[code]

    # Legacy company_info seed chain for keys the journal knows nothing about
    # (histories predating the OUV, unmapped accounts).
    seeded: dict[tuple[str, str], Decimal] = {}
    seed_source = None
    year_seed = conn.execute(
        "SELECT value FROM company_info WHERE key = ?",
        (f"bank_opening_{year}",),
    ).fetchone()
    if year_seed:
        try:
            raw = json.loads(year_seed["value"])
            seeded = {
                (iban, "EUR"): Decimal(val) for iban, val in raw.items() if not iban.startswith("_")
            }
            seed_source = N_("from XBRL/OUV")
        except Exception:
            seeded = {}
    if not seeded:
        base_opening: dict[str, Decimal] = {}
        base_row = conn.execute(
            "SELECT key, value FROM company_info "
            "WHERE key LIKE 'bank_opening_%' "
            "ORDER BY key ASC LIMIT 1",
        ).fetchone()
        if base_row:
            try:
                raw = json.loads(base_row["value"])
                base_opening = {k: Decimal(v) for k, v in raw.items() if not k.startswith("_")}
            except Exception:
                pass
        cum_rows = conn.execute(
            "SELECT bank_account, currency, "
            f"{sql_money_sum('amount')} as net "
            "FROM bank_transactions "
            "WHERE tx_date < ? "
            "GROUP BY bank_account, currency",
            (start,),
        ).fetchall()
        cum_by_key = {(r["bank_account"], r["currency"]): Decimal(str(r["net"])) for r in cum_rows}
        if base_opening or cum_by_key:
            seed_keys = set((iban, "EUR") for iban in base_opening) | set(cum_by_key.keys())
            for iban, ccy in seed_keys:
                base = base_opening.get(iban, zero) if ccy == "EUR" else zero
                seeded[(iban, ccy)] = base + cum_by_key.get((iban, ccy), zero)
            seed_source = N_("computed from prior years")

    for key, val in seeded.items():
        if key not in opening_by_key:
            opening_by_key[key] = val

    if gl_closing_by_key:
        opening_source = N_("GL incl. opening entry")
    elif seed_source:
        opening_source = seed_source
    else:
        opening_source = N_("from XBRL/OUV")

    return opening_by_key, gl_closing_by_key, opening_source


@router.get("/sanity", response_class=HTMLResponse)
def dashboard_sanity(request: Request):
    """Render sanity checks page."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "sanity")
        year = ctx["year"]
        if year == "all":
            year = _kept_year(conn)
            ctx["year"] = year

        # Bank balances from transactions, grouped by (IBAN, currency)
        iban_to_bank = _bank_account_names(conn)
        bank_rows = conn.execute(
            "SELECT bank_account, currency, "
            "COUNT(*) as cnt, "
            f"{sql_money_sum('amount')} as net, "
            "MIN(tx_date) as first_tx, "
            "MAX(tx_date) as last_tx "
            "FROM bank_transactions "
            "WHERE tx_date >= ? AND tx_date <= ? "
            "GROUP BY bank_account, currency "
            "ORDER BY bank_account, currency",
            (exercise_start(conn, year), exercise_end(conn, year)),
        ).fetchall()

        # Opening balances per (IBAN, currency), anchored on the journal (with
        # the legacy company_info seed chain as per-account fallback), plus the
        # GL closing balances backing the "Δ vs GL" cross-check column.
        opening_by_key, gl_closing_by_key, opening_source = _bank_opening_balances(conn, year)
        opening_source = _t(request, opening_source)

        # Build lookup from bank_rows keyed by (IBAN, currency)
        tx_by_key: dict[tuple[str, str], object] = {}
        for row in bank_rows:
            tx_by_key[(row["bank_account"], row["currency"])] = row

        # All (IBAN, currency) pairs: registered + opening + transactions
        registered = conn.execute(
            "SELECT iban, currency FROM bank_accounts ORDER BY iban, currency"
        ).fetchall()
        all_keys = sorted(
            set((r["iban"], r["currency"]) for r in registered)
            | set(tx_by_key.keys())
            | set(k for k in opening_by_key if not k[0].startswith("_"))
        )

        bank_balances = []
        for iban, ccy in all_keys:
            row = tx_by_key.get((iban, ccy))
            net = Decimal(str(row["net"])) if row else Decimal("0")
            opening = opening_by_key.get((iban, ccy), Decimal("0"))
            closing = opening + net
            gl_closing = gl_closing_by_key.get((iban, ccy))
            delta = closing - gl_closing if gl_closing is not None else None
            bank_balances.append(
                {
                    "iban": iban,
                    "currency": ccy,
                    "bank_name": iban_to_bank[(iban, ccy)],
                    "tx_count": row["cnt"] if row else 0,
                    "first_tx": row["first_tx"] if row else None,
                    "last_tx": row["last_tx"] if row else None,
                    "opening": opening,
                    "net_movement": net,
                    "closing": closing,
                    "gl_closing": gl_closing,
                    "delta": delta,
                    "delta_warn": delta is not None and abs(delta) > Decimal("0.01"),
                }
            )

        # Totals row (only meaningful when all same currency, but still useful as sum)
        if len(bank_balances) > 1:
            total_net = sum(b["net_movement"] for b in bank_balances)
            total_count = sum(b["tx_count"] for b in bank_balances)
            gl_vals = [b["gl_closing"] for b in bank_balances if b["gl_closing"] is not None]
            delta_vals = [b["delta"] for b in bank_balances if b["delta"] is not None]
            total_delta = sum(delta_vals) if delta_vals else None
            bank_balances.append(
                {
                    "iban": "TOTAL",
                    "currency": "",
                    "bank_name": _t(request, "All accounts"),
                    "tx_count": total_count,
                    "first_tx": min(
                        (b["first_tx"] for b in bank_balances if b["first_tx"]),
                        default="",
                    ),
                    "last_tx": max(
                        (b["last_tx"] for b in bank_balances if b["last_tx"]),
                        default="",
                    ),
                    "opening": sum(b["opening"] for b in bank_balances),
                    "net_movement": total_net,
                    "closing": sum(b["closing"] for b in bank_balances),
                    "gl_closing": sum(gl_vals) if gl_vals else None,
                    "delta": total_delta,
                    "delta_warn": total_delta is not None and abs(total_delta) > Decimal("0.01"),
                }
            )

        ctx["bank_balances"] = bank_balances
        ctx["opening_source"] = opening_source

        # --- Tally helper ---
        tally_cols = (
            "SELECT bt.bank_account, "
            "COUNT(*) as cnt, "
            f"{sql_money_sum('bt.amount')} as net, "
            "(SUM(CASE WHEN CAST(bt.amount AS REAL) > 0 "
            f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) as total_in, "
            "(SUM(CASE WHEN CAST(bt.amount AS REAL) < 0 "
            f"THEN {sql_cents('bt.amount')} ELSE 0 END) / 100.0) as total_out "
        )

        def _build_tally(rows: list) -> tuple[list[dict], int]:
            tally: list[dict] = []
            for row in rows:
                iban = row["bank_account"]
                label = iban_to_bank.get((iban, "EUR")) or next(
                    (v for k, v in iban_to_bank.items() if k[0] == iban), ""
                )
                tally.append(
                    {
                        "iban": iban,
                        "bank_name": label,
                        "count": row["cnt"],
                        "total_in": Decimal(str(row["total_in"])),
                        "total_out": Decimal(str(row["total_out"])),
                        "net": Decimal(str(row["net"])),
                    }
                )
            if len(tally) > 1:
                tally.append(
                    {
                        "iban": "TOTAL",
                        "bank_name": _t(request, "All accounts"),
                        "count": sum(r["count"] for r in tally),
                        "total_in": sum(r["total_in"] for r in tally),
                        "total_out": sum(r["total_out"] for r in tally),
                        "net": sum(r["net"] for r in tally),
                    }
                )
            total = sum(r["count"] for r in tally if r["iban"] != "TOTAL")
            return tally, total

        # 1) Documentation status breakdown by doc_status bubble
        doc_status_rows = conn.execute(
            "SELECT doc_status, bank_account, "
            "COUNT(*) as cnt, "
            f"{sql_money_sum('amount')} as net, "
            "(SUM(CASE WHEN CAST(amount AS REAL) > 0 "
            f"THEN {sql_cents('amount')} ELSE 0 END) / 100.0) as total_in, "
            "(SUM(CASE WHEN CAST(amount AS REAL) < 0 "
            f"THEN {sql_cents('amount')} ELSE 0 END) / 100.0) as total_out "
            "FROM ("
            "  SELECT bt.id, bt.bank_account, bt.amount, "
            "  CASE "
            "    WHEN bt.doc_not_required = 1 THEN 'N/A' "
            "    WHEN tgt_acc.doc_required = 0 THEN 'N/A' "
            # Class 62 staff costs are documented via wage redistribution, not
            # per-payment invoices (mirrors accounts.DOC_EXEMPT_PREFIXES).
            "    WHEN tgt_acc.target_code LIKE '62%' THEN 'N/A' "
            "    WHEN COALESCE(agg.alloc_total, 0) + COALESCE(off.offset_total, 0) "
            "      >= ABS(CAST(bt.amount AS REAL)) "
            "      AND COALESCE(agg.alloc_total, 0) > 0 THEN 'Documented' "
            "    WHEN COALESCE(agg.alloc_total, 0) + COALESCE(off.offset_total, 0) "
            "      >= ABS(CAST(bt.amount AS REAL)) "
            "      THEN 'Offset' "
            "    WHEN COALESCE(agg.alloc_total, 0) + COALESCE(off.offset_total, 0) "
            "      > 0 THEN 'Partial' "
            "    WHEN iv.source_bank_transaction_id IS NOT NULL THEN 'Implied' "
            "    ELSE 'Undocumented' "
            "  END AS doc_status "
            "  FROM bank_transactions bt "
            "  LEFT JOIN ("
            "    SELECT bank_transaction_id, "
            f"      {sql_money_sum('allocated_amount')} AS alloc_total "
            "    FROM allocations GROUP BY bank_transaction_id"
            "  ) agg ON agg.bank_transaction_id = bt.id "
            "  LEFT JOIN ("
            f"    SELECT bt_id, {sql_money_sum('amount')} AS offset_total FROM ("
            "      SELECT bank_transaction_id AS bt_id, amount "
            "      FROM bank_transaction_offsets "
            "      UNION ALL "
            "      SELECT offset_transaction_id AS bt_id, amount "
            "      FROM bank_transaction_offsets"
            "    ) GROUP BY bt_id"
            "  ) off ON off.bt_id = bt.id "
            "  LEFT JOIN bank_transaction_implied_vat iv "
            "    ON iv.bank_transaction_id = bt.id "
            "  LEFT JOIN ("
            "    SELECT je.bank_transaction_id, "
            "      a.doc_required, jel.account_code AS target_code "
            "    FROM journal_entries je "
            "    JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            "      AND jel.account_code NOT LIKE '55%' "
            "    JOIN accounts a ON a.code = jel.account_code "
            "    WHERE jel.id = ("
            "      SELECT MIN(jel2.id) "
            "      FROM journal_entry_lines jel2 "
            "      WHERE jel2.entry_id = je.id "
            "        AND jel2.account_code NOT LIKE '55%'"
            "    )"
            "  ) tgt_acc ON tgt_acc.bank_transaction_id = bt.id "
            "  WHERE bt.tx_date >= ? AND bt.tx_date <= ?"
            ") sub "
            "GROUP BY doc_status, bank_account "
            "ORDER BY doc_status, bank_account",
            (exercise_start(conn, year), exercise_end(conn, year)),
        ).fetchall()

        status_order = ["Documented", "Offset", "Implied", "N/A", "Partial", "Undocumented"]
        doc_status_summary: list[dict] = []
        for status in status_order:
            rows_for_status = [r for r in doc_status_rows if r["doc_status"] == status]
            if not rows_for_status:
                continue
            count = sum(r["cnt"] for r in rows_for_status)
            total_in = sum(Decimal(str(r["total_in"])) for r in rows_for_status)
            total_out = sum(Decimal(str(r["total_out"])) for r in rows_for_status)
            net = sum(Decimal(str(r["net"])) for r in rows_for_status)
            doc_status_summary.append(
                {
                    "status": status,
                    "css_class": status.lower().replace("/", ""),
                    "count": count,
                    "total_in": total_in,
                    "total_out": total_out,
                    "net": net,
                }
            )
        total_count = sum(s["count"] for s in doc_status_summary)
        ctx["doc_status_summary"] = doc_status_summary
        ctx["doc_status_total_count"] = total_count

        undoc_partial = [
            r for r in doc_status_rows if r["doc_status"] in ("Undocumented", "Partial")
        ]
        undoc_tally: list[dict] = []
        seen_ibans: dict[str, dict] = {}
        for r in undoc_partial:
            iban = r["bank_account"]
            if iban not in seen_ibans:
                label = iban_to_bank.get((iban, "EUR")) or next(
                    (v for k, v in iban_to_bank.items() if k[0] == iban), ""
                )
                seen_ibans[iban] = {
                    "iban": iban,
                    "bank_name": label,
                    "count": 0,
                    "total_in": Decimal("0"),
                    "total_out": Decimal("0"),
                    "net": Decimal("0"),
                }
            seen_ibans[iban]["count"] += r["cnt"]
            seen_ibans[iban]["total_in"] += Decimal(str(r["total_in"]))
            seen_ibans[iban]["total_out"] += Decimal(str(r["total_out"]))
            seen_ibans[iban]["net"] += Decimal(str(r["net"]))
        undoc_tally = list(seen_ibans.values())
        if len(undoc_tally) > 1:
            undoc_tally.append(
                {
                    "iban": "TOTAL",
                    "bank_name": _t(request, "All accounts"),
                    "count": sum(r["count"] for r in undoc_tally),
                    "total_in": sum(r["total_in"] for r in undoc_tally),
                    "total_out": sum(r["total_out"] for r in undoc_tally),
                    "net": sum(r["net"] for r in undoc_tally),
                }
            )
        undoc_total = sum(r["count"] for r in undoc_tally if r["iban"] != "TOTAL")
        ctx["undoc_by_account"] = undoc_tally
        ctx["undoc_total_count"] = undoc_total

        # 2) Unbooked: no journal entry at all
        unbooked_rows = conn.execute(
            tally_cols + "FROM bank_transactions bt "
            "LEFT JOIN journal_entries je "
            "  ON je.bank_transaction_id = bt.id "
            "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
            "AND je.id IS NULL "
            "GROUP BY bt.bank_account ORDER BY bt.bank_account",
            (exercise_start(conn, year), exercise_end(conn, year)),
        ).fetchall()
        ctx["unbooked_by_account"], ctx["unbooked_total_count"] = _build_tally(unbooked_rows)

        # AI document<->entry review card (Sanity tab)
        from komptine import ai_review

        ctx["ai_configured"] = ai_review.is_configured()
        ctx["ai_max_sample"] = ai_review.MAX_SAMPLE
        ctx["ai_documented_pairs"] = ai_review.count_documented_pairs(conn, year)
        ctx["ai_total_entries"] = ai_review.count_entries(conn, year)
        ctx["ai_recent_runs"] = ai_review.list_runs(conn, year, limit=5)

        return templates.TemplateResponse(request, "sanity.html", context=ctx)
    finally:
        conn.close()


@router.get("/sanity/checks")
def dashboard_sanity_checks(request: Request, year: int):
    """Return audit checks + balance sheet as JSON (loaded async by the sanity page)."""
    from komptine.audit import run_audit
    from komptine.reports import filed_balance_sheet

    conn = _conn(request)
    try:
        audit_result = run_audit(conn, year=year, skip_checks={"balance_sheet_equation"})
        # The balance sheet as filed: the equation it shows is the same (every
        # presentation move is debit/credit neutral), the totals are the BNB's.
        bs = filed_balance_sheet(conn, exercise_end(conn, year))
        checks = [
            {
                "name": c.name,
                "passed": c.passed,
                "severity": c.severity,
                "details": c.details,
                "description": c.description,
                "scope": c.scope,
                "years": c.years,
            }
            for c in audit_result.checks
        ]
        return {
            "checks": _localized(request, checks),
            "bs_total_assets": str(bs.total_assets),
            "bs_total_liabilities": str(bs.total_liabilities_equity),
            "bs_diff": str(bs.total_assets - bs.total_liabilities_equity),
        }
    finally:
        conn.close()


@router.post("/sanity/ai-check")
async def dashboard_sanity_ai_check(request: Request):
    """Launch an AI random review of document<->entry pairs (superuser/user only).

    Runs synchronously: the model re-reads each sampled source document from R2 and
    reconciles it against how the booking was recorded, then returns the full run +
    findings as JSON. Blocked for the read-only fiscaliste role. Read-only over the
    ledger; writes only to the ai_document_check_* tables.
    """
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from komptine import ai_review
    from komptine.auth import get_authenticated_user, is_fiscaliste
    from komptine.exceptions import ValidationError

    conn = _conn(request)
    try:
        user = get_authenticated_user(request)
        if is_fiscaliste(user):
            raise HTTPException(403, _t(request, "Only accounting users can run a check."))
        if not ai_review.is_configured():
            raise HTTPException(
                400,
                _t(
                    request,
                    "AI check unavailable: no Anthropic API key or no R2 storage configured.",
                ),
            )

        form = await request.form()
        try:
            year = int(form["year"])
            n = int(form["n"])
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(
                400, _t(request, "Parameters 'year' and 'n' (integers) are required.")
            ) from exc
        if n < 1:
            raise HTTPException(400, _t(request, "Give at least 1 pair to check."))

        try:
            run_id = ai_review.run_review(conn, year=year, n=n, created_by=user)
        except ValidationError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(ai_review.get_run(conn, run_id))
    finally:
        conn.close()


@router.get("/sanity/ai-check/{run_id}")
def dashboard_sanity_ai_check_detail(request: Request, run_id: int):
    """Return a past AI review run + its findings as JSON (superuser/user only)."""
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from komptine import ai_review
    from komptine.auth import get_authenticated_user, is_fiscaliste

    conn = _conn(request)
    try:
        user = get_authenticated_user(request)
        if is_fiscaliste(user):
            raise HTTPException(403, _t(request, "Accounting users only."))
        run = ai_review.get_run(conn, run_id)
        if run is None:
            raise HTTPException(404, _t(request, "Check not found."))
        return JSONResponse(run)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Standing document-coverage page
#
# One always-current page listing everything still missing a supporting
# document: tx-side gaps, doc-side gaps, and the N/A exemption registry.
# The bookkeepers' to-do list, for superuser and user only: the allowlist in
# auth.py and the in-route gate below refuse the read-only 'fiscaliste' role.
# ---------------------------------------------------------------------------


def _require_accounting_user(request: Request) -> None:
    """403 for the read-only fiscaliste role."""
    from fastapi import HTTPException

    from komptine.auth import get_authenticated_user, is_fiscaliste

    user = get_authenticated_user(request)
    if is_fiscaliste(user):
        raise HTTPException(403, _t(request, "Accounting users only."))


def _add_document_deductions(conn, ctx, document_ids):
    from komptine.auth import auth_enabled
    from komptine.vat import document_deduction_details

    if ctx["is_superuser"] and (ctx["auth_user"] is not None or not auth_enabled()):
        ctx["deductions"] = document_deduction_details(conn, document_ids)


def _require_superuser(request: Request) -> None:
    """403 for every non-superuser role.

    Used where a page is readable by normal users but its write actions are
    not (the fixed-asset register: the GET is in ``_NORMAL_USER_PREFIXES``,
    which by prefix also covers the write POSTs — so those must gate here).
    """
    from fastapi import HTTPException

    from komptine.auth import get_authenticated_user, is_superuser

    if not is_superuser(get_authenticated_user(request)):
        raise HTTPException(403, _t(request, "Superusers only."))


def _latest_flag_audits(
    conn: Connection, entity_type: str, entity_ids: list, needle: str | None = None
) -> dict[str, dict]:
    """Latest audit_log row per entity, keyed by str(entity_id).

    When *needle* is given, only rows whose ``changes`` JSON mentions it are
    considered (e.g. ``doc_not_required`` — the flag whose justification the
    N/A registry surfaces). Each value carries ``username``, ``created_at``
    and, when the changes dict has one (top-level or inside the flag's
    old/new dict), a free-text ``reason``.
    """
    if not entity_ids:
        return {}
    placeholders = ",".join("?" for _ in entity_ids)
    params: list = [entity_type, *[str(i) for i in entity_ids]]
    needle_clause = ""
    if needle:
        needle_clause = "AND changes LIKE ? "
        params.append(f"%{needle}%")
    rows = conn.execute(
        "SELECT entity_id, username, created_at, changes "
        "FROM audit_log "
        f"WHERE entity_type = ? AND entity_id IN ({placeholders}) "
        f"{needle_clause}"
        "ORDER BY id",
        params,
    ).fetchall()
    result: dict[str, dict] = {}
    for r in rows:  # ascending id: the last row per entity wins = latest
        reason = None
        if r["changes"]:
            try:
                changes = json.loads(r["changes"])
            except ValueError:
                changes = {}
            if isinstance(changes, dict):
                flag = changes.get(needle) if needle else None
                if isinstance(flag, dict) and flag.get("reason"):
                    reason = str(flag["reason"])
                elif changes.get("reason"):
                    reason = str(changes["reason"])
        result[str(r["entity_id"])] = {
            "username": r["username"],
            "created_at": r["created_at"],
            "reason": reason,
        }
    return result


def _coverage_data(conn: Connection, year: int) -> dict:
    """Compute the three document-coverage sections for *year*.

    Shared by the coverage page and its Excel export. The tx-side section
    reuses the exact bank-dashboard status derivation (:func:`_enrich_bank_txs`
    — N/A > Documented > Offset > Implied > Partial > Undocumented) and the
    doc-side section reuses the Documents-page derivation
    (:func:`_get_linked_documents`), so the pages can never disagree.
    """
    from komptine.accounts import get_doc_exempt_info

    iban_to_bank = _bank_account_names(conn)
    exempt = get_doc_exempt_info(conn)
    tx_rows = conn.execute(
        _BANK_TX_BASE_SQL + "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "GROUP BY bt.id ORDER BY bt.tx_date, bt.id",
        [exercise_start(conn, year), exercise_end(conn, year)],
    ).fetchall()
    enriched = _enrich_bank_txs(tx_rows, iban_to_bank, exempt)

    # a) TX-side gaps: booked bank txs whose contra account requires a document
    # (doc_required = 1, no doc_not_required override — both are implied by the
    # status, since N/A takes precedence) and that are not fully explained.
    tx_gaps = [
        t
        for t in enriched
        if t["target_account"] and t["doc_status"] in ("Undocumented", "Partial")
    ]

    # b) Doc-side gaps: real invoices (non-void, not_invoice_or_assimilated = 0,
    # not duplicates) of the year with an unallocated remainder.
    doc_gaps = []
    for d in _get_linked_documents(conn, year):
        if d.duplicate_of or d.not_invoice_or_assimilated:
            continue
        if d.status not in ("unmatched", "partial"):
            continue
        doc_gaps.append(
            {
                "id": d.id,
                "document_date": d.document_date,
                "supplier_or_customer": d.supplier_or_customer,
                "document_type": d.document_type,
                "amount_incl_vat": d.amount_incl_vat,
                "currency": d.currency,
                "allocated": d.allocated_total,
                "remaining": abs(d.amount_incl_vat) - d.allocated_total,
                "status": d.status,
            }
        )
    doc_gaps.sort(key=lambda g: (g["document_date"], g["id"]))

    # c) N/A registry: per-tx doc_not_required overrides + account-level
    # doc_required = 0 exemptions with activity, each with its latest
    # audit-log justification when one exists.
    na_flag_ids = [r["id"] for r in tx_rows if r["doc_not_required"]]
    tx_by_id = {t["id"]: t for t in enriched}
    na_audits = _latest_flag_audits(conn, "bank_transaction", na_flag_ids, "doc_not_required")
    na_txs = [{**tx_by_id[i], "audit": na_audits.get(str(i))} for i in na_flag_ids]

    exempt_by_code: dict[str, dict] = {}
    for t in enriched:
        target = t["target_account"]
        # Registry lists every account whose txs read N/A on account grounds:
        # doc_required = 0 accounts and code-prefix exemptions (class 62 staff
        # costs).  Excludes per-tx doc_not_required overrides (shown in na_txs).
        if not target or not exempt.is_exempt(target["code"], t["entity_id"]):
            continue
        acc = exempt_by_code.setdefault(
            target["code"],
            {
                "code": target["code"],
                "label": target["label"],
                "tx_count": 0,
                "total_abs": Decimal("0"),
            },
        )
        acc["tx_count"] += 1
        acc["total_abs"] += abs(t["amount"])
    exempt_accounts = sorted(exempt_by_code.values(), key=lambda a: a["code"])
    acct_audits = _latest_flag_audits(conn, "account", [a["code"] for a in exempt_accounts])
    for a in exempt_accounts:
        a["audit"] = acct_audits.get(a["code"])

    return {
        "tx_gaps": tx_gaps,
        "doc_gaps": doc_gaps,
        "na_txs": na_txs,
        "exempt_accounts": exempt_accounts,
    }


@router.get("/coverage", response_class=HTMLResponse)
def dashboard_coverage(request: Request):
    """Render the standing document-coverage page for one year.

    ``?year=YYYY`` selects the year (default: the usual year resolution —
    query param > cookie > most recent data year, i.e. the current year on a
    live system). Superuser/user only.
    """
    _require_accounting_user(request)
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "coverage")
        year = ctx["year"]
        if year == "all":
            year = _kept_year(conn)
            ctx["year"] = year
        ctx.update(_coverage_data(conn, int(year)))
        return templates.TemplateResponse(request, "coverage.html", context=ctx)
    finally:
        conn.close()


@router.get("/coverage.xlsx")
def dashboard_coverage_export(request: Request):
    """Export the document-coverage page to Excel (3 sheets, same data).

    Superuser/user only, like the page.
    """

    from komptine.excel import write_coverage_xlsx

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        year, years = _get_year(request, conn)
        if year == "all":
            year = _kept_year(conn)
        data = _coverage_data(conn, int(year))
        tmp = export_file(".xlsx")
        write_coverage_xlsx(
            data["tx_gaps"], data["doc_gaps"], data["na_txs"], data["exempt_accounts"], tmp
        )
        return export_response(
            tmp,
            media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            filename=f"document_coverage_{year}.xlsx",
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Form 275F — declaration of payments > €100k to tax-haven jurisdictions
#
# Consultable declaration view (art. 307 §1/2 + 198 §1 10° CIR92). Superuser +
# user only, like the coverage page.
# ---------------------------------------------------------------------------


@router.get("/form-275f", response_class=HTMLResponse)
def dashboard_form_275f(request: Request):
    """Render the form 275F tax-haven-payments declaration for one year.

    ``?year=YYYY`` selects the year. Superuser/user only.
    """
    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        from komptine.form275f import compute_275f

        ctx = _base_context(conn, request, "form-275f")
        year = ctx["year"]
        if year == "all":
            year = _kept_year(conn)
            ctx["year"] = year
        ctx["result"] = compute_275f(conn, int(year))
        return templates.TemplateResponse(request, "form_275f.html", context=ctx)
    finally:
        conn.close()


@router.get("/form-275f.xlsx")
def dashboard_form_275f_export(request: Request):
    """Export the form 275F declaration to Excel (3 sheets, same data).

    Superuser/user only, like the page.
    """

    from komptine.excel import write_form275f_xlsx
    from komptine.form275f import compute_275f

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        year, years = _get_year(request, conn)
        if year == "all":
            year = _kept_year(conn)
        result = compute_275f(conn, int(year))
        tmp = export_file(".xlsx")
        write_form275f_xlsx(result, tmp)
        return export_response(
            tmp,
            media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            filename=f"form_275f_{year}.xlsx",
        )
    finally:
        conn.close()


@router.get("/form-275u", response_class=HTMLResponse)
def dashboard_form_275u(request: Request):
    """Render the Relevé 275 U (déduction pour investissement) for one exercise.

    ``?year=YYYY`` selects the exercise; a stub year of a long first exercise
    redirects to the exercise end year, like the BizTax page.

    This page is **always consultable**, including — especially — while the
    document may not be filed: the PDF writer refuses over an undecided
    art. 75, 3° verdict, so without a page the codes were hardest to read
    exactly when someone most needed to see them. The
    blockers are rendered verbatim from ``check_emittable``, the same list the
    writer refuses on, so the page and the form cannot differ.

    Superuser/user only, like the 275F.
    """
    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        from komptine.biztax import exercise_for_year
        from komptine.form275f import company_275f_info
        from komptine.form275u import (
            SPREAD_NOTE,
            annex_assets,
            compute_275u,
            recap_rows,
        )

        ctx = _base_context(conn, request, "form-275u")
        year = ctx["year"]
        if year == "all":
            year = _kept_year(conn)
        year = int(year)
        exercise = exercise_for_year(conn, year)
        if exercise[-1] != year:
            return RedirectResponse(f"/dashboard/form-275u?year={exercise[-1]}", status_code=303)
        ctx["year"] = year
        result = compute_275u(conn, year)
        ctx["result"] = result
        ctx["recap"] = recap_rows(result)
        ctx["annex"] = annex_assets(result)
        ctx["spread_note"] = SPREAD_NOTE
        ctx["company_275u"] = company_275f_info(conn)
        return templates.TemplateResponse(request, "form_275u.html", context=ctx)
    finally:
        conn.close()


@router.get("/form-275u.xlsx")
def dashboard_form_275u_export(request: Request):
    """Export the Relevé 275 U to Excel (relevé · annexe · report lot par lot).

    Never refuses, unlike the PDF: a spreadsheet is a working document, and a
    blocked exercise is precisely when its figures need reading. The blockers
    are stamped on row 1 of every sheet instead.

    Superuser/user only, like the page.
    """

    from komptine.excel import write_form275u_xlsx
    from komptine.form275f import company_275f_info
    from komptine.form275u import compute_275u

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        year, years = _get_year(request, conn)
        if year == "all":
            year = _kept_year(conn)
        result = compute_275u(conn, int(year))
        tmp = export_file(".xlsx")
        write_form275u_xlsx(
            result, tmp, company=company_275f_info(conn), base_url=str(request.base_url)
        )
        return export_response(
            tmp,
            media_type=("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            filename=f"form_275u_EI{result.assessment_year}.xlsx",
        )
    finally:
        conn.close()


@router.get("/form-275u.pdf")
def dashboard_form_275u_pdf(request: Request):
    """Export the Relevé 275 U (déduction pour investissement) as a PDF.

    Superuser/user only, like the 275F.

    Returns **409 with the reasons** when the exercise still rests on an
    undecided question — an art. 75, 3° verdict left at 'a_verifier', an
    unrecorded petite-société condition, an unclassified acquisition. That is
    the point of the endpoint: the computation is never blocked, only the
    document that would file it. ``?force=1`` emits a DRAFT carrying those
    reserves printed on its face, for an adviser, never for a deposit.
    """
    import re

    from komptine.exceptions import ValidationError
    from komptine.form275f import company_275f_info
    from komptine.form275u import write_form275u_pdf_file

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        year, years = _get_year(request, conn)
        if year == "all":
            year = _kept_year(conn)
        year = int(year)
        force = str(request.query_params.get("force", "")).strip() in ("1", "true", "on", "yes")
        company = company_275f_info(conn)
        tmp = export_file(".pdf")
        try:
            result = write_form275u_pdf_file(
                conn, tmp, year, base_url=str(request.base_url), force=force
            )
        except ValidationError as exc:
            # An exception's text is text: escaped first, then its line breaks.
            return HTMLResponse(html.escape(str(exc)).replace("\n", "<br>"), status_code=409)
        except ValueError as exc:
            # Stub year of a long first exercise: no return of its own.
            return PlainTextResponse(str(exc), status_code=409)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", company["name"]).strip("-") or "societe"
        draft = "-PROJET" if result.blockers else ""
        return export_response(
            tmp,
            media_type="application/pdf",
            filename=f"{slug}_275U_EI{result.assessment_year}{draft}.pdf",
        )
    finally:
        conn.close()


@router.get("/form-275f.pdf")
def dashboard_form_275f_pdf(request: Request):
    """Export the official Relevé 275F (page 1) as a PDF, one row per payment.

    Superuser/user only. Returns 409 with
    the issue list when the declaration is empty or a declarable beneficiary is
    missing its (mandatory) address.
    """
    import re

    from komptine.exceptions import ValidationError
    from komptine.form275f import (
        company_275f_info,
        compute_275f,
        load_all_275f_filing_data,
        write_form275f_pdf,
    )

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        year, years = _get_year(request, conn)
        if year == "all":
            year = _kept_year(conn)
        year = int(year)
        result = compute_275f(conn, year)
        filing_data = load_all_275f_filing_data(conn, year)
        company = company_275f_info(conn)
        tmp = export_file(".pdf")
        try:
            write_form275f_pdf(result, filing_data, tmp, company=company, year=year)
        except ValidationError as exc:
            return PlainTextResponse(str(exc), status_code=409)
        slug = re.sub(r"[^A-Za-z0-9]+", "-", company["name"]).strip("-") or "societe"
        return export_response(
            tmp,
            media_type="application/pdf",
            filename=f"{slug}_275F_{year}_Releve.pdf",
        )
    finally:
        conn.close()


@router.get("/bank/{tx_id}", response_class=HTMLResponse)
def dashboard_bank_detail(request: Request, tx_id: int):
    """Render detail page for a single bank transaction with allocations."""
    from komptine.bank import get_bank_transaction

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "bank")
        tx = get_bank_transaction(conn, tx_id)
        if tx is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Transaction not found")

        ctx["tx"] = tx
        ba_row = conn.execute(
            "SELECT label FROM bank_accounts WHERE iban = ? AND currency = ?",
            (tx.bank_account, tx.currency),
        ).fetchone()
        ctx["bank_account_label"] = ba_row["label"] if ba_row else None
        ctx["booked_account_label"] = None
        if tx.booked_account:
            acct_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?", (tx.booked_account,)
            ).fetchone()
            if acct_row:
                ctx["booked_account_label"] = acct_row["label"]
        ctx["entity_name"] = None
        if tx.entity_id is not None:
            ent = conn.execute("SELECT name FROM entities WHERE id = ?", (tx.entity_id,)).fetchone()
            if ent:
                ctx["entity_name"] = ent["name"]

        # Parse raw_data JSON into an ordered dict for display
        import json as _json

        raw_fields: dict[str, str] = {}
        if tx.raw_data:
            try:
                parsed = _json.loads(tx.raw_data)
                if isinstance(parsed, dict):
                    raw_fields = {k: str(v) for k, v in parsed.items()}
                elif isinstance(parsed, list):
                    raw_fields = {
                        _t(request, "Column {n}", n=i): str(v) for i, v in enumerate(parsed)
                    }
            except Exception:
                raw_fields = {_t(request, "Raw data"): tx.raw_data}
        ctx["raw_fields"] = raw_fields

        # Fetch allocations with document details
        alloc_rows = conn.execute(
            "SELECT a.id AS allocation_id, a.document_id, a.allocated_amount, "
            "d.supplier_or_customer, d.document_number, "
            "d.document_date, d.amount_incl_vat "
            "FROM allocations a "
            "LEFT JOIN documents d ON a.document_id = d.id "
            "WHERE a.bank_transaction_id = ?",
            (tx_id,),
        ).fetchall()
        allocations = [
            {
                "allocation_id": r["allocation_id"],
                "document_id": r["document_id"],
                "allocated_amount": Decimal(str(r["allocated_amount"])),
                "supplier": r["supplier_or_customer"],
                "doc_number": r["document_number"],
                "doc_date": r["document_date"],
                "doc_amount": Decimal(str(r["amount_incl_vat"])) if r["amount_incl_vat"] else None,
            }
            for r in alloc_rows
        ]
        ctx["allocations"] = allocations
        alloc_total = sum(a["allocated_amount"] for a in allocations)

        # Offsets
        from komptine.matching import get_offsets_for_tx

        offsets = get_offsets_for_tx(conn, tx_id)
        offset_total = sum(Decimal(o["amount"]) for o in offsets)
        ctx["offsets"] = offsets
        ctx["offset_total"] = offset_total

        explained = alloc_total + offset_total
        ctx["is_documented"] = explained >= abs(tx.amount)
        ctx["is_partial"] = Decimal("0") < explained < abs(tx.amount)
        ctx["is_offset"] = (
            offset_total > Decimal("0")
            and alloc_total == Decimal("0")
            and explained >= abs(tx.amount)
        )
        ctx["allocated_total"] = alloc_total
        ctx["unallocated_amount"] = abs(tx.amount) - explained

        from komptine.accounts import get_doc_exempt_info

        exempt = get_doc_exempt_info(conn)
        # Account-level exemption (doc_required = 0) vs. the per-transaction override.
        ctx["is_doc_exempt"] = exempt.is_exempt(tx.booked_account, tx.entity_id)
        ctx["doc_not_required"] = tx.doc_not_required

        # Implied VAT
        implied_row = conn.execute(
            "SELECT source_bank_transaction_id "
            "FROM bank_transaction_implied_vat WHERE bank_transaction_id = ?",
            (tx_id,),
        ).fetchone()
        ctx["implied_vat_source_id"] = (
            implied_row["source_bank_transaction_id"] if implied_row else None
        )
        if ctx["implied_vat_source_id"]:
            src_row = conn.execute(
                "SELECT tx_date, counterparty_name, amount FROM bank_transactions WHERE id = ?",
                (ctx["implied_vat_source_id"],),
            ).fetchone()
            ctx["implied_vat_source"] = dict(src_row) if src_row else None
        else:
            ctx["implied_vat_source"] = None
        if not allocations and not ctx["implied_vat_source_id"]:
            from komptine.implied_vat import get_eligible_sources

            ctx["implied_vat_eligible"] = get_eligible_sources(conn, tx_id)
        else:
            ctx["implied_vat_eligible"] = []

        # Fetch journal entries with their lines.
        je_rows = conn.execute(
            "SELECT id, entry_date, journal_code, description "
            "FROM journal_entries "
            "WHERE bank_transaction_id = ?",
            (tx_id,),
        ).fetchall()
        journal_entries = []
        for je in je_rows:
            lines = conn.execute(
                "SELECT account_code, description, debit, credit "
                "FROM journal_entry_lines WHERE entry_id = ?",
                (je["id"],),
            ).fetchall()
            journal_entries.append(
                {
                    "entry_id": je["id"],
                    "entry_date": je["entry_date"],
                    "journal_code": je["journal_code"],
                    "description": je["description"],
                    "lines": [dict(row) for row in lines],
                }
            )
        ctx["journal_entries"] = journal_entries

        notes_rows = conn.execute(
            "SELECT id, username, comment, created_at "
            "FROM bank_transaction_notes "
            "WHERE tx_id = ? ORDER BY id DESC",
            (tx_id,),
        ).fetchall()
        ctx["notes_history"] = [dict(r) for r in notes_rows]

        from komptine.audit import get_audit_log

        ctx["audit_trail"] = get_audit_log(conn, "bank_transaction", tx_id)

        # Accounts list for the attribution dropdown — shown to all users
        acct_rows = conn.execute(
            "SELECT code, label FROM accounts "
            "WHERE account_type IN ('expense', 'income', 'asset', 'liability', 'equity') "
            "AND code NOT LIKE '55%' "
            "ORDER BY code"
        ).fetchall()
        ctx["available_accounts"] = [{"code": r["code"], "label": r["label"]} for r in acct_rows]

        # Entities list for the superuser-only entity edit dropdown
        if ctx["is_superuser"]:
            ent_rows = conn.execute(
                "SELECT id, name FROM entities ORDER BY name COLLATE NOCASE"
            ).fetchall()
            ctx["all_entities"] = [dict(r) for r in ent_rows]

        return templates.TemplateResponse(
            request,
            "bank_detail.html",
            context=ctx,
        )
    finally:
        conn.close()


@router.get("/document/{doc_id}", response_class=HTMLResponse)
def dashboard_document_detail(request: Request, doc_id: str):
    """Render detail page for a single document with its journal entries and bank allocations."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "documents")

        d = conn.execute(
            "SELECT id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, due_date, amount_excl_vat, vat_amount, "
            "amount_incl_vat, currency, description, source_file, structured_comm, "
            "supplier_country_code, supplier_vat, is_void, not_invoice_or_assimilated, "
            "duplicate_of, file_key, payment_reference, created_at, entity_id, "
            "addressee_entity_id "
            "FROM documents WHERE id = ?",
            (doc_id,),
        ).fetchone()
        if d is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Document not found")

        # VAT lines
        vat_rows = conn.execute(
            "SELECT vat_rate, base_amount, vat_amount, vat_grid_code "
            "FROM document_vat_lines WHERE document_id = ? ORDER BY id",
            (doc_id,),
        ).fetchall()
        vat_lines = [
            {
                "rate": Decimal(str(r["vat_rate"])),
                "base_amount": Decimal(str(r["base_amount"])),
                "vat_amount": Decimal(str(r["vat_amount"])),
                "grid_code": r["vat_grid_code"],
            }
            for r in vat_rows
        ]

        # Journal entries referencing this document via allocations or EDL.
        je_rows = conn.execute(
            "SELECT DISTINCT je.id as entry_id, je.entry_date, je.journal_code, "
            "je.description "
            "FROM allocations a "
            "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
            "WHERE a.document_id = ? "
            "UNION "
            "SELECT je.id as entry_id, je.entry_date, je.journal_code, "
            "je.description "
            "FROM entry_document_links edl "
            "JOIN journal_entries je ON je.id = edl.entry_id "
            "WHERE edl.document_id = ? "
            "ORDER BY entry_date, entry_id",
            (doc_id, doc_id),
        ).fetchall()
        journal_entries = [
            {
                "entry_id": r["entry_id"],
                "entry_date": r["entry_date"],
                "journal_code": r["journal_code"],
                "description": r["description"],
            }
            for r in je_rows
        ]

        # Bank allocations linked to this document, with bank transaction details
        alloc_rows = conn.execute(
            "SELECT a.bank_transaction_id as tx_id, a.allocated_amount, "
            "t.tx_date, t.amount, t.currency, t.counterparty_name, "
            "t.bank_account, t.structured_comm, t.free_comm "
            "FROM allocations a "
            "LEFT JOIN bank_transactions t ON t.id = a.bank_transaction_id "
            "WHERE a.document_id = ? "
            "ORDER BY t.tx_date, a.id",
            (doc_id,),
        ).fetchall()
        allocations = [
            {
                "tx_id": r["tx_id"],
                "allocated_amount": Decimal(str(r["allocated_amount"])),
                "tx_date": r["tx_date"],
                "tx_amount": Decimal(str(r["amount"])) if r["amount"] is not None else None,
                "tx_currency": r["currency"],
                "counterparty": r["counterparty_name"],
                "bank_account": r["bank_account"],
                "structured_comm": r["structured_comm"],
                "free_comm": r["free_comm"],
            }
            for r in alloc_rows
        ]

        # Duplicate siblings: other non-void docs with same supplier+date+amount
        siblings = conn.execute(
            "SELECT id, document_number, source_file FROM documents "
            "WHERE supplier_or_customer = ? AND document_date = ? "
            "AND amount_incl_vat = ? AND is_void = 0 AND id != ? "
            "ORDER BY created_at",
            (
                d["supplier_or_customer"],
                d["document_date"],
                d["amount_incl_vat"],
                doc_id,
            ),
        ).fetchall()

        ctx["doc"] = {
            "id": d["id"],
            "composite_hash": d["composite_hash"],
            "document_type": d["document_type"],
            "supplier_or_customer": d["supplier_or_customer"],
            "document_number": d["document_number"],
            "document_date": d["document_date"],
            "due_date": d["due_date"],
            "amount_excl_vat": Decimal(str(d["amount_excl_vat"])),
            "vat_amount": Decimal(str(d["vat_amount"])),
            "amount_incl_vat": Decimal(str(d["amount_incl_vat"])),
            "currency": d["currency"],
            "description": d["description"],
            "source_file": d["source_file"],
            "structured_comm": d["structured_comm"],
            "supplier_country_code": d["supplier_country_code"],
            "is_void": bool(d["is_void"]),
            "not_invoice_or_assimilated": bool(d["not_invoice_or_assimilated"]),
            "duplicate_of": d["duplicate_of"],
            "file_key": d["file_key"],
            "payment_reference": d["payment_reference"],
            "supplier_vat": d["supplier_vat"],
            "entity_id": d["entity_id"],
            "addressee_entity_id": d["addressee_entity_id"],
        }
        ctx["entity_name"] = None
        if d["entity_id"] is not None:
            ent = conn.execute(
                "SELECT name FROM entities WHERE id = ?", (d["entity_id"],)
            ).fetchone()
            if ent:
                ctx["entity_name"] = ent["name"]
        ctx["addressee_name"] = None
        if d["addressee_entity_id"] is not None:
            addressee = conn.execute(
                "SELECT name FROM entities WHERE id = ?", (d["addressee_entity_id"],)
            ).fetchone()
            if addressee:
                ctx["addressee_name"] = addressee["name"]
        notes_rows = conn.execute(
            "SELECT id, username, comment, created_at "
            "FROM document_notes "
            "WHERE document_id = ? ORDER BY id DESC",
            (doc_id,),
        ).fetchall()
        ctx["notes_history"] = [dict(r) for r in notes_rows]

        # Entry-document links (OD entries linked to this document).
        edl_rows = conn.execute(
            "SELECT edl.entry_id, edl.allocated_amount, edl.vat_date, "
            "je.entry_date, je.journal_code, je.description "
            "FROM entry_document_links edl "
            "JOIN journal_entries je ON je.id = edl.entry_id "
            "WHERE edl.document_id = ? "
            "ORDER BY edl.id",
            (doc_id,),
        ).fetchall()
        entry_doc_links = [
            {
                "entry_id": r["entry_id"],
                "allocated_amount": Decimal(str(r["allocated_amount"])),
                "vat_date": r["vat_date"],
                "entry_date": r["entry_date"],
                "journal_code": r["journal_code"],
                "description": r["description"],
            }
            for r in edl_rows
        ]

        ctx["vat_lines"] = vat_lines
        ctx["journal_entries"] = journal_entries
        ctx["allocations"] = allocations
        ctx["entry_doc_links"] = entry_doc_links
        doc_alloc_total = sum(a["allocated_amount"] for a in allocations)
        edl_total = sum(e["allocated_amount"] for e in entry_doc_links)
        combined_total = doc_alloc_total + edl_total
        doc_ccy = d["currency"] or "EUR"
        if doc_ccy != "EUR":
            ctx["doc_allocated_total"] = combined_total
            ctx["doc_unallocated_amount"] = Decimal("0")
            ctx["doc_is_partial"] = False
        else:
            doc_abs = abs(Decimal(str(d["amount_incl_vat"])))
            ctx["doc_allocated_total"] = combined_total
            ctx["doc_unallocated_amount"] = doc_abs - combined_total
            ctx["doc_is_partial"] = Decimal("0") < combined_total < doc_abs
        ctx["siblings"] = [dict(s) for s in siblings]
        ctx["all_entities"] = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name FROM entities ORDER BY name COLLATE NOCASE"
            ).fetchall()
        ]

        from komptine.audit import get_audit_log

        ctx["audit_trail"] = get_audit_log(conn, "document", doc_id)

        _add_document_deductions(conn, ctx, [doc_id])
        return templates.TemplateResponse(request, "document.html", context=ctx)
    finally:
        conn.close()


@router.get("/journal/{entry_id}", response_class=HTMLResponse)
def dashboard_entry_detail(request: Request, entry_id: int):
    """Render detail page for a single journal entry with its lines."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "journal")

        je = conn.execute(
            "SELECT id, entry_date, journal_code, description, "
            "bank_transaction_id, created_at "
            "FROM journal_entries WHERE id = ?",
            (entry_id,),
        ).fetchone()
        if je is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Journal entry not found")

        # Expand VAT lines at read time from linked document_vat_lines
        from komptine.journal import expand_entry_vat, get_journal_entry

        entry_obj = get_journal_entry(conn, entry_id)
        expanded = expand_entry_vat(conn, entry_obj)

        # Fetch account labels for expanded lines
        acct_codes = {ln.account_code for ln in expanded.lines}
        acct_labels: dict[str, str] = {}
        if acct_codes:
            ph = ",".join("?" for _ in acct_codes)
            for r in conn.execute(
                f"SELECT code, label FROM accounts WHERE code IN ({ph})",
                list(acct_codes),
            ).fetchall():
                acct_labels[r["code"]] = r["label"]

        # Build set of stored (account, debit, credit) tuples to detect derived lines
        stored_line_keys = [(ln.account_code, ln.debit, ln.credit) for ln in entry_obj.lines]

        lines = []
        total_debit = Decimal("0")
        total_credit = Decimal("0")
        for ln in expanded.lines:
            total_debit += ln.debit
            total_credit += ln.credit
            key = (ln.account_code, ln.debit, ln.credit)
            if key in stored_line_keys:
                derived = False
                stored_line_keys.remove(key)
            else:
                derived = True
            lines.append(
                {
                    "account_code": ln.account_code,
                    "account_label": acct_labels.get(ln.account_code, ""),
                    "description": ln.description or "",
                    "debit": ln.debit,
                    "credit": ln.credit,
                    "original_currency": ln.original_currency,
                    "original_amount": ln.original_amount,
                    "derived": derived,
                }
            )

        # Fetch documents: via bank TX allocations or entry_document_links
        if je["bank_transaction_id"]:
            doc_rows = conn.execute(
                "SELECT DISTINCT d.id, d.supplier_or_customer, d.document_number, "
                "d.document_date, d.amount_incl_vat, d.currency, "
                "NULL AS vat_date, NULL AS edl_allocated "
                "FROM allocations al "
                "JOIN documents d ON d.id = al.document_id "
                "WHERE al.bank_transaction_id = ?",
                (je["bank_transaction_id"],),
            ).fetchall()
        else:
            doc_rows = conn.execute(
                "SELECT d.id, d.supplier_or_customer, d.document_number, "
                "d.document_date, d.amount_incl_vat, d.currency, "
                "edl.vat_date, edl.allocated_amount AS edl_allocated "
                "FROM entry_document_links edl "
                "JOIN documents d ON d.id = edl.document_id "
                "WHERE edl.entry_id = ?",
                (entry_id,),
            ).fetchall()
        documents = [
            {
                "id": r["id"],
                "supplier": r["supplier_or_customer"],
                "doc_number": r["document_number"],
                "doc_date": r["document_date"],
                "amount": Decimal(str(r["amount_incl_vat"])) if r["amount_incl_vat"] else None,
                "currency": r["currency"],
                "vat_date": r["vat_date"],
                "edl_allocated": r["edl_allocated"],
            }
            for r in doc_rows
        ]

        # Active accounts for the edit form dropdown
        acct_rows = conn.execute(
            "SELECT code, label, account_type FROM accounts WHERE is_active = 1 ORDER BY code",
        ).fetchall()
        accounts = [
            {"code": r["code"], "label": r["label"], "type": r["account_type"]} for r in acct_rows
        ]

        # FX currencies for the edit form
        fx_rows = conn.execute(
            "SELECT DISTINCT from_currency FROM exchange_rates "
            "WHERE to_currency = 'EUR' ORDER BY from_currency",
        ).fetchall()
        fx_currencies = [r["from_currency"] for r in fx_rows]

        # Raw (stored) lines for the edit form
        raw_lines = [
            {
                "account_code": ln.account_code,
                "debit": str(ln.debit),
                "credit": str(ln.credit),
                "description": ln.description or "",
                "original_currency": ln.original_currency or "",
                "original_amount": (
                    str(ln.original_amount) if ln.original_amount is not None else ""
                ),
            }
            for ln in entry_obj.lines
        ]

        ctx["entry"] = {
            "id": je["id"],
            "entry_date": je["entry_date"],
            "journal_code": je["journal_code"],
            "description": je["description"],
            "bank_transaction_id": je["bank_transaction_id"],
        }
        ctx["lines"] = lines
        ctx["raw_lines"] = raw_lines
        ctx["documents"] = documents
        ctx["total_debit"] = total_debit
        ctx["total_credit"] = total_credit
        ctx["accounts"] = accounts
        ctx["fx_currencies"] = fx_currencies
        ctx["has_fx"] = any(
            ln["original_currency"] and ln["original_currency"] != "EUR" for ln in lines
        )
        # Determine the display currency for totals
        currencies = {ln["original_currency"] or "EUR" for ln in lines}
        ctx["entry_currency_symbol"] = _currency_symbol(
            currencies.pop() if len(currencies) == 1 else "EUR"
        )
        # A write-off entry links back to the register that created it
        # (both directions of the link).  Tolerant of the
        # tables being absent on a pre-migration DB.
        ctx["tax_write_off_year"] = None
        try:
            wo = conn.execute(
                "SELECT year FROM tax_write_offs WHERE entry_id = ?", (entry_id,)
            ).fetchone()
            if wo is not None:
                ctx["tax_write_off_year"] = wo["year"]
        except OperationalError:
            pass
        _add_document_deductions(conn, ctx, [d["id"] for d in documents])
        if "deductions" in ctx:
            try:
                vwo = conn.execute(
                    "SELECT expiry_year FROM vat_write_offs WHERE entry_id = ?", (entry_id,)
                ).fetchone()
                if vwo is not None:
                    ctx["vat_write_off_year"] = vwo["expiry_year"]
            except OperationalError:
                pass
        return templates.TemplateResponse(request, "entry.html", context=ctx)
    finally:
        conn.close()


@router.get("/ledger", response_class=HTMLResponse)
def dashboard_ledger_index(request: Request):
    """General ledger index: all accounts with activity in the year.

    Every row equals the sum of its drill-down ledger rows — see
    ``reports.ledger_index_accounts`` (position overlay, VAT netting, one
    unified 411 row).
    """
    from komptine.reports import ledger_index_accounts

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "ledger")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]

        accounts = ledger_index_accounts(conn, year)

        totals = {"debit": Decimal("0"), "credit": Decimal("0")}
        type_counts = {t: 0 for t in ("asset", "liability", "equity", "income", "expense")}
        for a in accounts:
            totals["debit"] += a["debit"]
            totals["credit"] += a["credit"]
            if a["type"] in type_counts:
                type_counts[a["type"]] += 1

        type_filter = request.query_params.get("type", "all")
        if type_filter != "all":
            accounts = [a for a in accounts if a["type"] == type_filter]

        ctx["accounts"] = accounts
        ctx["type_filter"] = type_filter
        ctx["type_counts"] = type_counts
        ctx["totals"] = totals
        return templates.TemplateResponse(request, "ledger_index.html", context=ctx)
    finally:
        conn.close()


@router.get("/entities", response_class=HTMLResponse)
def dashboard_entities(request: Request):
    """Render the entities view with alias mapping to bank/document counterparties."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "entities")

        from komptine.entities import list_with_counts

        enriched = list_with_counts(conn)
        total_aliases = sum(len(e["aliases"]) for e in enriched)

        uncategorized = [e for e in enriched if not e["category"]]
        categories: dict[str, list[dict]] = {}
        for e in enriched:
            if e["category"]:
                categories.setdefault(e["category"], []).append(e)

        unmapped_bank = [
            {"name": r["counterparty_name"], "tx_count": r["tx_count"]}
            for r in conn.execute(
                "SELECT counterparty_name, COUNT(*) AS tx_count "
                "FROM bank_transactions "
                "WHERE counterparty_name IS NOT NULL AND entity_id IS NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM entity_aliases ea "
                "  WHERE ea.alias = bank_transactions.counterparty_name"
                ") "
                "GROUP BY counterparty_name "
                "ORDER BY tx_count DESC, counterparty_name"
            ).fetchall()
        ]
        unmapped_docs = [
            r["supplier_or_customer"]
            for r in conn.execute(
                "SELECT DISTINCT supplier_or_customer FROM documents "
                "WHERE is_void = 0 AND not_invoice_or_assimilated = 0 AND entity_id IS NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM entity_aliases ea "
                "  WHERE ea.alias = documents.supplier_or_customer"
                ") "
                "ORDER BY supplier_or_customer"
            ).fetchall()
        ]

        # Bank txs with an IBAN not yet registered in entity_ibans
        unmatched_iban_rows = conn.execute(
            "SELECT "
            "  UPPER(REPLACE(REPLACE(REPLACE("
            "    bt.counterparty_account, ' ', ''), '-', ''), '.', '')) AS norm_iban, "
            "  bt.counterparty_name, "
            "  COUNT(*) AS tx_count, "
            "  MIN(bt.entity_id) AS entity_id "
            "FROM bank_transactions bt "
            "WHERE bt.counterparty_account IS NOT NULL "
            "AND bt.counterparty_account != '' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM entity_ibans ei "
            "  WHERE ei.iban = UPPER(REPLACE(REPLACE(REPLACE("
            "    bt.counterparty_account, ' ', ''), '-', ''), '.', ''))"
            ") "
            "AND UPPER(REPLACE(REPLACE(REPLACE("
            "  bt.counterparty_account, ' ', ''), '-', ''), '.', '')) "
            "NOT LIKE 'EUR%' "
            "GROUP BY norm_iban "
            "ORDER BY tx_count DESC"
        ).fetchall()
        from komptine.entities import _is_card_iban, card_payment_ibans

        card_ibans = card_payment_ibans(conn)
        # Batch-load entity names for unmatched IBANs (avoid N+1)
        iban_entity_ids = {r["entity_id"] for r in unmatched_iban_rows if r["entity_id"]}
        iban_entity_names: dict[int, str] = {}
        if iban_entity_ids:
            ph = ",".join("?" * len(iban_entity_ids))
            for nr in conn.execute(
                f"SELECT id, name FROM entities WHERE id IN ({ph})",
                tuple(iban_entity_ids),
            ).fetchall():
                iban_entity_names[nr["id"]] = nr["name"]

        unmatched_ibans = [
            {
                "iban": r["norm_iban"],
                "counterparty_name": r["counterparty_name"],
                "tx_count": r["tx_count"],
                "entity_id": r["entity_id"],
                "entity_name": iban_entity_names.get(r["entity_id"]),
            }
            for r in unmatched_iban_rows
            if not _is_card_iban(r["norm_iban"], card_ibans)
        ]

        from komptine.entities import check_iban_entity_conflicts

        iban_conflicts = check_iban_entity_conflicts(conn)

        # IBANs registered to more than one entity
        shared_iban_rows = conn.execute(
            "SELECT ei.iban, ei.entity_id, e.name AS entity_name "
            "FROM entity_ibans ei "
            "JOIN entities e ON e.id = ei.entity_id "
            "WHERE ei.iban IN ("
            "  SELECT iban FROM entity_ibans "
            "  GROUP BY iban HAVING COUNT(DISTINCT entity_id) > 1"
            ") "
            "ORDER BY ei.iban, e.name"
        ).fetchall()
        shared_ibans: dict[str, list[dict]] = {}
        for row in shared_iban_rows:
            shared_ibans.setdefault(row["iban"], []).append(
                {"entity_id": row["entity_id"], "entity_name": row["entity_name"]}
            )

        own_entity_row = conn.execute(
            "SELECT value FROM company_info WHERE key = 'own_entity_id'"
        ).fetchone()
        ctx["own_entity_id"] = int(own_entity_row["value"]) if own_entity_row else None
        ctx["entities"] = enriched
        ctx["entity_options"] = [{"id": e["id"], "name": e["name"]} for e in enriched]
        ctx["uncategorized"] = uncategorized
        ctx["categories"] = dict(sorted(categories.items()))
        ctx["all_categories"] = sorted(categories.keys())
        ctx["unmapped_bank"] = unmapped_bank
        ctx["unmapped_docs"] = unmapped_docs
        ctx["unmatched_ibans"] = unmatched_ibans
        ctx["iban_conflicts"] = iban_conflicts
        ctx["shared_ibans"] = shared_ibans
        ctx["stats"] = {
            "total": len(enriched),
            "total_aliases": total_aliases,
            "unmapped_bank": len(unmapped_bank),
            "unmapped_docs": len(unmapped_docs),
            "unmatched_ibans": len(unmatched_ibans),
            "iban_conflicts": len(iban_conflicts),
        }
        return templates.TemplateResponse(request, "entities.html", context=ctx)
    finally:
        conn.close()


@router.get("/entities/suggest-vat", response_class=HTMLResponse)
def dashboard_suggest_vat(request: Request):
    """Staging page for VAT number suggestions derived from document supplier_vat fields."""
    from komptine.entities import suggest_vat_numbers

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "entities")
        suggestions, conflicts = suggest_vat_numbers(conn)
        ctx["suggestions"] = [s for s in suggestions if not s.already_assigned]
        ctx["already_assigned"] = [s for s in suggestions if s.already_assigned]
        ctx["conflicts"] = conflicts
        return templates.TemplateResponse(request, "suggest_vat.html", context=ctx)
    finally:
        conn.close()


@router.get("/entity/{entity_id}", response_class=HTMLResponse)
def dashboard_entity_detail(request: Request, entity_id: int):
    """Render detail page for a single entity with its documents and bank transactions."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "entities")

        entity = conn.execute(
            "SELECT id, name, entity_type, notes, category FROM entities WHERE id = ?",
            (entity_id,),
        ).fetchone()
        if entity is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Entity not found")

        ctx["entity"] = dict(entity)

        aliases = conn.execute(
            "SELECT id, alias, source FROM entity_aliases WHERE entity_id = ? ORDER BY alias",
            (entity_id,),
        ).fetchall()
        ctx["aliases"] = [dict(a) for a in aliases]

        vat_numbers = conn.execute(
            "SELECT id, vat_number, country_code FROM entity_vat_numbers "
            "WHERE entity_id = ? ORDER BY vat_number",
            (entity_id,),
        ).fetchall()
        ctx["vat_numbers"] = [dict(v) for v in vat_numbers]

        docs = conn.execute(
            "SELECT d.id, d.document_date, d.supplier_or_customer, "
            "d.document_number, d.document_type, d.amount_incl_vat, d.currency, "
            "d.duplicate_of, "
            "EXISTS(SELECT 1 FROM allocations a "
            "WHERE a.document_id = d.id) AS has_allocation "
            "FROM documents d "
            "WHERE d.entity_id = ? AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
            "ORDER BY d.document_date DESC",
            (entity_id,),
        ).fetchall()

        matched_docs = []
        unmatched_docs = []
        for r in docs:
            is_dupe = r["duplicate_of"] is not None
            matched = bool(r["has_allocation"])
            if is_dupe and not matched:
                continue
            doc = {
                "id": r["id"],
                "date": r["document_date"],
                "supplier": r["supplier_or_customer"],
                "number": r["document_number"],
                "type": r["document_type"],
                "amount": Decimal(str(r["amount_incl_vat"]))
                if r["amount_incl_vat"]
                else Decimal("0"),
                "currency": r["currency"] or "EUR",
                "matched": matched,
            }
            if matched:
                matched_docs.append(doc)
            else:
                unmatched_docs.append(doc)
        ctx["matched_docs"] = matched_docs
        ctx["unmatched_docs"] = unmatched_docs

        txns = conn.execute(
            "SELECT id, tx_date, amount, currency, counterparty_name, "
            "bank_account, free_comm "
            "FROM bank_transactions WHERE entity_id = ? "
            "ORDER BY tx_date DESC",
            (entity_id,),
        ).fetchall()

        tx_ids = [r["id"] for r in txns]
        matched_tx_ids: set[int] = set()
        implied_tx_ids: set[int] = set()
        offset_tx_ids: set[int] = set()
        if tx_ids:
            ph = ",".join("?" * len(tx_ids))
            matched_tx_ids = {
                r["bank_transaction_id"]
                for r in conn.execute(
                    "SELECT DISTINCT bank_transaction_id FROM allocations "
                    f"WHERE bank_transaction_id IN ({ph})",
                    tx_ids,
                ).fetchall()
            }
            implied_tx_ids = {
                r["bank_transaction_id"]
                for r in conn.execute(
                    "SELECT bank_transaction_id "
                    "FROM bank_transaction_implied_vat "
                    f"WHERE bank_transaction_id IN ({ph})",
                    tx_ids,
                ).fetchall()
            }
            offset_tx_ids = {
                r["tid"]
                for r in conn.execute(
                    "SELECT bank_transaction_id AS tid FROM bank_transaction_offsets "
                    f"WHERE bank_transaction_id IN ({ph}) "
                    "UNION "
                    "SELECT offset_transaction_id AS tid FROM bank_transaction_offsets "
                    f"WHERE offset_transaction_id IN ({ph})",
                    tx_ids + tx_ids,
                ).fetchall()
            }

        ctx["bank_txns"] = [
            {
                "id": r["id"],
                "date": r["tx_date"],
                "amount": Decimal(str(r["amount"])),
                "currency": r["currency"],
                "counterparty": r["counterparty_name"],
                "bank_account": r["bank_account"],
                "free_comm": r["free_comm"],
                "matched": r["id"] in matched_tx_ids,
                "implied": r["id"] in implied_tx_ids,
                "offset": r["id"] in offset_tx_ids,
            }
            for r in txns
        ]

        # Audit trail
        from komptine.audit import get_audit_log

        ctx["audit_trail"] = get_audit_log(conn, "entity", entity_id)

        return templates.TemplateResponse(request, "entity_detail.html", context=ctx)
    finally:
        conn.close()


@router.get("/entity-accounts", response_class=HTMLResponse)
def dashboard_entity_accounts(request: Request):
    """Amounts allocated per entity per account."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "entity-accounts")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]
        date_start, date_end = exercise_start(conn, year), exercise_end(conn, year)

        # Two lighter queries instead of one 7-table JOIN.
        # Bank-transaction entity path (3 joins, no document table).
        bt_rows = conn.execute(
            "SELECT e.id AS entity_id, e.name AS entity_name, "
            "  jel.account_code, a.label AS account_label, "
            "  jel.debit, jel.credit, jel.original_currency "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "JOIN accounts a ON a.code = jel.account_code "
            "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
            "JOIN entities e ON e.id = bt.entity_id "
            "WHERE jel.account_code NOT LIKE '55%' "
            "  AND je.entry_date >= ? AND je.entry_date <= ?",
            (date_start, date_end),
        ).fetchall()

        # Document entity path via allocations (no bank table).
        doc_rows = conn.execute(
            "SELECT e.id AS entity_id, e.name AS entity_name, "
            "  jel.account_code, a.label AS account_label, "
            "  jel.debit, jel.credit, jel.original_currency "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "JOIN accounts a ON a.code = jel.account_code "
            "JOIN allocations al ON al.bank_transaction_id = je.bank_transaction_id "
            "JOIN documents d ON d.id = al.document_id "
            "JOIN entities e ON e.id = d.entity_id "
            "WHERE jel.account_code NOT LIKE '55%' "
            "  AND je.entry_date >= ? AND je.entry_date <= ? "
            "  AND (je.bank_transaction_id IS NULL "
            "    OR NOT EXISTS ("
            "      SELECT 1 FROM bank_transactions bt2 "
            "      WHERE bt2.id = je.bank_transaction_id "
            "        AND bt2.entity_id IS NOT NULL))",
            (date_start, date_end),
        ).fetchall()

        # FX rates — single lookup, applied in Python.
        fx_rates: dict[str, Decimal] = {}
        rate_rows = conn.execute(
            "SELECT from_currency, CAST(rate AS TEXT) AS rate "
            "FROM exchange_rates "
            "WHERE to_currency = 'EUR' AND rate_date = ?",
            (date_end,),
        ).fetchall()
        for rr in rate_rows:
            fx_rates[rr["from_currency"]] = Decimal(rr["rate"])

        # Accumulate (entity_id, account_code) → totals.
        totals: dict[tuple[int, str], list] = {}
        entity_names: dict[int, str] = {}
        account_labels: dict[str, str] = {}

        def _accumulate(rows: list) -> None:
            for r in rows:
                eid, acct = r["entity_id"], r["account_code"]
                entity_names[eid] = r["entity_name"]
                account_labels[acct] = r["account_label"]
                rate = fx_rates.get(r["original_currency"], Decimal(1))
                debit = Decimal(str(r["debit"] or 0)) * rate
                credit = Decimal(str(r["credit"] or 0)) * rate
                key = (eid, acct)
                if key not in totals:
                    totals[key] = [Decimal(0), Decimal(0)]
                totals[key][0] += debit
                totals[key][1] += credit

        _accumulate(bt_rows)
        _accumulate(doc_rows)

        entities: dict[int, dict] = {}
        all_account_codes: set[str] = set()
        for (eid, acct), (td, tc) in totals.items():
            if eid not in entities:
                entities[eid] = {"name": entity_names[eid], "accounts": []}
            entities[eid]["accounts"].append((acct, account_labels[acct], td - tc))
            all_account_codes.add(acct)

        for ent in entities.values():
            ent["accounts"].sort(key=lambda a: a[0])

        entity_list = sorted(entities.values(), key=lambda e: e["name"].lower())

        ctx["entity_list"] = entity_list
        ctx["stats"] = {
            "entities": len(entity_list),
            "accounts": len(all_account_codes),
        }
        return templates.TemplateResponse(request, "entity_accounts.html", context=ctx)
    finally:
        conn.close()


@router.get("/rules", response_class=HTMLResponse)
def dashboard_rules(request: Request):
    """Render the counterparty rules management page."""
    from komptine.matching import list_rules

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "rules")
        rules = list_rules(conn)

        account_labels: dict[str, str] = {}
        all_codes = set()
        for r in rules:
            all_codes.add(r.default_account_code)
            if r.account_code_incoming:
                all_codes.add(r.account_code_incoming)
            if r.account_code_outgoing:
                all_codes.add(r.account_code_outgoing)
        if all_codes:
            placeholders = ",".join("?" * len(all_codes))
            label_rows = conn.execute(
                f"SELECT code, label FROM accounts WHERE code IN ({placeholders})",
                tuple(all_codes),
            ).fetchall()
            for lr in label_rows:
                account_labels[lr["code"]] = lr["label"]

        enriched = []
        entity_ids = set()
        direction_aware = 0
        for r in rules:
            entity_ids.add(r.entity_id)
            if r.account_code_incoming or r.account_code_outgoing:
                direction_aware += 1
            enriched.append(
                {
                    "id": r.id,
                    "entity_id": r.entity_id,
                    "entity_name": r.entity_name,
                    "default_account_code": r.default_account_code,
                    "default_account_label": account_labels.get(r.default_account_code, ""),
                    "description": r.description,
                    "account_code_incoming": r.account_code_incoming,
                    "account_code_outgoing": r.account_code_outgoing,
                }
            )

        entities = conn.execute("SELECT id, name FROM entities ORDER BY name").fetchall()

        acct_rows = conn.execute(
            "SELECT code, label, account_type FROM accounts "
            "WHERE account_type IN ('expense', 'income', 'asset', 'liability', 'equity') "
            "AND code NOT LIKE '55%' "
            "ORDER BY code"
        ).fetchall()

        ctx["rules"] = enriched
        ctx["available_accounts"] = [
            {"code": r["code"], "label": r["label"], "type": r["account_type"]} for r in acct_rows
        ]
        ctx["entities"] = [{"id": e["id"], "name": e["name"]} for e in entities]
        ctx["entity_count"] = len(entity_ids)
        ctx["direction_aware_count"] = direction_aware
        return templates.TemplateResponse(request, "rules.html", context=ctx)
    finally:
        conn.close()


@router.post("/rules/add", response_class=RedirectResponse)
async def dashboard_add_rule(request: Request):
    """Add a new counterparty rule from the dashboard form."""
    from komptine.matching import add_rule

    conn = _conn(request)
    try:
        form = await request.form()
        add_rule(
            conn,
            entity_id=int(form["entity_id"]),
            account_code=form["account_code"].strip(),
            description=form.get("description", "").strip() or None,
            account_code_incoming=form.get("account_code_incoming", "").strip() or None,
            account_code_outgoing=form.get("account_code_outgoing", "").strip() or None,
        )
        return RedirectResponse("/dashboard/rules", status_code=303)
    finally:
        conn.close()


@router.post("/rules/{rule_id}/edit", response_class=RedirectResponse)
async def dashboard_edit_rule(request: Request, rule_id: int):
    """Update an existing counterparty rule."""
    from komptine.matching import update_rule

    conn = _conn(request)
    try:
        form = await request.form()
        update_rule(
            conn,
            rule_id=rule_id,
            default_account_code=form["default_account_code"].strip(),
            description=form.get("description", "").strip() or None,
            account_code_incoming=form.get("account_code_incoming", "").strip() or None,
            account_code_outgoing=form.get("account_code_outgoing", "").strip() or None,
        )
        return RedirectResponse("/dashboard/rules", status_code=303)
    finally:
        conn.close()


@router.post("/rules/{rule_id}/delete", response_class=RedirectResponse)
async def dashboard_delete_rule(request: Request, rule_id: int):
    """Delete a counterparty rule."""
    from komptine.matching import remove_rule

    conn = _conn(request)
    try:
        remove_rule(conn, rule_id)
        return RedirectResponse("/dashboard/rules", status_code=303)
    finally:
        conn.close()


@router.get("/ledger/{account_code}", response_class=HTMLResponse)
def dashboard_ledger(request: Request, account_code: str):
    """Render the account ledger for a given year."""
    from komptine.reports import (
        VAT_INPUT_ACCOUNT,
        VAT_OUTPUT_ACCOUNT,
        account_ledger,
        computed_vat_detail,
        detect_account_currency,
        ledger_position_reconciliation,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "ledger")
        year = ctx["year"] if ctx["year"] != "all" else ctx["years"][0]

        acct = conn.execute(
            "SELECT label, account_type FROM accounts WHERE code = ?", (account_code,)
        ).fetchone()
        ctx["account_code"] = account_code
        ctx["account_label"] = acct["label"] if acct else account_code
        # A result account opens every exercise at zero: the prior exercise's
        # charges and income were appropriated to equity at close, so they are
        # not a balance this year's ledger builds on.  Only balance-sheet
        # accounts carry one.
        is_pnl_account = acct is not None and acct["account_type"] in ("income", "expense")
        from_date = request.query_params.get("from_date", exercise_start(conn, year))
        ctx["from_date"] = from_date

        native_ccy = detect_account_currency(conn, account_code)
        fx_convert = native_ccy is None
        ctx["account_currency"] = native_ccy

        ledger_rows = account_ledger(
            conn,
            account_code,
            from_date=from_date,
            to_date=exercise_end(conn, year),
            fx_convert=fx_convert,
        )
        ctx["rows"] = ledger_rows

        # Class 6/7 stays at zero (see is_pnl_account): carrying prior exercises
        # in would make the running balance column — which adds the opening to
        # every row — disagree with this year's trial balance, P&L, ledger index
        # and .xlsx export, all of which are period-scoped.
        if is_pnl_account:
            prior_rows: list = []
            opening_balance = Decimal("0")
        else:
            prior_rows = account_ledger(
                conn, account_code, to_date=exercise_end(conn, int(year) - 1), fx_convert=fx_convert
            )
            opening_balance = prior_rows[-1].balance if prior_rows else Decimal("0")
        ctx["prior_rows"] = prior_rows
        ctx["opening_balance"] = opening_balance

        # EUR carrying reconciliation for a position-carried B/S account
        # : the native ledger above (BTC quantities, USD
        # nominals) bridges to the euro balance-sheet line through the
        # position register.  None for EUR accounts / position-free ledgers.
        recon = ledger_position_reconciliation(conn, account_code, exercise_end(conn, year))
        if recon is not None:
            ctx["position_reconciliation"] = recon
        all_rows_currencies = {
            r.original_currency for r in (*ledger_rows, *prior_rows) if r.original_currency
        }
        if len(all_rows_currencies) == 1:
            ctx["currency_symbol"] = _currency_symbol(next(iter(all_rows_currencies)))
        else:
            ctx["currency_symbol"] = "€"
        fx_currencies = {r.original_currency for r in ledger_rows if r.original_currency}
        ctx["has_fx"] = bool(fx_currencies) and fx_convert
        if ctx["has_fx"]:
            rate_date = exercise_end(conn, year)
            fx_rates: dict[str, str] = {}
            for ccy in sorted(fx_currencies):
                rate_row = conn.execute(
                    "SELECT rate FROM exchange_rates "
                    "WHERE from_currency = ? AND to_currency = 'EUR' AND rate_date = ?",
                    (ccy, rate_date),
                ).fetchone()
                if rate_row:
                    fx_rates[ccy] = rate_row["rate"]
            ctx["fx_rates"] = fx_rates
            ctx["fx_rate_date"] = rate_date
        if account_code in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT):
            ctx["derived_vat_rows"] = computed_vat_detail(
                conn,
                account_code,
                from_date=exercise_start(conn, year),
                to_date=exercise_end(conn, year),
            )
        # Fixed-asset depreciation shortfall is materialised as synthetic AMO
        # rows inside account_ledger (source="depreciation") — the same rows
        # the Excel export writes.  No separate additive panel: the download
        # must equal the on-screen total.

        # Read-time derived FX / impairment / realisation accounts: sourced
        # solely from the position register (position_pnl_breakdown), never an
        # ambient gap/reval.  Show this account's amount plus the full register
        # breakdown for the year so the figure reconciles to the P&L.
        from komptine.positions import (
            FX_GAIN_ACCOUNT,
            FX_LOSS_ACCOUNT,
            IMPAIRMENT_EXPENSE_ACCOUNT,
            IMPAIRMENT_REVERSAL_ACCOUNT,
            REALIZATION_GAIN_ACCOUNT,
            REALIZATION_LOSS_ACCOUNT,
        )

        if account_code in (
            FX_GAIN_ACCOUNT,
            FX_LOSS_ACCOUNT,
            IMPAIRMENT_EXPENSE_ACCOUNT,
            IMPAIRMENT_REVERSAL_ACCOUNT,
            REALIZATION_GAIN_ACCOUNT,
            REALIZATION_LOSS_ACCOUNT,
        ):
            from komptine.positions import position_pnl_breakdown

            try:
                breakdown = position_pnl_breakdown(
                    conn, exercise_start(conn, year), exercise_end(conn, year)
                )
            except Exception:
                breakdown = {}
            ctx["derived_fx_amount"] = breakdown.get(account_code, Decimal("0"))
            ctx["derived_fx_breakdown"] = [
                {"account_code": c, "amount": breakdown[c]}
                for c in sorted(breakdown)
                if breakdown[c] != Decimal("0")
            ]

        return templates.TemplateResponse(request, "ledger.html", context=ctx)
    finally:
        conn.close()


@router.put("/bank/{tx_id}/toggle-lock")
def dashboard_toggle_lock(request: Request, tx_id: int):
    """Toggle lock on a bank transaction (dashboard-only, not exposed as API)."""
    from komptine.exceptions import KomptineError

    conn = _conn(request)
    try:
        row = conn.execute(
            "SELECT account_locked FROM bank_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if not row:
            raise KomptineError(f"Bank transaction {tx_id} not found")
        new_val = 0 if row["account_locked"] else 1
        conn.execute(
            "UPDATE bank_transactions SET account_locked = ? WHERE id = ?",
            (new_val, tx_id),
        )
        conn.commit()
        return {"account_locked": bool(new_val)}
    finally:
        conn.close()


@router.put("/bank/{tx_id}/toggle-doc-na")
async def dashboard_toggle_doc_na(request: Request, tx_id: int):
    """Set or clear the per-transaction 'no documentation required' (N/A) flag.

    Dashboard-only (not exposed as API). When set, the transaction's document
    status is 'N/A' regardless of allocations or account-level exemption.

    The body names the value to set and states *why*
    (``{"doc_not_required": true|false, "reason": "..."}``): the coverage page's
    N/A registry shows that reason as the justification for the gap, so a
    boilerplate stand-in would be worse than no flag at all. A missing value or
    an empty reason is refused (400), and the acting user is required, never
    defaulted. The route sets the flag to the value given and never toggles it,
    so a call repeated by mistake changes nothing. Setting the value the
    flag already has changes nothing (``changed`` is false, no audit entry);
    ``komptine bank set-doc-not-required`` is the same writer.
    """
    from fastapi.responses import JSONResponse

    from komptine.auth import require_authenticated_user
    from komptine.bank import set_doc_not_required

    username = require_authenticated_user(request)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    reason = (body.get("reason") or "").strip() if isinstance(body.get("reason"), str) else ""
    if not reason:
        return JSONResponse(
            {"error": _t(request, "A reason is required to change the N/A flag")},
            status_code=400,
        )
    value = body.get("doc_not_required")
    if not isinstance(value, bool):
        return JSONResponse(
            {"error": _t(request, "Say which value to set: doc_not_required true or false")},
            status_code=400,
        )

    conn = _conn(request)
    try:
        changed = set_doc_not_required(
            conn,
            tx_id,
            value=value,
            username=username,
            reason=reason,
        )
        conn.commit()
        return {"doc_not_required": value, "changed": changed}
    finally:
        conn.close()


@router.put("/bank/{tx_id}/notes")
async def dashboard_update_notes(request: Request, tx_id: int):
    """Add a timestamped note to a bank transaction."""
    from komptine.auth import require_authenticated_user
    from komptine.notes import add_note

    body = await request.json()
    comment = (body.get("notes") or "").strip()
    if not comment:
        from fastapi.responses import JSONResponse

        return JSONResponse({"error": _t(request, "Comment must not be empty")}, status_code=400)
    conn = _conn(request)
    try:
        return add_note(
            conn,
            "bank_transaction",
            tx_id,
            username=require_authenticated_user(request),
            comment=comment,
        )
    finally:
        conn.close()


@router.put("/document/{doc_id}/notes")
async def dashboard_add_document_note(request: Request, doc_id: str):
    """Add a timestamped note to a document."""
    from komptine.auth import require_authenticated_user
    from komptine.notes import add_note

    body = await request.json()
    comment = (body.get("comment") or "").strip()
    if not comment:
        from fastapi.responses import JSONResponse

        return JSONResponse({"error": _t(request, "Comment must not be empty")}, status_code=400)
    conn = _conn(request)
    try:
        return add_note(
            conn, "document", doc_id, username=require_authenticated_user(request), comment=comment
        )
    finally:
        conn.close()


@router.get("/matching", response_class=HTMLResponse)
def dashboard_matching(request: Request):
    """Auto-matching preview screen."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "matching")
        year = ctx["year"]
        if isinstance(year, int):
            row = conn.execute(
                "SELECT 1 FROM year_snapshots WHERE year = ? AND superseded_at IS NULL",
                (year,),
            ).fetchone()
            ctx["year_closed"] = row is not None
        else:
            ctx["year_closed"] = False
        from komptine.matching import count_live_duplicate_documents

        ctx["dup_extras"], ctx["dup_groups"] = count_live_duplicate_documents(conn)
        return templates.TemplateResponse(request, "matching.html", context=ctx)
    finally:
        conn.close()


@router.get("/journal-links", response_class=HTMLResponse)
def dashboard_entry_links(request: Request):
    """Entry–document links dashboard: active links + orphan documents."""
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "journal-links")
        year = ctx["year"]

        if isinstance(year, int):
            year_start = exercise_start(conn, year)
            year_end = exercise_end(conn, year)
            date_filter = "AND je.entry_date >= ? AND je.entry_date <= ?"
            date_params: tuple = (year_start, year_end)
            orphan_filter = "AND d.document_date >= ? AND d.document_date <= ?"
            orphan_params: tuple = (year_start, year_end)
        else:
            date_filter = ""
            date_params = ()
            orphan_filter = ""
            orphan_params = ()

        links = conn.execute(
            "SELECT edl.entry_id, edl.document_id, edl.allocated_amount, "
            "edl.vat_date, edl.created_at, "
            "je.entry_date, je.journal_code, je.description, "
            "d.supplier_or_customer AS supplier "
            "FROM entry_document_links edl "
            "JOIN journal_entries je ON je.id = edl.entry_id "
            "JOIN documents d ON d.id = edl.document_id "
            f"WHERE 1=1 {date_filter} "
            "ORDER BY edl.vat_date DESC, edl.created_at DESC",
            date_params,
        ).fetchall()

        total_linked = sum(Decimal(str(lk["allocated_amount"])) for lk in links)

        orphans = conn.execute(
            "SELECT d.id, d.document_date, d.document_type, "
            "d.supplier_or_customer, d.document_number, "
            "d.amount_incl_vat, d.description "
            "FROM documents d "
            "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
            "AND d.duplicate_of IS NULL "
            "AND d.id NOT IN ("
            "  SELECT a.document_id FROM allocations a"
            ") "
            "AND d.id NOT IN ("
            "  SELECT edl2.document_id FROM entry_document_links edl2"
            ") "
            f"{orphan_filter} "
            "ORDER BY d.document_date DESC",
            orphan_params,
        ).fetchall()

        ctx["links"] = links
        ctx["total_linked"] = total_linked
        ctx["orphans"] = orphans
        return templates.TemplateResponse(
            request,
            "entry_links.html",
            context=ctx,
        )
    finally:
        conn.close()


@router.get("/intercompany", response_class=HTMLResponse)
def dashboard_intercompany(request: Request):
    """Render the intercompany reconciliation page."""
    import os

    from komptine.intercompany import (
        _canonical_flag,
        get_intercompany_connection,
        list_account_mappings,
        reconcile,
    )

    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "intercompany")
        # Account mappings are single-sourced in the canonical company's database.
        # Only the canonical instance manages them; replicas display them read-only.
        is_canonical = _canonical_flag(conn) != "0"
        ctx["is_canonical"] = is_canonical
        ctx["mappings"] = list_account_mappings(conn) if is_canonical else []

        if not os.environ.get("INTERCOMPANY_DB_URL"):
            ctx["error"] = _t(
                request,
                "Intercompany reconciliation must be run from the canonical database. "
                "This instance does not have an intercompany connection configured.",
            )
            ctx["report"] = None
            return templates.TemplateResponse(request, "intercompany.html", context=ctx)

        remote_conn = get_intercompany_connection()
        try:
            ctx["report"] = reconcile(conn, remote_conn)
            ctx["error"] = None
            # On a replica, surface the canonical mappings (oriented to this
            # company's perspective) read-only for visibility.
            if not is_canonical:
                ctx["mappings"] = ctx["report"]["account_mappings"]
        finally:
            remote_conn._close_real()

        return templates.TemplateResponse(request, "intercompany.html", context=ctx)
    finally:
        conn.close()


@router.post("/intercompany/add-mapping", response_class=RedirectResponse)
async def dashboard_add_intercompany_mapping(request: Request):
    """Add an intercompany account mapping via form POST."""
    from komptine.intercompany import add_account_mapping

    conn = _conn(request)
    try:
        form = await request.form()
        add_account_mapping(
            conn,
            local_code=str(form["local_account_code"]),
            remote_code=str(form["remote_account_code"]),
            label=str(form.get("label", "")) or None,
            mapping_type=str(form.get("mapping_type", "cc")),
        )
        return RedirectResponse("/dashboard/intercompany", status_code=303)
    finally:
        conn.close()


@router.post("/intercompany/remove-mapping", response_class=RedirectResponse)
async def dashboard_remove_intercompany_mapping(request: Request):
    """Remove an intercompany account mapping via form POST."""
    from komptine.intercompany import delete_account_mapping

    conn = _conn(request)
    try:
        form = await request.form()
        delete_account_mapping(
            conn,
            local_code=str(form["local_account_code"]),
            remote_code=str(form["remote_account_code"]),
            mapping_type=str(form["mapping_type"]) if "mapping_type" in form else None,
        )
        return RedirectResponse("/dashboard/intercompany", status_code=303)
    finally:
        conn.close()


@router.get("/explications", response_class=HTMLResponse)
def dashboard_explications(request: Request):
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "explications")
        # A company whose statutory first exercise spans more than one calendar
        # year (a long first exercise, e.g. incorporation late in the year)
        # records it in company_info.pnl_year_groups as e.g. [[2018, 2019]] —
        # the same key /pnl-by-year merges into a single column.  Surface the
        # earliest such group so the explanation page can tell the reader those
        # calendar years are one exercise.  None for companies without one (no
        # note rendered), so this is correct for every company.
        row = conn.execute(
            "SELECT value FROM company_info WHERE key = 'pnl_year_groups'"
        ).fetchone()
        merged_exercise_years = None
        if row and row["value"]:
            multi = [
                sorted(int(y) for y in group)
                for group in json.loads(row["value"])
                if len(group) > 1
            ]
            if multi:
                merged_exercise_years = min(multi, key=lambda g: g[0])
        ctx["merged_exercise_years"] = merged_exercise_years
        return templates.TemplateResponse(request, "explications.html", context=ctx)
    finally:
        conn.close()


@router.get("/export", response_class=HTMLResponse)
def dashboard_export(request: Request):
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "export")
        if ctx["sole_proprietor"]:
            return templates.TemplateResponse(request, "export.html", context=ctx)

        from komptine.bnb import (
            _get_sections_for_schema,
            bnb_identification_status,
            compute_annual_accounts,
            filing_section_status,
            load_all_filing_data,
            load_filing_data,
        )

        year = ctx["year"]
        schema = request.query_params.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"
        legal_form = _legal_form(conn)

        ctx["schema"] = schema
        ctx["legal_form"] = legal_form
        ctx["display_map"] = {k: d for k, d, _, _, _ in _get_sections_for_schema(schema)}
        # The annual accounts are not computed for another closing date yet: the tab says
        # so, and the page keeps its other exports.
        if isinstance(year, int) and ctx["other_closing"] is None:
            from komptine.biztax import exercise_for_year

            fy_start_r = _parse_fy_start(conn, request, year)
            if fy_start_r is None and exercise_for_year(conn, year)[-1] != year:
                end_year = exercise_for_year(conn, year)[-1]
                return RedirectResponse(
                    f"/dashboard/export?year={end_year}&schema={schema}", status_code=303
                )
            aa = compute_annual_accounts(
                conn,
                year,
                schema=schema,
                legal_form=legal_form,
                fy_start=fy_start_r,
            )
            ctx["bs_passiva"] = aa["sections"].get("3.2", {})
            ctx["debts_section"] = aa["sections"].get("debts", {})
            # The readiness check reads the SAME passiva the deposit prints
            # (debt-maturity gate) instead of recomputing it.
            ctx["bnb_readiness"] = bnb_identification_status(
                conn,
                year,
                schema=schema,
                legal_form=legal_form,
                fy_start=fy_start_r,
                passiva=ctx["bs_passiva"],
                legacy_apport=aa["legacy_apport"],
            )
            ctx["debt_maturity"] = aa["debt_maturity"]
            ctx["bnb_filed"] = aa["bnb_filed"]
            ctx["accounts_warnings"] = aa["warnings"]
            ctx["filing_sections"] = filing_section_status(conn, year, schema=schema)
            ctx["filing_data"] = load_all_filing_data(conn, year)
            ctx["prior_override"] = load_filing_data(conn, year, "prior_override")
            # The identity forms show what the year uses — its own section or the
            # one it inherits — so that saving them keeps it.
            from komptine.bnb_identity import carried_identification, directors

            ctx["identification"] = carried_identification(conn, year)
            ctx["directors"] = directors(conn, year)
        else:
            ctx["bnb_readiness"] = None
            ctx["debt_maturity"] = None
            ctx["bnb_filed"] = False
            ctx["filing_sections"] = []
            ctx["filing_data"] = {}
            ctx["prior_override"] = None
            ctx["bs_passiva"] = {}
            ctx["debts_section"] = {}
            ctx["identification"] = {}
            ctx["directors"] = []
            ctx["accounts_warnings"] = []

        from komptine.bnb import LEGAL_FORMS
        from komptine.company import enterprise_number_of, load_company

        settings = load_company(conn)
        ctx["company_identity"] = {
            "name": settings["name"],
            "enterprise_number": enterprise_number_of(settings),
        }
        ctx["legal_forms"] = [form for form in LEGAL_FORMS if form.model == legal_form]
        ctx["legal_form_names"] = {form.code: f"{form.fr} / {form.nl}" for form in LEGAL_FORMS}
        ctx["director_functions"] = [
            ("bestuurder", "Bestuurder", "Administrateur"),
            ("gedelegeerd_bestuurder", "Gedelegeerd bestuurder", "Administrateur délégué"),
            ("voorzitter", "Voorzitter", "Président"),
            ("zaakvoerder", "Zaakvoerder", "Gérant"),
        ]

        return templates.TemplateResponse(request, "export.html", context=ctx)
    finally:
        conn.close()


@router.post("/export/filing/{section}", response_class=RedirectResponse)
async def dashboard_save_filing_section(request: Request, section: str):
    """Save manual filing section data from the export page form, audited."""
    repeater_fields: dict[str, tuple[str, list[str]]] = {
        "2.1": (
            "directors",
            [
                "dir_first_name",
                "dir_last_name",
                "dir_function",
                "dir_start",
                "dir_end",
                "dir_street",
                "dir_street_number",
                "dir_postal_code",
                "dir_city",
                "dir_country",
            ],
        ),
        "7.1": (
            "participations",
            [
                "part_name",
                "part_enterprise_nr",
                "part_pct",
                "part_equity",
                "part_result",
                "part_book_value",
            ],
        ),
        "7.2": (
            "unlimited_liability",
            ["ul_name", "ul_legal_form", "ul_address", "ul_enterprise_nr", "ul_code"],
        ),
    }

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        schema = form.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"

        if section in ("identification", "2.1"):
            # The identity has audited, validated writers (the CLI's): the legal form
            # on the shared list and the company's model, the dates, a filed year
            # that inherits the section; a value left as recorded stays as recorded.
            from komptine.auth import require_authenticated_user
            from komptine.bnb_identity import (
                IDENTIFICATION_FIELDS,
                replace_identification,
                set_directors,
            )
            from komptine.exceptions import KomptineError

            username = require_authenticated_user(request)
            try:
                if section == "identification":
                    fields = {field: str(form.get(field, "")) for field in IDENTIFICATION_FIELDS}
                    replace_identification(conn, year, fields, username=username)
                else:
                    _list_key, field_names = repeater_fields["2.1"]
                    lists = {f: form.getlist(f) for f in field_names}
                    count = max((len(v) for v in lists.values()), default=0)
                    rows = [
                        {
                            f.split("_", 1)[1]: (lists[f][i] if i < len(lists[f]) else "")
                            for f in field_names
                        }
                        for i in range(count)
                    ]
                    # A row with nothing but the form's default country is no director.
                    set_directors(
                        conn,
                        year,
                        [row for row in rows if any(v for k, v in row.items() if k != "country")],
                        sans_objet=form.get("sans_objet") == "on",
                        username=username,
                    )
            except KomptineError as exc:
                return PlainTextResponse(str(exc), status_code=400)
            conn.commit()
            return RedirectResponse(
                f"/dashboard/export?year={year}&schema={schema}", status_code=303
            )

        if form.get("sans_objet") == "on":
            data: dict = {"sans_objet": True}
        elif section in repeater_fields:
            list_key, field_names = repeater_fields[section]
            short_keys = [f.split("_", 1)[1] for f in field_names]
            lists = {f: form.getlist(f) for f in field_names}
            count = max((len(v) for v in lists.values()), default=0)
            rows = []
            for i in range(count):
                row = {}
                for f, short in zip(field_names, short_keys, strict=True):
                    val = lists[f][i] if i < len(lists[f]) else ""
                    if val:
                        row[short] = val
                if row:
                    rows.append(row)
            data = {list_key: rows}
        else:
            data = {k: v for k, v in form.items() if k not in ("year", "sans_objet", "schema")}
            if section == "social" and "joint_committees" in data:
                from komptine.bnb import parse_joint_committees

                try:
                    parse_joint_committees(data["joint_committees"])
                except ValueError as exc:
                    return PlainTextResponse(str(exc), status_code=400)

        from komptine.auth import require_authenticated_user
        from komptine.bnb_identity import record_section
        from komptine.exceptions import KomptineError

        try:
            record_section(conn, year, section, data, username=require_authenticated_user(request))
        except KomptineError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        conn.commit()
        return RedirectResponse(
            f"/dashboard/export?year={year}&schema={schema}",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/export/debt-maturity", response_class=RedirectResponse)
async def dashboard_save_debt_maturity(request: Request):
    """Record the year-end debt-maturity reassessment.

    A recorded human answer with a mandatory basis, checked against the books
    before it is stored (1–5 + > 5 years = rubric 17; within the year = rubric
    42). Superuser + user only; audited by the writer.
    """
    from komptine.auth import require_authenticated_user
    from komptine.bnb import save_debt_maturity

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        try:
            save_debt_maturity(
                conn,
                year,
                within_one_year=form.get("within_one_year", "0") or "0",
                one_to_five_years=form.get("one_to_five_years", "0") or "0",
                over_five_years=form.get("over_five_years", "0") or "0",
                current_accounts_reassessed=form.get("current_accounts_reassessed") == "on",
                basis=form.get("basis", ""),
                username=username,
            )
        except ValueError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        conn.commit()
        schema = form.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"
        return RedirectResponse(
            f"/dashboard/export?year={year}&schema={schema}",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/export/debt-maturity/clear", response_class=RedirectResponse)
async def dashboard_clear_debt_maturity(request: Request):
    """Drop the recorded debt-maturity decision (mandatory reason, audited)."""
    from komptine.auth import require_authenticated_user
    from komptine.bnb import clear_debt_maturity
    from komptine.exceptions import KomptineError

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        try:
            clear_debt_maturity(conn, year, username=username, reason=form.get("reason", ""))
        except (ValueError, KomptineError) as exc:
            return PlainTextResponse(str(exc), status_code=400)
        conn.commit()
        schema = form.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"
        return RedirectResponse(
            f"/dashboard/export?year={year}&schema={schema}",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/export/prior-xbrl", response_class=RedirectResponse)
async def dashboard_import_prior_xbrl(request: Request):
    """Import last year's filed XBRL as the year's comparatives (N-1 columns only).

    Through ``bnb_import.import_prior_comparatives``: the file must be this
    company's (enterprise number, model) filing of the year before, its balance
    sheet read whole; audited with the signed-in user; 400 + the reason otherwise.
    """
    import tempfile

    from komptine.auth import require_authenticated_user
    from komptine.bnb_import import import_prior_comparatives
    from komptine.exceptions import KomptineError

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        username = require_authenticated_user(request)
        xbrl_file = form["xbrl_file"]
        content = await xbrl_file.read()
        name = Path(xbrl_file.filename or "").name or "prior-year.xbrl"
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder) / name
            tmp.write_bytes(content)
            try:
                import_prior_comparatives(conn, tmp, year=year, source_name=name, username=username)
            except KomptineError as exc:
                return PlainTextResponse(str(exc), status_code=400)
        conn.commit()
        schema = form.get("schema", "micro")
        return RedirectResponse(
            f"/dashboard/export?year={year}&schema={schema}",
            status_code=303,
        )
    finally:
        conn.close()


@router.post("/export/prior-xbrl/clear", response_class=RedirectResponse)
async def dashboard_clear_prior_xbrl(request: Request):
    """Remove the year's comparatives (audited; refused on a BNB-filed year)."""
    from komptine.auth import require_authenticated_user
    from komptine.bnb_import import clear_prior_override
    from komptine.exceptions import KomptineError

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        form = await request.form()
        year = int(form["year"])
        try:
            clear_prior_override(conn, year, username=require_authenticated_user(request))
        except KomptineError as exc:
            return PlainTextResponse(str(exc), status_code=400)
        conn.commit()
        schema = form.get("schema", "micro")
        return RedirectResponse(
            f"/dashboard/export?year={year}&schema={schema}",
            status_code=303,
        )
    finally:
        conn.close()


@router.get("/export/annual-accounts.xbrl")
def dashboard_export_xbrl(request: Request):
    """Download the XBRL instance document."""

    from komptine.bnb import compute_annual_accounts, write_xbrl
    from komptine.exceptions import ValidationError

    _require_accounting_user(request)
    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "export")
        year = ctx["year"]
        if not isinstance(year, int):
            return HTMLResponse(
                html.escape(_t(request, "Select a specific year first.")), status_code=400
            )

        schema = request.query_params.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"
        legal_form = _legal_form(conn)

        # Validated, never raw-pasted: f"{fy_start}-01-01" on a full date
        # yields "2018-10-01-01-01", which TEXT-compares just past the real
        # date and silently shifts the exported filing period.
        # No override → compute_annual_accounts derives the exercise window
        # itself (default_fy_start); a stub year redirects to the end year.
        fy_start = _parse_fy_start(conn, request, year)
        try:
            data = compute_annual_accounts(
                conn,
                year,
                schema=schema,
                legal_form=legal_form,
                fy_start=fy_start,
            )
        except ValueError:
            from komptine.biztax import exercise_for_year

            end_year = exercise_for_year(conn, year)[-1]
            return RedirectResponse(
                f"/dashboard/export/annual-accounts.xbrl?year={end_year}&schema={schema}"
                f"&lang={request.query_params.get('lang', 'nl')}",
                status_code=303,
            )

        enterprise_number = data["entity"]["enterprise_number"]
        ent_num = enterprise_number.replace(".", "")

        lang = request.query_params.get("lang", "nl")
        if lang not in ("nl", "fr"):
            lang = "nl"

        tmp = export_file(".xbrl")
        try:
            write_xbrl(
                data,
                tmp,
                enterprise_number,
                language=lang,
                schema=schema,
                legal_form=legal_form,
            )
        except ValidationError as exc:
            return PlainTextResponse(str(exc), status_code=409)

        return export_response(
            tmp,
            media_type="application/xml",
            filename=f"{year}-{ent_num}-data.xbrl",
        )
    finally:
        conn.close()


@router.get("/export/annual-accounts.html")
def dashboard_export_ixbrl(request: Request):
    """Download the iXBRL (Inline XBRL) document — human-readable HTML."""

    from komptine.bnb import compute_annual_accounts, write_ixbrl
    from komptine.exceptions import ValidationError

    conn = _conn(request)
    try:
        _require_corporate(request, conn)
        ctx = _base_context(conn, request, "export")
        year = ctx["year"]
        if not isinstance(year, int):
            return HTMLResponse(
                html.escape(_t(request, "Select a specific year first.")), status_code=400
            )

        schema = request.query_params.get("schema", "micro")
        if schema not in ("micro", "abridged"):
            schema = "micro"
        legal_form = _legal_form(conn)

        # Validated, never raw-pasted: f"{fy_start}-01-01" on a full date
        # yields "2018-10-01-01-01", which TEXT-compares just past the real
        # date and silently shifts the exported filing period.
        # No override → compute_annual_accounts derives the exercise window
        # itself (default_fy_start); a stub year redirects to the end year.
        fy_start = _parse_fy_start(conn, request, year)
        try:
            data = compute_annual_accounts(
                conn,
                year,
                schema=schema,
                legal_form=legal_form,
                fy_start=fy_start,
            )
        except ValueError:
            from komptine.biztax import exercise_for_year

            end_year = exercise_for_year(conn, year)[-1]
            return RedirectResponse(
                f"/dashboard/export/annual-accounts.html?year={end_year}&schema={schema}"
                f"&lang={request.query_params.get('lang', 'nl')}",
                status_code=303,
            )

        enterprise_number = data["entity"]["enterprise_number"]
        ent_num = enterprise_number.replace(".", "")

        lang = request.query_params.get("lang", "nl")
        if lang not in ("nl", "fr"):
            lang = "nl"

        tmp = export_file(".html")
        try:
            write_ixbrl(
                data,
                tmp,
                enterprise_number,
                language=lang,
                schema=schema,
                legal_form=legal_form,
            )
        except ValidationError as exc:
            return PlainTextResponse(str(exc), status_code=409)

        return export_response(
            tmp,
            media_type="text/html",
            filename=f"{year}-{ent_num}-annual-accounts.html",
        )
    finally:
        conn.close()


@router.get("/feedback", response_class=HTMLResponse)
def dashboard_feedback(request: Request):
    conn = _conn(request)
    try:
        ctx = _base_context(conn, request, "feedback")
        return templates.TemplateResponse(request, "feedback.html", context=ctx)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Account (self-service): password change + active-sessions panel
#
# Superuser + user only (see auth.py _NORMAL_USER_PREFIXES); the fiscaliste's
# account is administered via the CLI. Each user sees and revokes only their OWN sessions.
# ---------------------------------------------------------------------------

# Rate limit for password-change attempts (mirrors the login limiter in
# api.py): 5 wrong current-passwords per rolling 15 minutes, keyed by user.
_pw_change_attempts: dict[str, list[float]] = {}
_PW_RATE_MAX = 5
_PW_RATE_WINDOW = 15 * 60


def _pw_rate_limited(username: str) -> bool:
    now = time.time()
    attempts = [t for t in _pw_change_attempts.get(username, []) if now - t < _PW_RATE_WINDOW]
    _pw_change_attempts[username] = attempts
    return len(attempts) >= _PW_RATE_MAX


def _summarize_user_agent(ua: str | None) -> str:
    """Compress a User-Agent header into 'Browser · OS' for the sessions table."""
    if not ua:
        return "—"
    browser = None
    for name, marker in (
        ("Edge", "Edg/"),
        ("Opera", "OPR/"),
        ("Chrome", "Chrome/"),
        ("Firefox", "Firefox/"),
        ("Safari", "Safari/"),
    ):
        if marker in ua:
            browser = name
            break
    os_name = None
    for name, marker in (
        ("iOS", "iPhone"),
        ("iPadOS", "iPad"),
        ("Android", "Android"),
        ("Windows", "Windows"),
        ("macOS", "Mac OS X"),
        ("Linux", "Linux"),
    ):
        if marker in ua:
            os_name = name
            break
    if browser is None:
        return ua[:40]  # curl/httpx/scripts: show the raw prefix
    return f"{browser} · {os_name}" if os_name else browser


def _account_redirect(*, msg: str | None = None, error: str | None = None) -> RedirectResponse:
    from urllib.parse import quote

    if error is not None:
        return RedirectResponse(f"/dashboard/account?error={quote(error)}", status_code=303)
    return RedirectResponse(f"/dashboard/account?msg={quote(msg or '')}", status_code=303)


@router.get("/account", response_class=HTMLResponse)
def dashboard_account(request: Request):
    from komptine.auth import (
        auth_enabled,
        get_session_id,
        list_sessions,
        require_authenticated_user,
    )

    conn = _conn(request)
    try:
        username = require_authenticated_user(request)
        ctx = _base_context(conn, request, "account")
        token = request.cookies.get(session_cookie())
        current_sid = get_session_id(conn, token) if token else None
        sessions = list_sessions(conn, username) if auth_enabled() else []
        for s in sessions:
            s["device"] = _summarize_user_agent(s["user_agent"])
        ctx.update(
            {
                "sessions": sessions,
                "current_session_id": current_sid,
                "msg": request.query_params.get("msg"),
                "error": request.query_params.get("error"),
                "auth_disabled": not auth_enabled(),
            }
        )
        return templates.TemplateResponse(request, "account.html", context=ctx)
    finally:
        conn.close()


@router.post("/account/change-password")
async def dashboard_account_change_password(request: Request):
    from komptine.auth import (
        auth_enabled,
        authenticate_user,
        get_session_id,
        require_authenticated_user,
        revoke_all_sessions,
        set_password,
    )

    if not auth_enabled():
        return _account_redirect(
            error=_t(request, "Authentication is disabled — manage accounts via the CLI.")
        )

    username = require_authenticated_user(request)
    form = await request.form()
    current = str(form.get("current_password") or "")
    new = str(form.get("new_password") or "")
    confirm = str(form.get("confirm_password") or "")

    if len(new) < 12:
        return _account_redirect(
            error=_t(request, "The new password must be at least 12 characters.")
        )
    if new != confirm:
        return _account_redirect(
            error=_t(request, "The confirmation does not match the new password.")
        )
    if new == current:
        return _account_redirect(
            error=_t(request, "The new password must differ from the current one.")
        )
    if _pw_rate_limited(username):
        return _account_redirect(error=_t(request, "Too many attempts. Try again later."))
    if not authenticate_user(username, current):
        _pw_change_attempts.setdefault(username, []).append(time.time())
        return _account_redirect(error=_t(request, "Current password is incorrect."))

    conn = _conn(request)
    try:
        set_password(username, new)
        # A password change must cut off anyone holding the old credential:
        # revoke every other session, sparing only the one making the change.
        token = request.cookies.get(session_cookie())
        current_sid = get_session_id(conn, token) if token else None
        revoked = revoke_all_sessions(conn, username, except_id=current_sid)
    finally:
        conn.close()
    msg = (
        _t(request, "Password changed. {n} other session(s) signed out.", n=revoked)
        if revoked
        else _t(request, "Password changed.")
    )
    return _account_redirect(msg=msg)


@router.post("/account/sessions/{session_id}/revoke")
async def dashboard_account_revoke_session(request: Request, session_id: int):
    from komptine.auth import get_session_id, require_authenticated_user, revoke_session

    username = require_authenticated_user(request)
    conn = _conn(request)
    try:
        token = request.cookies.get(session_cookie())
        current_sid = get_session_id(conn, token) if token else None
        try:
            # username= enforces ownership: a user can only revoke their own.
            revoke_session(conn, session_id, username=username)
        except ValueError:
            return _account_redirect(error=_t(request, "Session not found."))
    finally:
        conn.close()
    if current_sid == session_id:
        # The user revoked the session they are on — sign them out cleanly.
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(session_cookie())
        return response
    return _account_redirect(msg=_t(request, "Session revoked."))


@router.post("/account/sessions/revoke-others")
async def dashboard_account_revoke_others(request: Request):
    from komptine.auth import get_session_id, require_authenticated_user, revoke_all_sessions

    username = require_authenticated_user(request)
    conn = _conn(request)
    try:
        token = request.cookies.get(session_cookie())
        current_sid = get_session_id(conn, token) if token else None
        revoked = revoke_all_sessions(conn, username, except_id=current_sid)
    finally:
        conn.close()
    return _account_redirect(msg=_t(request, "{n} session(s) signed out.", n=revoked))
