"""VAT return computation, submission import, and reconciliation."""

from __future__ import annotations

import csv
import datetime
import getpass
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from komptine.accounts import SOLE_PROPRIETOR_ACCOUNT
from komptine.db import Connection, IntegrityError, OperationalError, sql_money_sum
from komptine.exceptions import KomptineError, ValidationError
from komptine.i18n import M_

logger = logging.getLogger("komptine.vat")

# Belgian VAT grids
OUTPUT_GRIDS = ("01", "02", "03", "45", "46", "47", "54", "55", "56")
INPUT_GRIDS = ("81", "82", "83", "86", "87", "88", "59")
BALANCE_GRIDS = ("71",)
ALL_GRIDS = OUTPUT_GRIDS + INPUT_GRIDS + BALANCE_GRIDS


def _normalize_grid_keys(raw: dict[str, str]) -> dict[str, str]:
    """Zero-pad single-digit grid codes so '3' becomes '03', etc."""
    return {k.zfill(2): v for k, v in raw.items()}


def parse_submission_grids(grid_data: str | None) -> dict:
    """Parsed ``vat_submissions.grid_data``; ``{}`` when absent, empty or malformed."""
    try:
        grids = json.loads(grid_data or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return grids if isinstance(grids, dict) else {}


def submission_is_filed(grid_data: str | None, *, submission_date: str | None) -> bool:
    """THE single "was this return actually filed?" predicate.

    The *explicitly-not-filed* marker is the row that carries
    **neither** an accusé date **nor** a grid: ``submission_date`` empty and
    ``grid_data`` parsing to no grids (``''``/``'{}'``).  A quarter with **no
    row at all** is likewise not filed: the table is kept complete, every
    quarter carrying either an accusé or the marker.  Every other row is a
    filed return.  A dated row without grids is a filed **nil return** —
    ``import_submissions_csv`` drops blank grids and dates the row, so a
    blank return is stored as a dated ``'{}'`` —
    and a row with grids but
    no date is filed, only its timeliness unknown (the timebar A/B split counts
    it in time).  Every reader of ``vat_submissions`` decides here, so no two
    screens can disagree.
    """
    return bool(parse_submission_grids(grid_data)) or bool((submission_date or "").strip())


# VAT rate to output grid mapping (sales)
RATE_TO_OUTPUT_GRID = {
    Decimal("0"): "46",
    Decimal("0.06"): "01",
    Decimal("0.12"): "02",
    Decimal("0.21"): "03",
}


@dataclass(frozen=True)
class VatReturn:
    """Computed VAT return with grid values."""

    year: int
    period: int
    period_type: str
    grids: dict[str, Decimal]


@dataclass(frozen=True)
class VatReconciliation:
    """Grid-by-grid comparison of computed vs filed values."""

    year: int
    period: int
    period_type: str
    computed: dict[str, Decimal]
    filed: dict[str, Decimal]
    deltas: dict[str, Decimal]
    has_significant_deltas: bool


def _filing_mode(conn: Connection, _cache: dict | None):
    """The company's VAT filing mode (``komptine.vat_filing``), read once per cache."""
    from komptine.vat_filing import filing_mode

    if _cache is None:
        return filing_mode(conn)
    if "vat_filing_mode" not in _cache:
        _cache["vat_filing_mode"] = filing_mode(conn)
    return _cache["vat_filing_mode"]


# The years a VAT period may name. Belgian VAT applies from 1 January 1971 (Code de la
# TVA, loi du 3 juillet 1969); five years ahead leaves room for a return prepared over a
# deduction's time-bar (art. 4 AR n° 3) without letting a request name a year that makes
# the quarter loops below run for ever (a lecteur token reaches them).
VAT_FIRST_YEAR = 1971
VAT_YEARS_AHEAD = 5
_PERIODS_PER_YEAR = {"quarter": 4, "month": 12}


def check_vat_period(
    year: int, period: int, period_type: str, *, today: datetime.date | None = None
) -> None:
    """Raise ValidationError unless ``year``-``period`` is a VAT period komptine can compute.

    The single check every period read and every loop over quarters goes through.
    ``today`` (default: the current date) sets the last year accepted.
    """
    if period_type not in _PERIODS_PER_YEAR:
        raise ValidationError(f"period_type {period_type!r}: 'quarter' or 'month'")
    last = _PERIODS_PER_YEAR[period_type]
    if not 1 <= period <= last:
        raise ValidationError(f"period {period}: a {period_type} from 1 to {last}")
    check_vat_year(year, today=today)


def check_vat_year(year: int, *, today: datetime.date | None = None) -> None:
    """Raise ValidationError unless ``year`` lies between 1971 and five years from now."""
    latest = (today or datetime.date.today()).year + VAT_YEARS_AHEAD
    if not VAT_FIRST_YEAR <= year <= latest:
        raise ValidationError(f"year {year}: a VAT year from {VAT_FIRST_YEAR} to {latest}")


def _quarter_dates(year: int, quarter: int) -> tuple[str, str]:
    """Return (start_date, end_date) for a calendar quarter."""
    start_md = {1: "01-01", 2: "04-01", 3: "07-01", 4: "10-01"}[quarter]
    end_md = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
    return f"{year}-{start_md}", f"{year}-{end_md}"


def _get_period_dates(
    year: int,
    period: int,
    period_type: str,
) -> tuple[str, str]:
    """Compute start and end dates for a fiscal period from calendar math."""
    if period_type == "quarter":
        return _quarter_dates(year, period)
    import calendar

    last_day = calendar.monthrange(year, period)[1]
    return f"{year}-{period:02d}-01", f"{year}-{period:02d}-{last_day:02d}"


def compute_vat_return(
    conn: Connection,
    year: int,
    period: int,
    period_type: str = "quarter",
    *,
    _cache: dict | None = None,
    _for_year_close: bool = False,
) -> VatReturn:
    """Compute Belgian VAT return grids for a given period.

    ``_cache`` (a plain dict) is threaded by callers computing several periods
    in a row so the period-independent deductibility map is resolved once.
    ``_for_year_close`` refuses to freeze unresolved duplicate sales in a new
    snapshot. Recomputing a prior snapshot for an integrity check stays possible.
    """
    check_vat_period(year, period, period_type)
    logger.info("compute_vat_return: year=%d period=%d type=%s", year, period, period_type)
    # A company whose returns komptine prepares: from its start quarter on, the return
    # is the one komptine prepares on the invoice basis, or the one filed (komptine.vat_filing).
    # Everything below is untouched for every other company and period.
    mode = _filing_mode(conn, _cache)
    if mode is not None and mode.covers(year, period, period_type):
        from komptine.vat_filing import prepared_grids

        return VatReturn(
            year=year,
            period=period,
            period_type=period_type,
            grids=prepared_grids(
                conn,
                year,
                period,
                for_year_close=_for_year_close,
                legacy_credit_notes=year in _legacy_credit_years(conn, _cache),
            ),
        )
    start_date, end_date = _get_period_dates(year, period, period_type)

    grids: dict[str, Decimal] = {g: Decimal("0") for g in ALL_GRIDS}

    # Exclude payroll entity bank TXs: their VAT is handled via the wage
    # breakdown OD entry, not through the allocation chain.
    from komptine.journal import _payroll_entity_id

    payroll_eid = _payroll_entity_id(conn)
    payroll_filter = ""
    payroll_params: list = []
    if payroll_eid is not None:
        payroll_filter = (
            "AND a.bank_transaction_id NOT IN "
            "(SELECT id FROM bank_transactions WHERE entity_id = ?) "
        )
        payroll_params = [payroll_eid]

    # Get all document VAT lines for the period via allocations → journal entries,
    # including implied VAT links and entry_document_links (OD entries).
    rows = conn.execute(
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, d.document_date AS recognition_date, "
        "je.id AS je_id, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        # Accrual basis: a directly-allocated document's VAT is recognised in
        # the period of its own document_date (invoice date), not the bank
        # payment date. The implied-VAT branch below intentionally keeps
        # je.entry_date — see its comment.
        "WHERE d.document_date >= ? AND d.document_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, je.entry_date AS recognition_date, "
        "je.id AS je_id, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.source_bank_transaction_id = a.bank_transaction_id "
        "JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        # Implied VAT stays on je.entry_date: the target transaction has no
        # invoice of its own, so its VAT is recognised in the target's payment
        # period (the source document's date would be wrong — see design/vat.md).
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, edl.vat_date AS recognition_date, "
        "je.id AS je_id, "
        "edl.allocated_amount, d.amount_incl_vat, NULL AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN entry_document_links edl ON edl.document_id = d.id "
        "JOIN journal_entries je ON je.id = edl.entry_id "
        "WHERE edl.vat_date >= ? AND edl.vat_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0",
        (
            start_date,
            end_date,
            *payroll_params,
            start_date,
            end_date,
            *payroll_params,
            start_date,
            end_date,
        ),
    ).fetchall()

    # Deductibility-scaled reverse-charge bases. Grids 55/56 (tax due) always
    # carry the full 21%, but grid 59 may only deduct the deductible fraction
    # (per-account DNA cap / override) of the self-assessed VAT.
    rc_deductible_base_55 = Decimal("0")  # grids 86 + 88 (intra-EU)
    rc_deductible_base_56 = Decimal("0")  # grid 87 (co-contractor / other)

    # Deductibility follows the company's effective-dated VAT regime (0% during
    # exempt/franchise or non-VAT-registered periods) and, when deductible, the
    # account each document was booked to — per line for a split entry.
    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn, policy=policy)
    rates = (
        {}
        if policy.never_deductible
        else document_deductibility_rates(conn, overrides, _cache=_cache)
    )
    mixed_credit_rates, mixed_charge_rates = (
        ({}, {})
        if policy.never_deductible
        else _mixed_credit_deductibility_rates(
            conn, rows, "je_id", overrides, year=year, _cache=_cache
        )
    )
    # A year deposited before the line rules took effect keeps the earlier ones.
    new_rules = year not in vat_line_rules_legacy_years(conn, _cache=_cache)

    seen = set()
    for row in rows:
        # Dedup by journal entry + document + VAT line, so implied entries (which
        # reference the same source document) are counted separately, and two
        # identical lines of one document are two lines.
        key = _vat_line_key(row["je_id"], row, new_rules=new_rules)
        if key in seen:
            continue
        seen.add(key)

        rate = Decimal(row["vat_rate"])
        # Scale native-currency document amounts to the EUR that settled on the
        # bank account (folds in FX + paid fraction). See _fx_eur_proportion.
        proportion = _fx_eur_proportion(
            row["allocated_amount"],
            row["amount_incl_vat"],
            row["bank_currency"],
            conn=conn,
            rate_date=row["document_date"],
            context=f"doc={row['document_id']} je={row['je_id']}",
        )
        base = (Decimal(row["base_amount"]) * proportion).quantize(Decimal("0.01"))
        vat_amt = (Decimal(row["vat_amount"]) * proportion).quantize(Decimal("0.01"))
        grid_code = row["vat_grid_code"]
        doc_type = row["document_type"]

        is_purchase = doc_type in ("purchase_invoice", "credit_note_purchase_reversal", "tax_govt")
        is_sale = doc_type in ("sale_invoice", "credit_note_sale_reversal")
        is_credit = doc_type in ("credit_note_purchase_reversal", "credit_note_sale_reversal")
        sign = Decimal("-1") if is_credit else Decimal("1")

        if not policy.deductible_on(row["recognition_date"]):
            deductibility = Decimal("0")
        else:
            pair = (row["je_id"], row["document_id"])
            if is_credit and (base < 0 or vat_amt < 0) and pair in mixed_charge_rates:
                deductibility = mixed_charge_rates[pair]
            elif is_credit and not (base < 0 or vat_amt < 0) and pair in mixed_credit_rates:
                deductibility = mixed_credit_rates[pair]
            else:
                deductibility = rates.get(pair, Decimal("1"))

        if is_purchase and grid_code in ("81", "82", "83"):
            grids[grid_code] += base * sign
            deductible_vat = (vat_amt * deductibility).quantize(Decimal("0.01"))
            grids["59"] += deductible_vat * sign
        elif is_purchase and grid_code in ("86", "87", "88"):
            grids[grid_code] += base * sign
            if grid_code == "87":
                rc_deductible_base_56 += base * sign * deductibility
            else:
                rc_deductible_base_55 += base * sign * deductibility
        elif is_sale and (grid_code not in NON_VAT_GRIDS or not new_rules):
            if grid_code in ("01", "02", "03", "45", "46", "47"):
                output_grid = grid_code
            else:
                output_grid = RATE_TO_OUTPUT_GRID.get(rate)
            if output_grid:
                grids[output_grid] += base * sign
            grids["54"] += vat_amt * sign

    # Wage redistribution management-fee VAT: taken from the payroll
    # synthesis and recognized in the period of the
    # redistribution OD entry. The payroll entity's own documents are excluded
    # from the return above (payroll_filter), so this is the sole, authoritative
    # source of that input VAT. Management fees are fully deductible, so the
    # stored vat_amount goes straight to grid 59.
    for wrow in conn.execute(
        "SELECT wrv.vat_grid_code, wrv.base_amount, wrv.vat_amount, je.entry_date "
        "FROM wage_redistribution_vat wrv "
        "JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id "
        "JOIN journal_entries je ON je.id = wr.entry_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ?",
        (start_date, end_date),
    ).fetchall():
        grids[wrow["vat_grid_code"]] += Decimal(wrow["base_amount"])
        if policy.deductible_on(wrow["entry_date"]):
            grids["59"] += Decimal(wrow["vat_amount"])

    # NOTE: standalone 411/451 entries (VAT payments/refunds to the state) are
    # intentionally excluded — they settle balance sheet liabilities, not return
    # grids. Non-document VAT corrections (e.g. regularizations) need a
    # dedicated mechanism that can distinguish corrections from ordinary payments.

    _finalize_derived_grids(grids, rc_deductible_base_55, rc_deductible_base_56)

    return VatReturn(year=year, period=period, period_type=period_type, grids=grids)


def _accumulate_vat_grids(
    grids: dict[str, Decimal],
    rows: list,
    conn: Connection | None = None,
    rates: dict[tuple[int, str], Decimal] | None = None,
    *,
    new_rules: bool = True,
    company_deductible: bool = True,
    mixed_credit_rates: dict[tuple[int, str], Decimal] | None = None,
    mixed_charge_rates: dict[tuple[int, str], Decimal] | None = None,
) -> tuple[Decimal, Decimal]:
    """Apply VAT grid logic to rows and accumulate into grids dict.

    Rows must include allocated_amount, amount_incl_vat, bank_currency and
    document_date for FX/proportion scaling to EUR (see _fx_eur_proportion).
    ``conn`` enables the FX lookup for non-EUR bank accounts. ``rates`` is the
    per-``(je_id, document_id)`` deductibility from
    ``document_deductibility_rates``; an absent pair is fully deductible.

    Returns ``(rc_deductible_base_55, rc_deductible_base_56)`` — the
    deductibility-scaled reverse-charge bases for grids 86+88 and grid 87
    respectively. Callers must sum these across calls and pass the totals to
    ``_finalize_derived_grids`` so grid 59 deducts only the deductible
    fraction of the self-assessed VAT. ``new_rules`` is False for a period of a
    year deposited before the line rules took effect (:func:`vat_line_rules_legacy_years`).
    """
    rates = rates or {}
    rc_deductible_base_55 = Decimal("0")
    rc_deductible_base_56 = Decimal("0")
    for row in rows:
        rate = Decimal(row["vat_rate"])
        proportion = _fx_eur_proportion(
            row["allocated_amount"],
            row["amount_incl_vat"],
            row["bank_currency"],
            conn=conn,
            rate_date=row["document_date"],
            context=f"doc={row['document_id']} je={row['je_id']}",
        )
        base = (Decimal(row["base_amount"]) * proportion).quantize(Decimal("0.01"))
        vat_amt = (Decimal(row["vat_amount"]) * proportion).quantize(Decimal("0.01"))
        grid_code = row["vat_grid_code"]
        doc_type = row["document_type"]

        is_purchase = doc_type in (
            "purchase_invoice",
            "credit_note_purchase_reversal",
            "tax_govt",
        )
        is_sale = doc_type in ("sale_invoice", "credit_note_sale_reversal")
        is_credit = doc_type in (
            "credit_note_purchase_reversal",
            "credit_note_sale_reversal",
        )
        sign = Decimal("-1") if is_credit else Decimal("1")

        if not company_deductible:
            deductibility = Decimal("0")
        else:
            pair = (row["je_id"], row["document_id"])
            if (
                is_credit
                and (base < 0 or vat_amt < 0)
                and mixed_charge_rates
                and pair in mixed_charge_rates
            ):
                deductibility = mixed_charge_rates[pair]
            elif (
                is_credit
                and not (base < 0 or vat_amt < 0)
                and mixed_credit_rates
                and pair in mixed_credit_rates
            ):
                deductibility = mixed_credit_rates[pair]
            else:
                deductibility = rates.get(pair, Decimal("1"))

        if is_purchase and grid_code in ("81", "82", "83"):
            grids[grid_code] += base * sign
            deductible_vat = (vat_amt * deductibility).quantize(Decimal("0.01"))
            grids["59"] += deductible_vat * sign
        elif is_purchase and grid_code in ("86", "87", "88"):
            grids[grid_code] += base * sign
            if grid_code == "87":
                rc_deductible_base_56 += base * sign * deductibility
            else:
                rc_deductible_base_55 += base * sign * deductibility
        elif is_sale and (grid_code not in NON_VAT_GRIDS or not new_rules):
            if grid_code in ("01", "02", "03", "45", "46", "47"):
                output_grid = grid_code
            else:
                output_grid = RATE_TO_OUTPUT_GRID.get(rate)
            if output_grid:
                grids[output_grid] += base * sign
            grids["54"] += vat_amt * sign

    return rc_deductible_base_55, rc_deductible_base_56


def _finalize_derived_grids(
    grids: dict[str, Decimal],
    rc_deductible_base_55: Decimal,
    rc_deductible_base_56: Decimal,
) -> None:
    """Compute reverse-charge VAT due (55/56), its deduction, and balance (71).

    Official INTERVAT box mapping: grid 55 = VAT due on intra-EU acquisitions
    (grids 86 + 88); grid 56 = VAT due on domestic co-contractor / other
    reverse charge (grid 87). Grid 45 is the declarant's own co-contractor
    *sales* — the customer owes that VAT, so it never generates grid 55/56.

    Tax due is always the full 21% of the base; the grid-59 deduction uses the
    deductibility-scaled bases accumulated per line (identical to the tax-due
    bases when every reverse-charge line sits on a fully-deductible account,
    so the self-assessment nets to zero in grid 71).
    """
    grids["55"] = ((grids["86"] + grids["88"]) * Decimal("0.21")).quantize(Decimal("0.01"))
    grids["56"] = (grids["87"] * Decimal("0.21")).quantize(Decimal("0.01"))
    grids["59"] += (rc_deductible_base_55 * Decimal("0.21")).quantize(Decimal("0.01"))
    grids["59"] += (rc_deductible_base_56 * Decimal("0.21")).quantize(Decimal("0.01"))
    grids["71"] = grids["54"] + grids["55"] + grids["56"] - grids["59"]


@dataclass(frozen=True)
class VatBasisQuarter:
    """One quarter's cash vs accrual grid 71 (net VAT)."""

    quarter: str
    cash_71: Decimal
    accrual_71: Decimal
    delta: Decimal


@dataclass(frozen=True)
class VatBasisComparison:
    """Per-quarter and cumulative cash-basis vs accrual-basis VAT."""

    quarters: list[VatBasisQuarter]
    cash_total: Decimal
    accrual_total: Decimal
    delta: Decimal
    mismatched_count: int


def _date_to_quarter(date_str: str) -> str:
    """Convert 'YYYY-MM-DD' to 'YYYY-Q1' .. 'YYYY-Q4'."""
    y, m, _ = date_str.split("-")
    q = (int(m) - 1) // 3 + 1
    return f"{y}-Q{q}"


def compute_vat_accrual_comparison(conn: Connection) -> VatBasisComparison:
    """Compare per-quarter cash-basis vs accrual-basis VAT.

    Same set of allocated documents, but assigned to different quarters:
    cash uses je.entry_date (payment date), accrual uses d.document_date
    (invoice date). The delta reveals timing mismatches.
    """
    # All allocated document VAT lines with both dates.
    # 3-way UNION ALL: direct allocations, implied VAT, entry_document_links.
    rows = conn.execute(
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, "
        "je.id AS je_id, je.entry_date, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, "
        "je.id AS je_id, je.entry_date, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.source_bank_transaction_id = a.bank_transaction_id "
        "JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.document_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, d.document_type, d.document_date, "
        "je.id AS je_id, "
        "COALESCE(edl.vat_date, je.entry_date) AS entry_date, "
        "edl.allocated_amount, d.amount_incl_vat, NULL AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN entry_document_links edl ON edl.document_id = d.id "
        "JOIN journal_entries je ON je.id = edl.entry_id "
        "WHERE d.is_void = 0 AND d.not_invoice_or_assimilated = 0",
    ).fetchall()

    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn, policy=policy)
    # A payment may fall on the other side of a rate change from its invoice.
    # Share the allocation work between the two bases, then price each separately.
    from komptine.journal import expansion_document_shares

    shares = (
        {}
        if policy.never_deductible
        else expansion_document_shares(conn, _capped_entry_ids(conn, overrides))
    )
    credit_shares, charge_shares = (
        ({}, {}) if policy.never_deductible else _mixed_credit_shares(conn, rows, "je_id")
    )
    cash_dates = {(r["je_id"], r["document_id"]): r["entry_date"] for r in rows}
    accrual_dates = {
        (r["je_id"], r["document_id"]): r["document_date"] or r["entry_date"] for r in rows
    }
    cash_rates, cash_credits, cash_charges = (
        _weighted_vat_rates(parts, overrides, cash_dates)
        for parts in (shares, credit_shares, charge_shares)
    )
    accrual_rates, accrual_credits, accrual_charges = (
        _weighted_vat_rates(parts, overrides, accrual_dates)
        for parts in (shares, credit_shares, charge_shares)
    )
    legacy = vat_line_rules_legacy_years(conn)
    legacy_credit = _legacy_credit_years(conn)

    # Dedup (same key as compute_vat_return), by the rules of the document's year
    seen: set[tuple] = set()
    deduped: list = []
    for row in rows:
        doc_year = int((row["document_date"] or row["entry_date"])[:4])
        key = _vat_line_key(row["je_id"], row, new_rules=doc_year not in legacy)
        if key not in seen:
            seen.add(key)
            deduped.append(row)

    # Accumulate into per-quarter grids for both bases
    cash_by_q: dict[str, dict[str, Decimal]] = {}
    accrual_by_q: dict[str, dict[str, Decimal]] = {}
    # Per-quarter deductibility-scaled reverse-charge bases (55-group, 56-group)
    cash_rc: dict[str, tuple[Decimal, Decimal]] = {}
    accrual_rc: dict[str, tuple[Decimal, Decimal]] = {}
    mismatched = 0

    for row in deduped:
        cash_q = _date_to_quarter(row["entry_date"])
        doc_date = row["document_date"]
        accrual_q = _date_to_quarter(doc_date) if doc_date else cash_q

        if cash_q != accrual_q:
            mismatched += 1

        if cash_q not in cash_by_q:
            cash_by_q[cash_q] = {g: Decimal("0") for g in ALL_GRIDS}
            cash_rc[cash_q] = (Decimal("0"), Decimal("0"))
        if accrual_q not in accrual_by_q:
            accrual_by_q[accrual_q] = {g: Decimal("0") for g in ALL_GRIDS}
            accrual_rc[accrual_q] = (Decimal("0"), Decimal("0"))

        rc55, rc56 = _accumulate_vat_grids(
            cash_by_q[cash_q],
            [row],
            conn,
            cash_rates,
            new_rules=int(cash_q[:4]) not in legacy,
            company_deductible=policy.deductible_on(row["entry_date"]),
            mixed_credit_rates=None if int(cash_q[:4]) in legacy_credit else cash_credits,
            mixed_charge_rates=None if int(cash_q[:4]) in legacy_credit else cash_charges,
        )
        cash_rc[cash_q] = (cash_rc[cash_q][0] + rc55, cash_rc[cash_q][1] + rc56)
        rc55, rc56 = _accumulate_vat_grids(
            accrual_by_q[accrual_q],
            [row],
            conn,
            accrual_rates,
            new_rules=int(accrual_q[:4]) not in legacy,
            company_deductible=policy.deductible_on(doc_date or row["entry_date"]),
            mixed_credit_rates=None if int(accrual_q[:4]) in legacy_credit else accrual_credits,
            mixed_charge_rates=None if int(accrual_q[:4]) in legacy_credit else accrual_charges,
        )
        accrual_rc[accrual_q] = (accrual_rc[accrual_q][0] + rc55, accrual_rc[accrual_q][1] + rc56)

    # Finalize derived grids per quarter, collect all quarter keys
    all_quarters = sorted(set(cash_by_q) | set(accrual_by_q))
    zero_grids = {g: Decimal("0") for g in ALL_GRIDS}

    for q in all_quarters:
        if q in cash_by_q:
            _finalize_derived_grids(cash_by_q[q], *cash_rc[q])
        if q in accrual_by_q:
            _finalize_derived_grids(accrual_by_q[q], *accrual_rc[q])

    quarters: list[VatBasisQuarter] = []
    cash_total = Decimal("0")
    accrual_total = Decimal("0")
    for q in all_quarters:
        c71 = cash_by_q.get(q, zero_grids)["71"]
        a71 = accrual_by_q.get(q, zero_grids)["71"]
        quarters.append(
            VatBasisQuarter(
                quarter=q,
                cash_71=c71,
                accrual_71=a71,
                delta=a71 - c71,
            )
        )
        cash_total += c71
        accrual_total += a71

    return VatBasisComparison(
        quarters=quarters,
        cash_total=cash_total,
        accrual_total=accrual_total,
        delta=accrual_total - cash_total,
        mismatched_count=mismatched,
    )


# Grid-code to human-readable label
GRID_LABELS = {
    "01": M_("Sales base 6%"),
    "02": M_("Sales base 12%"),
    "03": M_("Sales base 21%"),
    "45": M_("Co-contractor sales (customer owes the VAT)"),
    "46": M_("Intra-EU / exempt exports"),
    "47": M_("Other exempt operations"),
    "54": M_("Output VAT"),
    "55": M_("VAT due — intra-EU (86+88)"),
    "56": M_("VAT due — co-contractor/other reverse charge (87)"),
    "59": M_("Input VAT"),
    "71": M_("Balance (54+55+56 − 59)"),
    "81": M_("Purchase base — goods"),
    "82": M_("Purchase base — services"),
    "83": M_("Purchase base — capital goods"),
    "86": M_("Intra-EU acquisitions — goods"),
    "87": M_("Other reverse charge (declarant owes VAT)"),
    "88": M_("Intra-EU acquisitions — services"),
    "TAX": M_("Tax/levy (excluded from VAT return)"),
    "OTHER": M_("Other non-VAT charge (excluded from VAT return)"),
}

# Grid codes that are excluded from the VAT return entirely
NON_VAT_GRIDS = frozenset({"TAX", "OTHER", "WRITEOFF"})

#: The day the payment-linked engine took its current line rules: two identical VAT lines
#: of one document count twice, a sale line on a non-VAT grid stays out of the return,
#: and once a payroll entity is set the VAT of a payment with no entity is kept. An
#: exercise deposited at the BNB before that day was deposited with the earlier rules and
#: keeps them (``design/core-principles.md``, « A rule changed after a deposit keeps its
#: old form »); one deposited on or after it was deposited with the current ones.
VAT_LINE_RULES_SINCE = "2026-11-17"


def vat_line_rules_legacy_years(conn: Connection, *, _cache: dict | None = None) -> frozenset[int]:
    """The calendar years still computed with the VAT line rules in force before they changed.

    Exercise-aware: the member years of a long first exercise are filed with its end
    year (:func:`komptine.year_close.bnb_filed_calendar_years`).
    """
    key = ("vat", "line_rules_legacy_years")
    if _cache is not None and key in _cache:
        return _cache[key]
    from komptine.year_close import bnb_filed_calendar_years

    years = bnb_filed_calendar_years(conn, filed_before=VAT_LINE_RULES_SINCE)
    if _cache is not None:
        _cache[key] = years
    return years


def _vat_line_key(entry_id: object, row, *, new_rules: bool) -> tuple:
    """What makes a VAT line counted once: the line itself, or its figures (earlier rules)."""
    if new_rules:
        return (entry_id, row["document_id"], row["dvl_id"])
    return (
        entry_id,
        row["document_id"],
        row["vat_rate"],
        row["base_amount"],
        row["vat_amount"],
        row["vat_grid_code"],
    )


# Autoliquidation grids: vat_rate and vat_amount must be 0 on the document;
# Belgian VAT (grids 55/56) is derived at report time by compute_vat_return().
AUTOLIQUIDATION_GRIDS = frozenset({"45", "86", "87", "88"})


def document_is_vat_neutral(conn, document_id: str) -> bool:
    """Whether allocating this document can never move any VAT/P&L figure.

    True iff every VAT line carries ``vat_amount == 0`` AND a grid outside the
    VAT return (``NON_VAT_GRIDS``) or no grid at all. Real purchase/sale grids
    (81/82/83, 01..03, ...) are NOT neutral even at 0 VAT — their base flows
    into the computed return's informational grids — and autoliquidation grids
    derive grids 55/56 from the base at read time. A document with no VAT
    lines expands to nothing and is trivially neutral.

    This is the gate for attaching supporting documents to a CLOSED year
    (``manual_match(allow_closed_year=True)`` / ``unvoid_document``): the
    closed year's snapshot stays byte-identical because the document
    contributes zero to every read-time figure. It says nothing of the
    documents beside it: on a payment booked on several accounts the
    attachment also passes ``journal.attachment_moves_shares``.
    """
    rows = conn.execute(
        "SELECT vat_grid_code, vat_amount FROM document_vat_lines WHERE document_id = ?",
        (document_id,),
    ).fetchall()
    for r in rows:
        if Decimal(str(r["vat_amount"] or "0")) != 0:
            return False
        grid = r["vat_grid_code"]
        if grid is not None and grid not in NON_VAT_GRIDS:
            return False
    return True


# Grid codes allowed per document type family.
# Grid 45 (co-contractor) is SALE-only: the declarant's own co-contractor
# turnover, on which the customer owes the VAT. Co-contractor work *received*
# is a purchase reverse charge → grid 87.
PURCHASE_GRIDS = frozenset({"81", "82", "83", "86", "87", "88"})
SALE_GRIDS = frozenset({"00", "01", "02", "03", "44", "45", "46", "47"})
TAX_GOVT_GRIDS = frozenset({"TAX"})

_DOC_TYPE_ALLOWED_GRIDS: dict[str, frozenset[str]] = {
    "purchase_invoice": PURCHASE_GRIDS | NON_VAT_GRIDS,
    "credit_note_purchase_reversal": PURCHASE_GRIDS | NON_VAT_GRIDS,
    "sale_invoice": SALE_GRIDS | NON_VAT_GRIDS,
    "credit_note_sale_reversal": SALE_GRIDS | NON_VAT_GRIDS,
    "tax_govt": TAX_GOVT_GRIDS | NON_VAT_GRIDS,
}


def check_grid_document_type_compatibility(
    document_type: str,
    grid_code: str,
) -> str | None:
    """Return an error message if grid_code is incompatible with document_type, else None."""
    allowed = _DOC_TYPE_ALLOWED_GRIDS.get(document_type)
    if allowed is None:
        return None
    if grid_code in allowed:
        return None
    return (
        f"grid {grid_code} is not compatible with document_type "
        f"'{document_type}' (allowed: {', '.join(sorted(allowed))})"
    )


# DNA (Dépenses Non Admises) — VAT deductibility rate per account prefix.
# Accounts not listed here have full (100%) VAT deductibility.
# 6134 (frais de déplacement / transports — third-party/public) is fully
# deductible — not listed.
# Passenger-car VAT (the purchase AND the running costs) is capped at the 35%
# general lump-sum forfait (Art. 45 §2 W.BTW): 241 (matériel roulant — the
# vehicle itself, capitalised), 6140 (carburant), 6141 (entretien véhicules),
# 6149 (autres frais de véhicules). The non-deductible 65% stays in the expense
# (running costs) or is capitalised into the asset (purchase — see
# fixed_assets.net_acquisition_cost).
DNA_VAT_DEDUCTIBILITY: dict[str, Decimal] = {
    "6130": Decimal("0"),  # restaurant — 0%
    "6131": Decimal("0"),  # events — 0%
    "6132": Decimal("0"),  # gifts — 0%
    "6133": Decimal("0"),  # clothes — 0%
    "6135": Decimal("0"),  # hotels — 0%
    "6140": Decimal("0.35"),  # carburant (car fuel) — 35%
    "6141": Decimal("0.35"),  # entretien véhicules (car maintenance) — 35%
    "6144": Decimal("0.35"),  # leasing/location de voitures (passenger-car rental) — 35%
    "6145": Decimal("0.35"),  # location de voitures court terme (hire cars) — 35%
    "6149": Decimal("0.35"),  # autres frais de véhicules (other car costs) — 35%
    "241": Decimal("0.35"),  # matériel roulant (car purchase, capitalised) — 35%
    "6490": Decimal("0"),  # libéralités — 0% (no VAT deduction on gifts)
    "6491": Decimal("0"),  # dons déductibles (certified 281.71) — 0% VAT on gifts
}

# DNA income deductibility rate per account prefix.
# The non-deductible portion is added back to taxable income.
DNA_INCOME_DEDUCTIBILITY: dict[str, Decimal] = {
    "6130": Decimal("0.69"),  # restaurant — 69%
    "6131": Decimal("0.50"),  # events (réception, unrequalified residual) — 50%
    "6132": Decimal("0.50"),  # gifts — 50%
    "6133": Decimal("0"),  # clothes — 0%
    # 6134 (third-party transport — air, rail, public transit, taxi/VTC) is 100%
    # deductible. Art. 66 CIR92 caps the cost of *using* a passenger car the
    # taxpayer disposes of; buying a transport service from a carrier is not such
    # a cost. This agrees with the VAT table (6134 is absent from
    # DNA_VAT_DEDUCTIBILITY = fully deductible) and design/vat.md. Hire cars
    # belong on 6145, car parking/tolls on 6149.
    # Kept listed at 1 so the account still surfaces in the DNA report for
    # review, exactly like 6135 below.
    "6134": Decimal("1"),  # third-party transport — 100%
    "6135": Decimal("1"),  # hotels — 100%
    "6140": Decimal("0.50"),  # gas — 50%
    # Short-term passenger-car rental: the art. 66 CIR92 floor, used because a
    # hire car's CO2 is generally unknown (a different car each time). A
    # vehicle_expense_mapping row overrides this per vehicle when the car IS
    # identified — see vehicles.vehicle_income_deductibility_overrides.
    "6145": Decimal("0.50"),  # location de voitures court terme — 50%
    # Parking, tolls, car wash, GPS for a passenger car are art. 66 CIR92 costs
    # too. 6149 is a multi-vehicle catch-all, so no single vehicle's CO2 rate
    # describes it — hence the same floor. A vehicle_expense_mapping row still
    # overrides it for the years that vehicle actually existed.
    "6149": Decimal("0.50"),  # autres frais de véhicules — 50%
    "6490": Decimal("0"),  # libéralités — 0% (no certificate / no publicity counterpart)
    # dons déductibles — 0% as a charge; the gift is claimed via the ISoc
    # return (libéralité deduction), never as an ordinary expense.
    "6491": Decimal("0"),
    "6136": Decimal("0"),  # frais de personnel DNA — 0% (account exists to hold add-backs)
    # Eco-cheques / sport-culture cheques: the face value is an exempt social
    # benefit for the worker and therefore not deductible for the employer
    # (art. 53, 14° CIR/92 — BizTax 1215). The issuer's service fee is an
    # ordinary charge and stays on 6230.
    "6232": Decimal("0"),  # éco-chèques / chèques sport-culture — 0%
    # 6502 (intérêts de retard TVA) is not listed: late-payment
    # interest on VAT is compensatory, not a fine — deductible (art. 53, 6°
    # CIR/92 hits amendes/pénalités only; the interest is not "accessoire" of a
    # non-deductible tax since VAT itself is not an art. 198 §1 1° tax).
    "6503": Decimal("0"),  # interest on non-deductible tax debts (ISoc) — 0%
    # (accessoire de l'impôt, art. 198 §1 1er CIR/92)
    # 6430 is the seeded chart's fines account for ordinary operations (643-648,
    # BNB 640/8); 6640 holds the non-recurring ones (664-667, BNB 66A). 663 is not a
    # fines account: the legal chart reads it as losses on disposal of fixed assets,
    # which are deductible. A book that kept its fines on 663 under the earlier chart
    # holds an override that says so (migration 501). Since AY 2021 art.
    # 53, 6° names administrative fines expressly, "même lorsque leur montant
    # est calculé sur la base d'un impôt déductible" (a VAT fine), and the
    # majorations of social contributions. A contractual penalty or a
    # late-payment interest compensates a loss and stays deductible (art. 49):
    # it belongs on the charge it compensates or on 650x, never here. A chart
    # that hangs another nature under 6430 declares it with an
    # account_income_deductibility override.
    "6430": Decimal("0"),  # amendes et pénalités — 0% (art. 53, 6° CIR/92 via art. 183)
    "658": Decimal("0"),  # fines/penalties — 0% (art. 53, 6° CIR/92 via art. 183)
    "6640": Decimal("0"),  # non-recurring fines — 0% (art. 53, 6° CIR/92 via art. 183)
    "670": Decimal("0"),  # ISoc provision — 0% (art. 198 §1 1er CIR/92)
    # Suppléments d'impôts (the tax write-off overlay) are the
    # same art. 198 §1 1er tax as 670 — without this row the greedy matcher
    # would fall through to 1.0 and a booked 671 charge would reduce the taxable
    # base of the year it landed in.  672 (impôts étrangers) is
    # NOT listed: its deductibility is genuinely fact-dependent (treaty
    # position), and adding it blind would move tax the other way with the same
    # silence this row fixes.
    "671": Decimal("0"),  # suppléments d'impôts (write-off overlay) — 0%
    # The DNA slice of a VAT write-off: the accessory principle
    # makes lost VAT follow its underlying expense's deduction regime, and the
    # capped portion is booked HERE so the add-back is exact by construction.
    # Its sibling 6403 (the deductible slice) is NOT listed.
    "6404": Decimal("0"),  # TVA irrécupérable non admise — 0%
}


@dataclass(frozen=True)
class _VatRateSchedule:
    """Newest decisions first. An empty schedule applies its baseline at every date."""

    baseline: Decimal | None
    changes: tuple[tuple[str, Decimal], ...]


VatOverrides = Mapping[str, Decimal | _VatRateSchedule]


def has_dated_vat_decision(account_code: str, overrides: VatOverrides, on_date: str | None) -> bool:
    """Whether a dated decision or the proprietor's permanent private rule covers this purchase."""
    schedule = overrides.get(account_code)
    return (
        isinstance(schedule, _VatRateSchedule)
        and on_date is not None
        and (not schedule.changes or schedule.changes[-1][0] <= on_date)
    )


def vat_override_on(
    account_code: str, overrides: VatOverrides | None, on_date: str | None
) -> Decimal | None:
    """The decision covering this date, including an explicit zero, if any."""
    value = overrides.get(account_code) if overrides else None
    if isinstance(value, _VatRateSchedule):
        for start, rate in value.changes:
            if on_date and start <= on_date:
                return rate
        return value.baseline
    return value


def _capped_entry_ids(conn: Connection, overrides: VatOverrides | None) -> list[int]:
    """Entries with at least one counterpart line on a VAT-capped account.

    Every other entry deducts in full, so resolving its shares would only
    confirm the caller's default of 1 — restricting the (ledger-wide) lookup to
    these keeps it to a handful of entries on a ledger.

    The prefixes are matched with ``LIKE``, which is a superset of
    ``resolve_vat_deductibility``'s greedy prefix rule: an account caught here
    but resolving to 1 (an override lifting the cap) simply computes a rate of
    1. Override codes are included explicitly, so an override can never be
    filtered out before it is read.
    """
    from komptine.journal import expandable_line_entry_ids

    prefixes = sorted(DNA_VAT_DEDUCTIBILITY)
    clause = " OR ".join(["account_code LIKE ?"] * len(prefixes))
    params = [f"{p}%" for p in prefixes]
    if overrides:
        clause += " OR account_code IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(overrides)))
    return expandable_line_entry_ids(conn, clause, params)


def _legacy_credit_years(conn: Connection, cache: dict | None = None) -> frozenset[int]:
    """Resolve the snapshot rules once for all four quarters."""
    from komptine.year_close import legacy_credit_note_years

    if cache is None:
        return legacy_credit_note_years(conn)
    if "legacy_credit_years" not in cache:
        cache["legacy_credit_years"] = legacy_credit_note_years(conn)
    return cache["legacy_credit_years"]


def _weighted_vat_rates(
    shares: dict[tuple[int, str], tuple[tuple[Decimal, str], ...]],
    overrides: VatOverrides | None,
    dates: dict[tuple[int, str], str],
) -> dict[tuple[int, str], Decimal]:
    """Resolve each share at the date this document contributes VAT to this entry."""
    rates = {}
    for key, parts in shares.items():
        if key not in dates:
            continue
        total_share = sum((share for share, _ in parts), Decimal("0"))
        if total_share > 0:
            rates[key] = (
                sum(
                    (
                        share * resolve_vat_deductibility(account, overrides, on_date=dates[key])
                        for share, account in parts
                    ),
                    Decimal("0"),
                )
                / total_share
            )
    return rates


def _mixed_credit_shares(conn: Connection, rows: list, je_col: str):
    from komptine.journal import expansion_mixed_credit_shares

    credit_rows = [
        r
        for r in rows
        if r["document_type"] in ("credit_note_purchase_reversal", "credit_note_sale_reversal")
    ]
    if not credit_rows:
        return {}, {}
    credit, charge, _ = expansion_mixed_credit_shares(
        conn, {r[je_col] for r in credit_rows}, {r["document_id"] for r in credit_rows}
    )
    return credit, charge


def _mixed_credit_deductibility_rates(
    conn: Connection,
    rows: list,
    je_col: str,
    overrides: VatOverrides | None = None,
    *,
    year: int,
    _cache: dict | None = None,
) -> tuple[dict[tuple[int, str], Decimal], dict[tuple[int, str], Decimal]]:
    """Per-side deductibility rates for mixed credit notes on gross split entries.

    Shared by :func:`compute_vat_return`, :func:`vat_grid_detail` and
    :func:`compute_vat_accrual_comparison` so the return grids and their drill-down
    detail agree to the cent.
    """
    if year in _legacy_credit_years(conn, _cache):
        return {}, {}
    c_shares, ch_shares = _mixed_credit_shares(conn, rows, je_col)
    if not c_shares and not ch_shares:
        return {}, {}
    dates = {(r[je_col], r["document_id"]): r["recognition_date"] for r in rows}
    return _weighted_vat_rates(c_shares, overrides, dates), _weighted_vat_rates(
        ch_shares, overrides, dates
    )


def document_deductibility_rates(
    conn: Connection,
    overrides: VatOverrides | None = None,
    *,
    _cache: dict | None = None,
) -> dict[tuple[int, str], Decimal]:
    """VAT-deductibility rate per ``(journal entry, document)``, resolved per line.

    A document's input VAT is deductible at the rate of the account it was
    booked to.  When the entry books its counterpart to a single account that is
    simply that account's rate; when the payment is **split** the document is
    apportioned over the lines and the rate is the share-weighted
    average of the lines' own rates — a €121 restaurant bill paid alongside a
    €121 maintenance invoice deducts the maintenance VAT in full and none of the
    restaurant's.

    Each document gets the rate of its own line (apportioned weights), never
    the rate of the entry's *first* capped counterpart line applied to every
    document on the entry: that would be nondeterministic when two lines are
    capped differently, blind to 3-character prefixes, and would make the
    computed return disagree with the trial balance on split entries.

    Shares are renormalised before averaging: pro-rata shares are exact
    fractions, so they sum to 1 only to `Decimal`'s working precision.

    Only capped entries are resolved, so the map is ledger-wide and small; every
    pair it omits is fully deductible, which is what callers default to. Pass
    ``_cache`` (a plain dict) to reuse it across a run of periods — the map does
    not depend on the period. Each pair carries its own recognition date.
    """
    if _cache is not None and "vat_deductibility_rates" in _cache:
        return _cache["vat_deductibility_rates"]

    from komptine.journal import expansion_document_shares

    if overrides is None:
        overrides = load_vat_deductibility_overrides(conn)
    recognition_dates: dict[tuple[int, str], str] = {}
    shares = expansion_document_shares(
        conn, _capped_entry_ids(conn, overrides), recognition_dates=recognition_dates
    )
    rates = _weighted_vat_rates(shares, overrides, recognition_dates)
    if _cache is not None:
        _cache["vat_deductibility_rates"] = rates
    return rates


#: Belgian VAT regimes with 0% right to deduct input VAT:
#: ``exempt`` (art. 44 & art. 45 §1 CTVA) and ``franchise`` (art. 56bis §4 CTVA,
#: introduced by art. 15 of the law of 10 February 2026).
NO_INPUT_VAT_REGIMES: frozenset[str] = frozenset({"exempt", "franchise"})


def deductible_for_identity(
    vat_regime: str | None,
    vat_number: str | None,
    enterprise_number: str | None,
) -> bool:
    """Whether a company identity snapshot carries input-VAT deductibility.

    Returns ``False`` when:
    1. ``vat_regime`` is ``exempt`` (art. 44 & art. 45 §1 CTVA) or ``franchise``
       (art. 56bis §4 CTVA, law of 10 February 2026, art. 15); or
    2. ``enterprise_number`` is recorded without a ``vat_number``
       (non-VAT-registered entity, art. 50 §1, 1° CTVA).

    Returns ``True`` otherwise (deductible regimes or unconfigured databases).
    """
    regime = (vat_regime or "").strip()
    if regime in NO_INPUT_VAT_REGIMES:
        return False
    return not ((enterprise_number or "").strip() and not (vat_number or "").strip())


@dataclass(frozen=True)
class VatDeductibilityPolicy:
    """Effective-dated company input-VAT deductibility policy.

    ``periods`` is a non-empty ascending tuple of ``(effective_from, deductible)``
    pairs where ``effective_from`` is ``None`` (from the beginning of time) or an
    ISO date ``YYYY-MM-DD`` from which ``deductible`` applies inclusive.
    """

    periods: tuple[tuple[str | None, bool], ...]
    owner_account: str | None = None

    @property
    def always_deductible(self) -> bool:
        return all(flag for _, flag in self.periods)

    @property
    def never_deductible(self) -> bool:
        return all(not flag for _, flag in self.periods)

    def deductible_on(self, on_date: str | None) -> bool:
        """Whether input VAT is deductible on ``on_date`` (ISO ``YYYY-MM-DD``)."""
        if not on_date:
            return self.periods[-1][1]
        day = str(on_date)[:10]
        result = self.periods[0][1]
        for start, flag in self.periods:
            if start is None or start <= day:
                result = flag
            else:
                break
        return result

    def for_span(self, start: str, end: str) -> tuple[tuple[str | None, bool], ...]:
        """Effective eligibility over ``[start, end]``, independent of later transitions."""
        out: list[tuple[str | None, bool]] = [(None, self.deductible_on(start))]
        for day, flag in self.periods:
            if day is not None and start < day <= end and flag != out[-1][1]:
                out.append((day, flag))
        return tuple(out)

    def any_deductible_in(self, start: str, end: str) -> bool:
        """True if input VAT is deductible on at least one day in ``[start, end]``."""
        return any(flag for _, flag in self.for_span(start, end))


def load_company_vat_policy(conn: Connection) -> VatDeductibilityPolicy:
    """Load the company's effective-dated input-VAT deductibility policy (one query).

    Reads ``vat_deductibility_history`` (recorded by ``company.set_company`` whenever
    a non-deductible identity is configured or eligibility transitions across locked
    periods or with an explicit ``effective_from``).

    When ``vat_deductibility_history`` is absent on an **upgraded** database that
    already holds a closed (``year_snapshots``) or BNB/BizTax-filed (``annual_filings``)
    year under an exempt/franchise/non-VAT-registered identity, those pre-upgrade
    closed/filed years keep their historical ``deductible=True`` treatment so upgrading
    komptine never retroactively invalidates filed accounts, while open years from the
    next exercise onward use the current identity's ``deductible=False``.
    """
    try:
        rows = conn.execute(
            "SELECT key, value FROM company_info "
            "WHERE key IN ('vat_regime', 'vat_number', 'enterprise_number', "
            "'vat_deductibility_history', 'legal_form')"
        ).fetchall()
    except OperationalError:
        return VatDeductibilityPolicy(((None, True),))
    info = {r["key"]: (r["value"] or "").strip() for r in rows}
    owner_account = SOLE_PROPRIETOR_ACCOUNT if info.get("legal_form") == "pp" else None
    raw_history = info.get("vat_deductibility_history")
    if raw_history:
        try:
            parsed = json.loads(raw_history)
            if isinstance(parsed, list) and parsed:
                periods = tuple(
                    (item["from"] if item.get("from") else None, bool(item["deductible"]))
                    for item in parsed
                )
                return VatDeductibilityPolicy(periods, owner_account)
        except (ValueError, KeyError, TypeError):
            pass
    current = deductible_for_identity(
        info.get("vat_regime"), info.get("vat_number"), info.get("enterprise_number")
    )
    if not current:
        legacy_years: list[int] = []
        for sql in (
            "SELECT MAX(year) FROM year_snapshots WHERE superseded_at IS NULL",
            "SELECT MAX(year) FROM annual_filings"
            " WHERE bnb_filed_at IS NOT NULL OR biztax_filed_at IS NOT NULL",
        ):
            try:
                r = conn.execute(sql).fetchone()
                if r and r[0] is not None:
                    legacy_years.append(int(r[0]))
            except OperationalError:
                pass
        if legacy_years:
            from komptine.exercise import exercise_start

            cutoff = exercise_start(conn, max(legacy_years) + 1)
            return VatDeductibilityPolicy(((None, True), (cutoff, False)), owner_account)
    return VatDeductibilityPolicy(((None, current),), owner_account)


def company_input_vat_deductible(conn: Connection, *, on_date: str | None = None) -> bool:
    """Whether the company has a right to deduct Belgian input VAT on ``on_date``.

    When ``on_date`` is omitted, returns the company's current (latest) eligibility.
    """
    return load_company_vat_policy(conn).deductible_on(on_date)


def resolve_vat_deductibility(
    account_code: str | None,
    overrides: VatOverrides | None = None,
    *,
    on_date: str | None = None,
    company_deductible: bool = True,
) -> Decimal:
    """VAT deductibility rate for a full account code — the single resolver.

    Resolution order:

    0. ``company_deductible=False`` → 0 (the company is VAT-exempt under art. 44
       CTVA, under the small-business franchise of art. 56bis §4 CTVA — law of
       10 February 2026, art. 15 — or holds no Belgian VAT registration: zero
       right to deduct input VAT on any account, art. 45 §1 CTVA & art. 3:14
       AR/CSA).
    1. ``None`` account → 1.0 (fully deductible; no restriction).
    2. Use the latest decision for this exact account effective on the VAT
       recognition date. Before the first decision (or without a date) only
       the legacy undated override applies. A mixed-use service can therefore
       deduct a fraction even without a prefix cap (art. 45 §1 CTVA).
    3. Otherwise the greedy ``DNA_VAT_DEDUCTIBILITY`` prefix match (first
       startswith wins), used to scale the recoverable input VAT on capped
       accounts (e.g. a car on 241) by the rate the VAT return actually deducts.
    4. Uncapped account → 1.0.

    With ``company_deductible=True`` and no overrides this is byte-identical to
    the previous pure-prefix behaviour.
    """
    if not company_deductible:
        return Decimal("0")
    if account_code is None:
        return Decimal("1")
    decision = vat_override_on(account_code, overrides, on_date)
    if decision is not None:
        return decision
    for prefix, rate in DNA_VAT_DEDUCTIBILITY.items():
        if account_code.startswith(prefix):
            return rate
    return Decimal("1")


def load_vat_deductibility_overrides(
    conn: Connection, *, policy: VatDeductibilityPolicy | None = None
) -> VatOverrides:
    """Load the whole history once, including codes with only dated decisions."""
    # One query for the entire history. A NULL date denotes the old,
    # timeless decision. Keep its scalar shape for accounts without a schedule.
    legacy = "SELECT account_code, rate, NULL AS effective_from FROM account_vat_deductibility"
    try:
        rows = conn.execute(
            legacy + " UNION ALL SELECT account_code, rate, effective_from "
            "FROM account_vat_deductibility_periods "
            "ORDER BY account_code, effective_from DESC"
        ).fetchall()
    except OperationalError as exc:
        # Older databases and hand-built schemas may lack one or both tables.
        if "no such table" not in str(exc).lower():
            raise
        try:
            rows = conn.execute(legacy).fetchall()
        except OperationalError as missing:
            if "no such table" not in str(missing).lower():
                raise
            rows = []
    baseline: dict[str, Decimal] = {}
    changes: dict[str, list[tuple[str, Decimal]]] = {}
    for row in rows:
        code = row["account_code"]
        rate = Decimal(str(row["rate"]))
        if row["effective_from"] is None:
            baseline[code] = rate
        else:
            changes.setdefault(code, []).append((row["effective_from"], rate))
    overrides: dict[str, Decimal | _VatRateSchedule] = dict(baseline)
    for code, history in changes.items():
        overrides[code] = _VatRateSchedule(baseline.get(code), tuple(history))
    if policy is None:
        policy = load_company_vat_policy(conn)
    if policy.owner_account is not None:
        # A payment split to the owner's account leaves that share gross.
        # Use the same schedule path for reverse charges and expired VAT:
        # the private share never creates a 411 claim, on any date.
        overrides[policy.owner_account] = _VatRateSchedule(Decimal("0"), ())
    return overrides


def is_vat_capped(account_code: str) -> bool:
    """Whether a default prefix cap applies before any account decision."""
    return any(account_code.startswith(prefix) for prefix in DNA_VAT_DEDUCTIBILITY)


def resolve_income_deductibility(
    account_code: str,
    overrides: dict[str, Decimal] | None = None,
) -> Decimal:
    """Income (art. 49/53 CIR92) deductibility rate for a full account code.

    The income sibling of ``resolve_vat_deductibility``. Resolution order:

    1. An explicit per-account ``overrides[account_code]`` WINS over the
       prefix cap — this is how a chart that hangs a different nature under a
       capped prefix declares its actual deductibility. Overrides come from the
       ``account_income_deductibility`` table.
    2. Otherwise the greedy 4-then-3-char ``DNA_INCOME_DEDUCTIBILITY`` prefix
       (4-digit prefixes like "6130" tried before 3-digit ones like "658").
    3. Uncapped account → 1.0.

    The per-vehicle CO2 mapping (``vehicle_income_deductibility_overrides``)
    is more specific than both and is checked FIRST by the callers — a
    vehicle's gramme-formula rate always beats a hand-set account rate.

    With no overrides this is byte-identical to the pure-prefix behaviour.
    """
    if overrides and account_code in overrides:
        return overrides[account_code]
    for prefix in (account_code[:4], account_code[:3]):
        if prefix in DNA_INCOME_DEDUCTIBILITY:
            return DNA_INCOME_DEDUCTIBILITY[prefix]
    return Decimal("1")


def load_income_deductibility_overrides(conn: Connection) -> dict[str, Decimal]:
    """Load per-account income-deductibility overrides from the DB.

    Returns ``{account_code: rate}``. Empty when no overrides are configured
    (or when the table is absent — pre-migration DBs and hand-built test
    schemas), in which case ``resolve_income_deductibility`` falls back to
    pure prefix matching, i.e. the byte-identical no-override behaviour.
    Mirrors ``load_vat_deductibility_overrides``.
    """
    try:
        rows = conn.execute(
            "SELECT account_code, rate FROM account_income_deductibility"
        ).fetchall()
    except OperationalError:
        return {}
    return {row["account_code"]: Decimal(str(row["rate"])) for row in rows}


def is_income_capped(account_code: str) -> bool:
    """True iff a ``DNA_INCOME_DEDUCTIBILITY`` prefix caps this account code.

    An override only makes sense on a capped account (it adjusts the prefix
    cap). The CLI guards `set-income-deductibility` with this. Mirrors
    ``is_vat_capped``.
    """
    return any(account_code.startswith(prefix) for prefix in DNA_INCOME_DEDUCTIBILITY)


def _fx_eur_proportion(
    allocated_amount,
    amount_incl_vat,
    bank_currency: str | None = None,
    *,
    conn: Connection | None = None,
    rate_date: str | None = None,
    context: str = "",
) -> Decimal:
    """Scaling factor mapping a document's native-currency VAT line to EUR.

    The factor is ``|allocated_amount| / |amount_incl_vat|``. ``allocated_amount``
    is the value that settled on the bank account; ``amount_incl_vat`` is the
    document gross in its own currency. When the bank account is in EUR the
    ratio folds the FX rate *and* the settled fraction into a single factor, so
    ``base_amount × factor`` yields EUR directly. For a fully-paid EUR document
    the factor is 1 (no change); for a partial allocation it is the paid
    fraction. See ``design/vat.md`` ("Foreign-currency VAT base is FX-scaled
    via the bank settlement anchor").

    For a *non-EUR* bank account the settlement is in the same foreign currency,
    so the ratio is only the paid fraction with no FX component. When ``conn``
    and ``rate_date`` are supplied the official rate is folded in
    (``bank_currency`` → EUR, nearest published on or before ``rate_date`` — the
    document's invoice date), so ``base_amount × factor`` still yields EUR. If no
    rate is available (or ``conn``/``rate_date`` are omitted) a warning is logged and
    native-currency amounts are used. ``bank_currency`` is ``None`` for OD
    entries (``entry_document_links``), which have no bank settlement and so are
    never foreign-converted.
    """
    doc_abs = abs(Decimal(str(amount_incl_vat)))
    alloc_abs = abs(Decimal(str(allocated_amount)))
    proportion = (alloc_abs / doc_abs) if doc_abs else Decimal("1")
    if bank_currency is not None and bank_currency != "EUR":
        if conn is not None and rate_date:
            from komptine.exceptions import MissingRateError
            from komptine.fx import get_rate

            try:
                return proportion * get_rate(conn, bank_currency, "EUR", rate_date)
            except MissingRateError:
                logger.warning(
                    "VAT base/amount for a non-EUR bank transaction (currency=%s) "
                    "could not be FX-converted (no rate on or before %s); using "
                    "native-currency amounts. %s",
                    bank_currency,
                    rate_date,
                    context,
                )
                return proportion
        logger.warning(
            "VAT base/amount for a non-EUR bank transaction (currency=%s) is "
            "not FX-converted to EUR; using native-currency amounts. %s",
            bank_currency,
            context,
        )
    return proportion


@dataclass(frozen=True)
class VatGridDetailItem:
    """One document or journal entry contributing to a VAT grid code."""

    document_id: str | None
    supplier_or_customer: str
    document_number: str
    document_type: str
    document_date: str
    entry_date: str
    journal_entry_id: int | None
    vat_rate: Decimal
    base_amount: Decimal
    vat_amount: Decimal
    grid_contribution: Decimal
    source: str  # "document" or "wage_vat"


def vat_grid_detail(
    conn: Connection,
    year: int,
    period: int,
    grid: str,
    period_type: str = "quarter",
) -> list[VatGridDetailItem]:
    """Return individual items contributing to a VAT grid code for a period."""
    mode = _filing_mode(conn, None)
    if mode is not None and mode.covers(year, period, period_type):
        from komptine.vat_filing import INTERVAT_GRIDS, filing_grid_detail

        if grid not in INTERVAT_GRIDS or grid in ("71", "72"):
            raise ValidationError(f"Grid {grid} has no detail breakdown")
        return filing_grid_detail(conn, year, period, grid)

    if grid not in ALL_GRIDS or grid == "71":
        raise ValidationError(f"Grid {grid} has no detail breakdown")

    start_date, end_date = _get_period_dates(year, period, period_type)

    items: list[VatGridDetailItem] = []

    # Local import avoids a circular import (journal.py imports from vat.py).
    from komptine.journal import _payroll_entity_id

    payroll_eid = _payroll_entity_id(conn)
    payroll_filter = ""
    payroll_params: list = []
    if payroll_eid is not None:
        payroll_filter = (
            "AND a.bank_transaction_id NOT IN "
            "(SELECT id FROM bank_transactions WHERE entity_id = ?) "
        )
        payroll_params = [payroll_eid]

    rows = conn.execute(
        "SELECT dvl.id AS dvl_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, "
        "d.id AS document_id, d.document_type, d.supplier_or_customer, "
        "d.document_number, d.document_date, d.document_date AS recognition_date, "
        "je.id AS journal_entry_id, je.entry_date, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        # Accrual basis: a directly-allocated document's VAT is recognised in
        # the period of its own document_date (invoice date), not the bank
        # payment date. The implied-VAT branch below intentionally keeps
        # je.entry_date — see its comment.
        "WHERE d.document_date >= ? AND d.document_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, "
        "d.id AS document_id, d.document_type, d.supplier_or_customer, "
        "d.document_number, d.document_date, je.entry_date AS recognition_date, "
        "je.id AS journal_entry_id, je.entry_date, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN allocations a ON a.document_id = d.id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.source_bank_transaction_id = a.bank_transaction_id "
        "JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        # Implied VAT stays on je.entry_date: the target transaction has no
        # invoice of its own, so its VAT is recognised in the target's payment
        # period (the source document's date would be wrong — see design/vat.md).
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT dvl.id AS dvl_id, dvl.vat_rate, dvl.base_amount, dvl.vat_amount, "
        "dvl.vat_grid_code, "
        "d.id AS document_id, d.document_type, d.supplier_or_customer, "
        "d.document_number, d.document_date, edl.vat_date AS recognition_date, "
        "je.id AS journal_entry_id, je.entry_date, "
        "edl.allocated_amount, d.amount_incl_vat, NULL AS bank_currency "
        "FROM document_vat_lines dvl "
        "JOIN documents d ON dvl.document_id = d.id "
        "JOIN entry_document_links edl ON edl.document_id = d.id "
        "JOIN journal_entries je ON je.id = edl.entry_id "
        "WHERE edl.vat_date >= ? AND edl.vat_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0",
        (
            start_date,
            end_date,
            *payroll_params,
            start_date,
            end_date,
            *payroll_params,
            start_date,
            end_date,
        ),
    ).fetchall()

    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn, policy=policy)
    rates = {} if policy.never_deductible else document_deductibility_rates(conn, overrides)
    mixed_credit_rates, mixed_charge_rates = (
        ({}, {})
        if policy.never_deductible
        else _mixed_credit_deductibility_rates(conn, rows, "journal_entry_id", overrides, year=year)
    )

    new_rules = year not in vat_line_rules_legacy_years(conn)
    seen = set()
    for row in rows:
        key = _vat_line_key(row["journal_entry_id"], row, new_rules=new_rules)
        if key in seen:
            continue
        seen.add(key)

        rate = Decimal(row["vat_rate"])
        # Scale native-currency amounts to settled EUR (see _fx_eur_proportion).
        proportion = _fx_eur_proportion(
            row["allocated_amount"],
            row["amount_incl_vat"],
            row["bank_currency"],
            conn=conn,
            rate_date=row["document_date"],
            context=f"doc={row['document_id']} je={row['journal_entry_id']}",
        )
        base = (Decimal(row["base_amount"]) * proportion).quantize(Decimal("0.01"))
        vat_amt = (Decimal(row["vat_amount"]) * proportion).quantize(Decimal("0.01"))
        grid_code = row["vat_grid_code"]
        doc_type = row["document_type"]

        is_purchase = doc_type in ("purchase_invoice", "credit_note_purchase_reversal", "tax_govt")
        is_sale = doc_type in ("sale_invoice", "credit_note_sale_reversal")
        is_credit = doc_type in (
            "credit_note_purchase_reversal",
            "credit_note_sale_reversal",
        )
        sign = Decimal("-1") if is_credit else Decimal("1")

        if not policy.deductible_on(row["recognition_date"]):
            deductibility = Decimal("0")
        else:
            pair = (row["journal_entry_id"], row["document_id"])
            if is_credit and (base < 0 or vat_amt < 0) and pair in mixed_charge_rates:
                deductibility = mixed_charge_rates[pair]
            elif is_credit and not (base < 0 or vat_amt < 0) and pair in mixed_credit_rates:
                deductibility = mixed_credit_rates[pair]
            else:
                deductibility = rates.get(pair, Decimal("1"))

        contributes_to: dict[str, Decimal] = {}
        if is_purchase and grid_code in ("81", "82", "83"):
            contributes_to[grid_code] = base * sign
            deductible_vat = (vat_amt * deductibility).quantize(Decimal("0.01"))
            if deductible_vat:
                contributes_to["59"] = deductible_vat * sign
        elif is_purchase and grid_code in ("86", "87", "88"):
            # Tax due: 55 for intra-EU (86+88), 56 for co-contractor/other (87).
            # Deduction (59): only the deductible fraction of the self-assessed VAT.
            derived_vat = (base * Decimal("0.21")).quantize(Decimal("0.01")) * sign
            contributes_to[grid_code] = base * sign
            contributes_to["56" if grid_code == "87" else "55"] = derived_vat
            deductible_vat = (base * Decimal("0.21") * deductibility).quantize(
                Decimal("0.01")
            ) * sign
            if deductible_vat:
                contributes_to["59"] = deductible_vat
        elif is_sale and (grid_code not in NON_VAT_GRIDS or not new_rules):
            if grid_code in ("01", "02", "03", "45", "46", "47"):
                output_grid = grid_code
            else:
                output_grid = RATE_TO_OUTPUT_GRID.get(rate)
            if output_grid:
                contributes_to[output_grid] = base * sign
            contributes_to["54"] = vat_amt * sign

        if grid not in contributes_to:
            continue

        items.append(
            VatGridDetailItem(
                document_id=row["document_id"],
                supplier_or_customer=row["supplier_or_customer"] or "",
                document_number=row["document_number"] or "",
                document_type=doc_type,
                document_date=row["document_date"] or "",
                entry_date=row["entry_date"] or "",
                journal_entry_id=row["journal_entry_id"],
                vat_rate=rate,
                base_amount=base * sign,
                vat_amount=vat_amt * sign,
                grid_contribution=contributes_to[grid],
                source="document",
            )
        )

    # Hand-booked 411/451 lines with no allocation (VAT paid to or refunded by the
    # State) are not listed: compute_vat_return leaves them out on purpose, as they
    # settle a balance-sheet debt, and a grid's detail adds up to the grid.

    # Wage redistribution management-fee VAT (see compute_vat_return). Surfaces
    # grid 81/82/83 (base) and grid 59 (deductible VAT) for the period of the
    # redistribution OD entry.
    for wrow in conn.execute(
        "SELECT wrv.vat_grid_code, wrv.base_amount, wrv.vat_amount, "
        "wr.entry_id, je.entry_date "
        "FROM wage_redistribution_vat wrv "
        "JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id "
        "JOIN journal_entries je ON je.id = wr.entry_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ?",
        (start_date, end_date),
    ).fetchall():
        gc = wrow["vat_grid_code"]
        base = Decimal(wrow["base_amount"])
        vat_amt = Decimal(wrow["vat_amount"])
        wage_contributes: dict[str, Decimal] = {gc: base}
        if vat_amt and policy.deductible_on(wrow["entry_date"]):
            wage_contributes["59"] = vat_amt
        if grid in wage_contributes:
            items.append(
                VatGridDetailItem(
                    document_id=None,
                    supplier_or_customer=M_(
                        "Wage redistribution — management-fee VAT",
                        fr="Ventilation rémunérations — TVA frais de gestion",
                    ),
                    document_number="",
                    document_type="",
                    document_date="",
                    entry_date=wrow["entry_date"] or "",
                    journal_entry_id=wrow["entry_id"],
                    vat_rate=Decimal("0.21"),
                    base_amount=base,
                    vat_amount=vat_amt,
                    grid_contribution=wage_contributes[grid],
                    source="wage_vat",
                )
            )

    items.sort(key=lambda x: x.entry_date)
    return items


@dataclass(frozen=True)
class VatDetailLine:
    """One allocated document contributing VAT in a period."""

    document_id: str
    supplier_or_customer: str
    document_number: str
    document_date: str
    tx_date: str
    base_amount: Decimal
    vat_amount: Decimal
    direction: str  # "output" (money in) or "input" (money out)


def vat_detail(
    conn: Connection,
    year: int,
    period: int,
    period_type: str = "quarter",
) -> list[VatDetailLine]:
    """Return documents with VAT allocated to bank transactions in the period.

    Direction is determined by the bank transaction sign: negative amounts
    (money out) are purchases → input VAT; positive (money in) are sales →
    output VAT.
    """
    start_date, end_date = _get_period_dates(year, period, period_type)

    rows = conn.execute(
        "SELECT d.id AS document_id, d.supplier_or_customer, "
        "d.document_number, d.document_date, "
        "d.amount_excl_vat, d.vat_amount, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency, "
        "bt.tx_date, bt.amount AS tx_amount, bt.id AS bt_id "
        "FROM allocations a "
        "JOIN documents d ON a.document_id = d.id "
        "JOIN bank_transactions bt ON a.bank_transaction_id = bt.id "
        "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.vat_amount IS NOT NULL "
        "AND d.vat_amount != '0' AND d.vat_amount != '0.00' "
        "UNION ALL "
        "SELECT d.id AS document_id, d.supplier_or_customer, "
        "d.document_number, d.document_date, "
        "d.amount_excl_vat, d.vat_amount, "
        "a.allocated_amount, d.amount_incl_vat, bt.currency AS bank_currency, "
        "bt.tx_date, bt.amount AS tx_amount, bt.id AS bt_id "
        "FROM allocations a "
        "JOIN documents d ON a.document_id = d.id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.source_bank_transaction_id = a.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = iv.bank_transaction_id "
        "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.vat_amount IS NOT NULL "
        "AND d.vat_amount != '0' AND d.vat_amount != '0.00'",
        (start_date, end_date, start_date, end_date),
    ).fetchall()

    seen: set[tuple] = set()
    result: list[VatDetailLine] = []
    for row in rows:
        doc_id = row["document_id"]
        # Dedup by (bank_tx, document) to count implied entries separately
        key = (row["bt_id"], doc_id)
        if key in seen:
            continue
        seen.add(key)

        proportion = _fx_eur_proportion(
            row["allocated_amount"],
            row["amount_incl_vat"],
            row["bank_currency"],
            conn=conn,
            rate_date=row["document_date"],
            context=f"doc={doc_id} bt={row['bt_id']}",
        )
        base = (Decimal(row["amount_excl_vat"] or "0") * proportion).quantize(Decimal("0.01"))
        vat_amt = (Decimal(row["vat_amount"] or "0") * proportion).quantize(Decimal("0.01"))
        tx_amount = Decimal(row["tx_amount"] or "0")
        direction = "output" if tx_amount > 0 else "input"

        result.append(
            VatDetailLine(
                document_id=doc_id,
                supplier_or_customer=row["supplier_or_customer"] or "",
                document_number=row["document_number"] or "",
                document_date=row["document_date"] or "",
                tx_date=row["tx_date"] or "",
                base_amount=base,
                vat_amount=vat_amt,
                direction=direction,
            )
        )

    result.sort(key=lambda ln: (ln.direction, ln.tx_date))
    return result


def _quarter_label(date_str: str) -> str:
    """Return 'YYYY-QN' for a date string."""
    parts = date_str.split("-")
    year = parts[0]
    month = int(parts[1])
    q = (month - 1) // 3 + 1
    return f"{year}-Q{q}"


@dataclass(frozen=True)
class VatDateDiscrepancy:
    """Document where the invoice date falls in a different quarter than the bank tx date."""

    document_id: str
    supplier_or_customer: str
    document_number: str
    document_date: str
    tx_date: str
    vat_amount: Decimal
    doc_quarter: str
    tx_quarter: str
    quarter_gap: int


def vat_date_discrepancies(
    conn: Connection,
    year: int,
    period: int,
    period_type: str = "quarter",
) -> list[VatDateDiscrepancy]:
    """Find documents where the document date is in a different quarter than the bank tx date."""
    start_date, end_date = _get_period_dates(year, period, period_type)

    rows = conn.execute(
        "SELECT d.id, d.supplier_or_customer, d.document_number, "
        "d.document_date, d.vat_amount, bt.tx_date, bt.id AS bt_id "
        "FROM allocations a "
        "JOIN documents d ON a.document_id = d.id "
        "JOIN bank_transactions bt ON a.bank_transaction_id = bt.id "
        "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.vat_amount IS NOT NULL "
        "AND d.vat_amount != '0' AND d.vat_amount != '0.00' "
        "UNION ALL "
        "SELECT d.id, d.supplier_or_customer, d.document_number, "
        "d.document_date, d.vat_amount, bt.tx_date, bt.id AS bt_id "
        "FROM allocations a "
        "JOIN documents d ON a.document_id = d.id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.source_bank_transaction_id = a.bank_transaction_id "
        "JOIN bank_transactions bt ON bt.id = iv.bank_transaction_id "
        "WHERE bt.tx_date >= ? AND bt.tx_date <= ? "
        "AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0 "
        "AND d.vat_amount IS NOT NULL "
        "AND d.vat_amount != '0' AND d.vat_amount != '0.00'",
        (start_date, end_date, start_date, end_date),
    ).fetchall()

    seen: set[tuple] = set()
    result: list[VatDateDiscrepancy] = []
    for row in rows:
        doc_id = row["id"]
        key = (row["bt_id"], doc_id)
        if key in seen:
            continue
        seen.add(key)

        doc_date = row["document_date"] or ""
        tx_date = row["tx_date"] or ""
        if not doc_date or not tx_date:
            continue

        doc_q = _quarter_label(doc_date)
        tx_q = _quarter_label(tx_date)

        if doc_q != tx_q:
            tx_y, tx_qn = int(tx_q[:4]), int(tx_q[-1])
            doc_y, doc_qn = int(doc_q[:4]), int(doc_q[-1])
            gap = (tx_y * 4 + tx_qn) - (doc_y * 4 + doc_qn)
            result.append(
                VatDateDiscrepancy(
                    document_id=doc_id,
                    supplier_or_customer=row["supplier_or_customer"] or "",
                    document_number=row["document_number"] or "",
                    document_date=doc_date,
                    tx_date=tx_date,
                    vat_amount=Decimal(str(row["vat_amount"] or "0")),
                    doc_quarter=doc_q,
                    tx_quarter=tx_q,
                    quarter_gap=gap,
                )
            )

    result.sort(key=lambda d: (d.tx_date, d.document_date))
    return result


def _audit_submission(conn, username, submission_id, previous, fields, reason):
    from komptine.audit import log_audit

    changes = {
        key: {"old": previous[key] if previous else None, "new": value}
        for key, value in fields.items()
    }
    changes["reason"] = {"new": reason}
    try:
        log_audit(
            conn,
            username or getpass.getuser(),
            "update" if previous else "create",
            "vat_submission",
            submission_id,
            changes,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def import_submission(
    conn: Connection,
    json_path: Path,
    *,
    username: str | None = None,
) -> int:
    """Import a filed VAT submission from a JSON file.

    Expected format:
    {
        "year": 2025,
        "period": 1,
        "period_type": "quarter",
        "submission_date": "2025-04-20",
        "grids": {"01": "1234.56", ...},
        "amount_due": "500.00",
        "reference": "INTERVAT-REF"
    }

    Returns the submission ID.  A quarter that holds only the
    explicitly-not-filed marker (:func:`submission_is_filed`) takes the return
    in the marker's place, under the marker's id, as a quarter with no row
    would take it; a quarter already filed refuses it.  A return with grids
    needs its ``submission_date``: an undated filed row counts as filed in
    time, so a late return recorded without its date would read as deducted
    in time.
    """
    data = json.loads(json_path.read_text(encoding="utf-8"))

    required = ("year", "period", "period_type", "submission_date", "grids")
    for key in required:
        if key not in data:
            msg = f"Missing required field: {key}"
            raise ValidationError(msg)

    from komptine.vat_filing import refuse_submission_write
    from komptine.year_close import check_year_closed_for_date

    if not (data["submission_date"] or "").strip() and not data["grids"]:
        month = int(data["period"]) * (3 if data["period_type"] == "quarter" else 1)
        check_year_closed_for_date(conn, f"{data['year']}-{month:02d}-28")
    refuse_submission_write(conn, data["year"], data["period"], data["period_type"])

    period_label = f"{data['year']}-{data['period_type'][0].upper()}{data['period']}"
    grids = _normalize_grid_keys(data["grids"])
    if grids and not (data["submission_date"] or "").strip():
        msg = f"{period_label}: a filed return's grids need its submission_date"
        raise ValidationError(msg)
    grid_data = json.dumps(grids)

    existing = conn.execute(
        "SELECT * FROM vat_submissions WHERE year = ? AND period = ? AND period_type = ?",
        (data["year"], data["period"], data["period_type"]),
    ).fetchone()
    fields = {
        "submission_date": data["submission_date"],
        "grid_data": grid_data,
        "amount_due": data.get("amount_due"),
        "reference": data.get("reference"),
        "notes": data.get("notes"),
    }
    reason = data.get("notes") or "Import external VAT submission record"
    if existing is not None and not submission_is_filed(
        existing["grid_data"], submission_date=existing["submission_date"]
    ):
        cursor = conn.execute(
            "UPDATE vat_submissions SET submission_date = ?, grid_data = ?, "
            "amount_due = ?, reference = ?, notes = ? WHERE id = ? "
            "AND grid_data IS ? AND submission_date IS ?",
            (*fields.values(), existing["id"], existing["grid_data"], existing["submission_date"]),
        )
        if cursor.rowcount != 1:
            raise ValidationError(f"Submission changed for {period_label}")
        _audit_submission(conn, username, existing["id"], existing, fields, reason)
        return existing["id"]

    try:
        cursor = conn.execute(
            "INSERT INTO vat_submissions "
            "(year, period, period_type, submission_date, grid_data, "
            "amount_due, reference, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                data["year"],
                data["period"],
                data["period_type"],
                data["submission_date"],
                grid_data,
                data.get("amount_due"),
                data.get("reference"),
                data.get("notes"),
            ),
        )
    except IntegrityError as e:
        msg = f"Submission already exists for {period_label}"
        raise ValidationError(msg) from e
    _audit_submission(conn, username, cursor.lastrowid, None, fields, reason)
    return cursor.lastrowid


_FR_QUARTER_RE = re.compile(
    r"^(?P<n>\d+)(?:er|e|ème|eme|ème)\s+trimestre\s+(?P<y>\d{4})$",
    re.IGNORECASE,
)


def _parse_fr_period(label: str) -> tuple[int, int]:
    """Parse a French quarterly label like ``4ème trimestre 2021`` → (2021, 4)."""
    m = _FR_QUARTER_RE.match(label.strip())
    if m is None:
        msg = f"Unrecognised period label: {label!r}"
        raise ValidationError(msg)
    return int(m.group("y")), int(m.group("n"))


def _parse_be_decimal(s: str) -> Decimal:
    """Parse a Belgian-formatted decimal string (``12.345,67``) → Decimal.

    Empty strings → Decimal(0). The thousand separator is ``.`` and the
    decimal separator is ``,``.
    """
    s = (s or "").strip()
    if not s:
        return Decimal("0")
    # Remove thousand separators (dots) and convert comma → dot
    return Decimal(s.replace(".", "").replace(",", "."))


@dataclass(frozen=True)
class SubmissionImportResult:
    """Result of importing a VAT submissions CSV."""

    inserted: int
    updated: int
    skipped: int
    warnings: list[str]


def import_submissions_csv(
    conn: Connection,
    csv_path: Path,
    company_filter: str | None = None,
) -> SubmissionImportResult:
    """Import filed VAT submissions from the multi-company declarations CSV.

    Expected header: ``Société;Période;Grille 0;Grille 3;...;Grille 88``.
    Periods are quarterly French labels (``4ème trimestre 2020``).  Amounts
    use Belgian formatting (``12.345,67``).

    If ``company_filter`` is provided, only rows whose ``Société`` column
    equals it (case-insensitive) are imported.  Existing submissions for
    the same (year, period, period_type) are updated in place — the CSV
    is treated as the authoritative latest version.

    The submission date is the last day of the period.
    """
    from komptine.vat_filing import refuse_submission_write

    inserted = 0
    updated = 0
    skipped = 0
    warnings: list[str] = []

    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        if reader.fieldnames is None or "Période" not in reader.fieldnames:
            msg = f"CSV is missing the 'Période' header: {reader.fieldnames!r}"
            raise ValidationError(msg)

        grid_fields = [f for f in reader.fieldnames if f.startswith("Grille")]

        for row in reader:
            company = (row.get("Société") or "").strip()
            if company_filter and company.lower() != company_filter.lower():
                skipped += 1
                continue

            period_label = (row.get("Période") or "").strip()
            try:
                year, period = _parse_fr_period(period_label)
            except ValidationError as e:
                warnings.append(str(e))
                skipped += 1
                continue

            grids: dict[str, str] = {}
            for col in grid_fields:
                # "Grille 71" → "71"
                code = col.split(None, 1)[1].strip().zfill(2)
                cell = (row.get(col) or "").strip()
                if cell:  # an entered zero is kept: a blank cell is not a recorded 0
                    grids[code] = str(_parse_be_decimal(cell))

            sub_date = _end_of_quarter(year, period)
            refuse_submission_write(conn, year, period, "quarter")

            existing = conn.execute(
                "SELECT id FROM vat_submissions "
                "WHERE year = ? AND period = ? AND period_type = 'quarter'",
                (year, period),
            ).fetchone()

            if existing:
                conn.execute(
                    "UPDATE vat_submissions SET grid_data = ?, submission_date = ? WHERE id = ?",
                    (json.dumps(grids), sub_date, existing["id"]),
                )
                updated += 1
            else:
                conn.execute(
                    "INSERT INTO vat_submissions "
                    "(year, period, period_type, submission_date, grid_data) "
                    "VALUES (?, ?, 'quarter', ?, ?)",
                    (year, period, sub_date, json.dumps(grids)),
                )
                inserted += 1

    conn.commit()
    return SubmissionImportResult(
        inserted=inserted, updated=updated, skipped=skipped, warnings=warnings
    )


def _end_of_quarter(year: int, quarter: int) -> str:
    """Return the last day of a given quarter as ``YYYY-MM-DD``."""
    end_md = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[quarter]
    return f"{year}-{end_md}"


def update_submission(
    conn: Connection,
    year: int,
    period: int,
    grids: dict[str, str] | None = None,
    submission_date: str | None = None,
    notes: str | None = None,
    period_type: str = "quarter",
    *,
    username: str | None = None,
) -> None:
    """Edit an existing filed VAT submission.

    Any of ``grids``, ``submission_date``, ``notes`` may be supplied.  At
    least one must be non-None.  Unset keys in ``grids`` are not removed —
    the dict is merged over the stored grid_data, read like every reader
    reads it (:func:`parse_submission_grids`: the not-filed marker, or an
    unreadable value, holds no grids).  A row that is not filed
    (:func:`submission_is_filed`) becomes filed only with its
    ``submission_date``: an undated filed row counts as filed in time, so a
    late return recorded without its date would read as deducted in time.
    """
    from komptine.vat_filing import refuse_submission_write
    from komptine.year_close import check_year_closed_for_date

    refuse_submission_write(conn, year, period, period_type)

    label = f"{year}-{period_type[0].upper()}{period}"
    row = conn.execute(
        "SELECT id, grid_data, submission_date, notes FROM vat_submissions "
        "WHERE year = ? AND period = ? AND period_type = ?",
        (year, period, period_type),
    ).fetchone()
    if row is None:
        msg = f"No submission for {label}"
        raise KomptineError(msg)

    if grids is None and submission_date is None and notes is None:
        raise ValidationError("update_submission requires at least one change")

    new_grids = _normalize_grid_keys(parse_submission_grids(row["grid_data"]))
    if grids:
        new_grids.update({k.zfill(2): str(v) for k, v in grids.items()})
    new_grid_data = json.dumps(_normalize_grid_keys(new_grids))
    new_date = submission_date if submission_date is not None else row["submission_date"]

    if not (new_date or "").strip():
        month = period * (3 if period_type == "quarter" else 1)
        check_year_closed_for_date(conn, f"{year}-{month:02d}-28")
        if new_grids:
            raise ValidationError(
                f"{label}: give its submission_date with the filed return's grids"
            )

    fields = {
        "grid_data": new_grid_data,
        "submission_date": new_date,
        "notes": notes if notes is not None else row["notes"],
    }
    cursor = conn.execute(
        "UPDATE vat_submissions SET grid_data = ?, submission_date = ?, notes = ? WHERE id = ? "
        "AND grid_data IS ? AND submission_date IS ? AND notes IS ?",
        (*fields.values(), row["id"], row["grid_data"], row["submission_date"], row["notes"]),
    )
    if cursor.rowcount != 1:
        raise ValidationError(f"Submission changed for {label}")
    _audit_submission(
        conn, username, row["id"], row, fields, notes or "Correct external VAT submission record"
    )


@dataclass(frozen=True)
class ReconciliationRow:
    """One period of the cumulative reconciliation report."""

    year: int
    period: int
    period_type: str
    submitted_net: Decimal | None
    submitted_pay: Decimal | None
    submitted_recover: Decimal | None
    computed_net: Decimal
    computed_pay: Decimal
    computed_recover: Decimal
    period_delta: Decimal | None
    cumulative_submitted: Decimal
    cumulative_computed: Decimal
    cumulative_delta: Decimal


def _iter_quarters(
    year_from: int,
    q_from: int,
    year_to: int,
    q_to: int,
) -> list[tuple[int, int]]:
    """Generate (year, quarter) tuples for a range inclusive; the end year is checked."""
    check_vat_year(year_to)
    result = []
    y, q = year_from, q_from
    while (y, q) <= (year_to, q_to):
        result.append((y, q))
        q += 1
        if q > 4:
            q = 1
            y += 1
    return result


def reconciliation_summary(
    conn: Connection,
    year_from: int | None = None,
    year_to: int | None = None,
    period_type: str = "quarter",
    *,
    _cache: dict | None = None,
) -> list[ReconciliationRow]:
    """Return per-period computed-vs-submitted VAT with running cumulative totals.

    Enumerates every quarter in the range.  ``computed_net`` is derived from
    allocated documents (output VAT − input VAT via bank transaction sign).
    ``submitted_net`` comes from filed VAT submissions when available.

    ``_cache`` is shared with ``compute_vat_return`` so the per-line
    deductibility map is resolved once for the whole range, not per quarter;
    the caller can pass the same dict on to its own ``compute_vat_return``
    calls.
    """
    if period_type not in _PERIODS_PER_YEAR:
        raise ValidationError(f"period_type {period_type!r}: 'quarter' or 'month'")
    for bound in (year_from, year_to):
        if bound is not None:
            check_vat_year(bound)
    if _cache is None:
        _cache = {}

    # Determine range: earliest submission or allocation → current quarter
    first_sub = conn.execute(
        "SELECT MIN(year * 10 + period) AS k, "
        "       MIN(year) AS y, period AS q "
        "FROM vat_submissions WHERE period_type = ? "
        "ORDER BY k LIMIT 1",
        (period_type,),
    ).fetchone()

    first_tx = conn.execute(
        "SELECT MIN(bt.tx_date) FROM allocations a "
        "JOIN bank_transactions bt ON a.bank_transaction_id = bt.id"
    ).fetchone()

    candidates: list[tuple[int, int]] = []
    if first_sub and first_sub["y"]:
        candidates.append((first_sub["y"], first_sub["q"]))
    if first_tx and first_tx[0]:
        d = datetime.date.fromisoformat(first_tx[0])
        candidates.append((d.year, (d.month - 1) // 3 + 1))

    if not candidates:
        return []

    start_y, start_q = min(candidates)
    if year_from is not None and year_from >= start_y:
        start_y, start_q = year_from, 1

    today = datetime.date.today()
    end_y = year_to if year_to is not None else today.year
    end_q = 4 if year_to is not None else (today.month - 1) // 3 + 1

    # Load all submissions into a lookup
    sub_rows = conn.execute(
        "SELECT year, period, submission_date, grid_data "
        "FROM vat_submissions "
        "WHERE period_type = ? ORDER BY year, period",
        (period_type,),
    ).fetchall()
    submissions: dict[tuple[int, int], tuple[Decimal, Decimal, Decimal]] = {}
    for r in sub_rows:
        if not submission_is_filed(r["grid_data"], submission_date=r["submission_date"]):
            # Explicitly-not-filed marker row: the period must report
            # submitted_net=None ("never filed"), not a phantom 0-filing.
            # A filed nil return reports its zeros.  period_delta is
            # unchanged either way.
            continue
        grids = _normalize_grid_keys(parse_submission_grids(r["grid_data"]))
        net = Decimal(grids.get("71", "0")) - Decimal(grids.get("72", "0"))
        pay = Decimal(grids.get("54", "0"))
        recover = Decimal(grids.get("59", "0"))
        submissions[(r["year"], r["period"])] = (net, pay, recover)

    cum_sub = Decimal("0")
    cum_comp = Decimal("0")
    results: list[ReconciliationRow] = []

    for y, q in _iter_quarters(start_y, start_q, end_y, end_q):
        # Derive the computed side from the grid-faithful engine — the same
        # compute_vat_return() that produces filed INTERVAT returns and the
        # dashboard's per-grid detail — so the summary net equals grid 71 − 72
        # exactly and the two views on the reconciliation page agree.
        #
        # A proxy splitting input/output by bank-transaction sign on the
        # document header vat_amount would apply no deductibility cap, no
        # reverse-charge self-assessment (55/56/59) and no wage-redistribution
        # VAT, and could overstate the computed net due and the headline
        # computed-vs-filed gap.
        computed_grids = compute_vat_return(conn, y, q, period_type, _cache=_cache).grids
        output_vat = computed_grids.get("54", Decimal("0"))
        input_vat = computed_grids.get("59", Decimal("0"))
        computed_net = computed_grids.get("71", Decimal("0")) - computed_grids.get(
            "72", Decimal("0")
        )

        sub = submissions.get((y, q))

        if sub is not None:
            submitted_net, submitted_pay, submitted_recover = sub
            period_delta = computed_net - submitted_net
            cum_sub += submitted_net
        else:
            submitted_net = None
            submitted_pay = None
            submitted_recover = None
            period_delta = computed_net

        cum_comp += computed_net

        results.append(
            ReconciliationRow(
                year=y,
                period=q,
                period_type=period_type,
                submitted_net=submitted_net,
                submitted_pay=submitted_pay,
                submitted_recover=submitted_recover,
                computed_net=computed_net,
                computed_pay=output_vat,
                computed_recover=input_vat,
                period_delta=period_delta,
                cumulative_submitted=cum_sub,
                cumulative_computed=cum_comp,
                cumulative_delta=cum_comp - cum_sub,
            )
        )

    return results


def reconcile(
    conn: Connection,
    year: int,
    period: int,
    period_type: str = "quarter",
) -> VatReconciliation:
    """Compare computed VAT return against filed submission."""
    computed = compute_vat_return(conn, year, period, period_type)

    row = conn.execute(
        "SELECT submission_date, grid_data FROM vat_submissions "
        "WHERE year = ? AND period = ? AND period_type = ?",
        (year, period, period_type),
    ).fetchone()

    # The not-filed marker row means the same as no row: nothing was filed.
    # A filed nil return reconciles against its zeros.
    if row is None or not submission_is_filed(
        row["grid_data"], submission_date=row["submission_date"]
    ):
        msg = f"No filed submission for {year}-{period_type[0].upper()}{period}"
        raise KomptineError(msg)

    filed_grids_raw = _normalize_grid_keys(parse_submission_grids(row["grid_data"]))
    filed: dict[str, Decimal] = {g: Decimal(filed_grids_raw.get(g, "0")) for g in ALL_GRIDS}

    deltas: dict[str, Decimal] = {}
    has_significant = False
    for grid in ALL_GRIDS:
        delta = computed.grids.get(grid, Decimal("0")) - filed.get(grid, Decimal("0"))
        deltas[grid] = delta
        if abs(delta) > Decimal("0.01"):
            has_significant = True

    return VatReconciliation(
        year=year,
        period=period,
        period_type=period_type,
        computed=computed.grids,
        filed=filed,
        deltas=deltas,
        has_significant_deltas=has_significant,
    )


@dataclass(frozen=True)
class VatBalanceTrendRow:
    """One quarter's net VAT balance decomposed into accruals and payments."""

    year: int
    period: int
    accrual: Decimal
    payment: Decimal
    balance: Decimal


def vat_balance_trend(
    conn: Connection,
) -> list[VatBalanceTrendRow]:
    """Return per-quarter net VAT balance decomposed into accruals and payments.

    'accrual' = synthetic VAT derived from document VAT lines (via
    vat_expansion_adjustments).  Positive = net receivable, negative = net
    payable.
    'payment' = real journal entries booked to 411 or 451.
    """
    import datetime

    from komptine.journal import vat_expansion_adjustments

    first_tx = conn.execute(
        "SELECT MIN(bt.tx_date) FROM allocations a "
        "JOIN bank_transactions bt ON a.bank_transaction_id = bt.id"
    ).fetchone()

    if not first_tx or not first_tx[0]:
        return []

    d = datetime.date.fromisoformat(first_tx[0])
    start_y, start_q = d.year, (d.month - 1) // 3 + 1
    today = datetime.date.today()
    end_y = today.year
    end_q = (today.month - 1) // 3 + 1

    running = Decimal("0")
    results: list[VatBalanceTrendRow] = []

    for y, q in _iter_quarters(start_y, start_q, end_y, end_q):
        start_date, end_date = _quarter_dates(y, q)

        _, d411, c411, *_ = vat_expansion_adjustments(
            conn,
            from_date=start_date,
            to_date=end_date,
            exclude_ouv=True,
        )
        accrual = d411 - c411

        payment = Decimal("0")
        for row in conn.execute(
            "SELECT jel.debit, jel.credit "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON jel.entry_id = je.id "
            "WHERE je.entry_date >= ? AND je.entry_date <= ? "
            "AND jel.account_code IN ('411', '451') "
            "AND je.journal_code != 'OUV'",
            (start_date, end_date),
        ).fetchall():
            payment += Decimal(row["debit"]) - Decimal(row["credit"])

        running += accrual + payment

        results.append(
            VatBalanceTrendRow(
                year=y,
                period=q,
                accrual=accrual,
                payment=payment,
                balance=running,
            )
        )

    return results


# --- Deduction time-bar (art. 4 AR n°3) -------------------------------------
#
# The right to deduct input VAT arises at chargeability and must be *exercised*
# in a return filed before the end of the third calendar year following that.
# Two dates therefore govern every invoice, and neither is the document's age:
# the chargeability year (which fixes the deadline) and the filing date of the
# return that actually carried the deduction.  A deduction may legitimately be
# booked into a much later period — a return may carry deductions of invoices
# two or three years old — but booking it late does not extend the window:
# past the deadline the deduction is simply out of time.

DEDUCTION_WINDOW_YEARS = 3

#: Per-document time-bar states.  A/B/C/D describe a deduction the accountant's
#: journal recorded; E is a deliberate non-deduction; UNKNOWN means no journal
#: fact reached this document at all (see ``accountant_journal_bookings``).
TIMEBAR_STATES: dict[str, str] = {
    "A": M_(
        "Deduction linked to a recorded filing, no lateness established",
        fr="Déduction reliée à un dépôt enregistré, sans dépassement établi",
    ),
    "GRID_59_UNCONFIRMED": M_(
        "VAT in the journal · grid 59 missing or zero, deduction to reconcile",
        fr="TVA au journal · grille 59 absente ou nulle, déduction à rapprocher",
    ),
    "TIMING_UNKNOWN": M_(
        "Deduction on a quarter filed monthly · month of filing to check",
        fr="Déduction sur un trimestre déposé mensuellement · mois du dépôt à vérifier",
    ),
    "B": M_(
        "Deduction linked to a filing recorded after the deadline",
        fr="Déduction reliée à un dépôt enregistré après l’échéance",
    ),
    "C": M_(
        "Period without a recorded filing, deduction to check within the time limit",
        fr="Période sans dépôt enregistré, déduction à vérifier dans le délai",
    ),
    "D": M_(
        "Period without a recorded filing, ordinary time limit expired",
        fr="Période sans dépôt enregistré, délai ordinaire expiré",
    ),
    "E": M_("VAT booked as non-deductible", fr="TVA comptabilisée comme non déductible"),
    "UNKNOWN": M_(
        "No journal entry identified, or quarter partly filed",
        fr="Aucune écriture de journal identifiée, ou trimestre déposé en partie",
    ),
}

#: No return is known to have claimed the VAT of these.
_UNCLAIMED_STATES = ("C", "D", "E", "UNKNOWN")


def deduction_deadline(chargeability_year: int) -> str:
    """The deduction lapses at the end of the 3rd calendar year after chargeability."""
    return f"{chargeability_year + DEDUCTION_WINDOW_YEARS}-12-31"


def window_status(deadline_iso: str, today) -> tuple[int, str]:
    """Days left until *deadline_iso* and one of open / closing_soon / expired."""
    import datetime

    days_left = (datetime.date.fromisoformat(deadline_iso) - today).days
    if days_left < 0:
        return days_left, "expired"
    if days_left <= 365:
        return days_left, "closing_soon"
    return days_left, "open"


@dataclass(frozen=True)
class TimebarDocument:
    """One document's input-VAT time-bar position.

    ``vat_amount`` is the document's whole VAT where a return claimed it. Otherwise it is what
    can still be claimed or lost: the VAT its entries put on 411 (:func:`_vat_on_411`), or the
    whole VAT when no entry says.
    """

    document_id: str
    document_date: str | None
    supplier_or_customer: str | None
    document_number: str | None
    vat_amount: Decimal
    state: str
    chargeability_year: int | None
    deadline: str | None
    days_left: int | None
    window: str | None  # open / closing_soon / expired
    claimed_period: str | None  # the return period the journal booked it into
    filed_on: str | None  # that return's SPF filing date, when filed
    own_period: str | None  # the quarter the document's own date falls in
    own_period_filed: bool | None  # was a return filed for that quarter? (None = undated doc)
    allocated: bool  # linked to a bank tx (allocations) or an entry (entry_document_links)

    deducted_vat: Decimal | None = None
    # Its VAT on 411 per account booked, empty when no entry says.
    deductible_by_account: tuple[tuple[str, Decimal], ...] = ()

    @property
    def actionable(self) -> bool:
        """Whether a réclamation could still change this document's position.

        True for an unresolved position (``UNKNOWN``) or a deliberate
        non-deduction (``E``) whose window has not closed, and for ``C``.  A
        closed window makes the question moot whatever the state.
        """
        return self.window != "expired" and self.state in {"C", "E", "UNKNOWN"}

    @property
    def counted(self) -> bool:
        """Whether this document's VAT belongs in headline totals.

        States A–E rest on a journal fact — the accountant booked the pièce, so
        its VAT is real whatever komptine's matching state.  ``UNKNOWN`` documents
        carry no evidence beyond their own presence, and the standing rule is
        that VAT is never tallied from mere document presence (a document store
        can hold many never-paid candidates): only bank-allocated ones count;
        the rest are listed separately as presence-only, never summed into a
        headline figure.
        """
        return self.state != "UNKNOWN" or self.allocated


@dataclass(frozen=True)
class TimebarPeriodCoverage:
    """How much of one filed period's grid 59 the journal archive accounts for."""

    period: str
    filed_on: str | None
    submitted_grid_59: Decimal
    archive_deducted: Decimal
    archive_bookings: int

    @property
    def unaccounted(self) -> Decimal:
        """Submitted input VAT the archive cannot explain (0 when fully covered)."""
        gap = self.submitted_grid_59 - self.archive_deducted
        return gap if gap > Decimal("0") else Decimal("0")


@dataclass(frozen=True)
class TimebarReport:
    """Per-document time-bar states plus the archive's coverage of filed returns."""

    documents: list[TimebarDocument]
    coverage: list[TimebarPeriodCoverage]

    def totals(self) -> dict[str, tuple[int, Decimal]]:
        """(count, VAT) per state over counted documents, every state present.

        Presence-only documents (``UNKNOWN`` without a bank allocation — see
        :attr:`TimebarDocument.counted`) are excluded here and reported by
        :meth:`presence_only_by_window` instead, so a headline total can never
        be inflated by unmatched candidates.
        """
        out = {k: [0, Decimal("0")] for k in TIMEBAR_STATES}
        for d in self.documents:
            if not d.counted:
                continue
            out[d.state][0] += 1
            out[d.state][1] += d.vat_amount
        return {k: (v[0], v[1]) for k, v in out.items()}

    def totals_by_window(self) -> dict[str, dict[str, tuple[int, Decimal]]]:
        """(count, VAT) per state over counted documents, open vs expired windows.

        The split is what makes ``UNKNOWN`` and ``E`` actionable: the deduction
        window is knowable from the document's own date even when nothing is
        known about whether the VAT was ever claimed.  Presence-only documents
        are excluded (see :meth:`totals`).
        """
        out: dict[str, dict[str, list]] = {
            k: {"open": [0, Decimal("0")], "expired": [0, Decimal("0")]} for k in TIMEBAR_STATES
        }
        for d in self.documents:
            if not d.counted:
                continue
            bucket = "expired" if d.window == "expired" else "open"
            out[d.state][bucket][0] += 1
            out[d.state][bucket][1] += d.vat_amount
        return {
            state: {w: (v[0], v[1]) for w, v in windows.items()} for state, windows in out.items()
        }

    def presence_only_by_window(self) -> dict[str, tuple[int, Decimal]]:
        """(count, VAT) of NOT-counted documents, open vs expired windows.

        ``UNKNOWN`` documents with no bank allocation: their VAT exists only as
        a claim on a document nobody paid through the ledger, so it is listed
        here — examinable, never summed into the states table.
        """
        out: dict[str, list] = {"open": [0, Decimal("0")], "expired": [0, Decimal("0")]}
        for d in self.documents:
            if d.counted:
                continue
            bucket = "expired" if d.window == "expired" else "open"
            out[bucket][0] += 1
            out[bucket][1] += d.vat_amount
        return {w: (v[0], v[1]) for w, v in out.items()}

    def unresolved_in_window(self) -> list[TimebarDocument]:
        """``UNKNOWN`` documents whose window is still open — worth establishing.

        These are NOT "reclaimable" on their own: the treatment is unknown, so
        the VAT may already sit in a filed return whose journal komptine lacks (see
        :attr:`TimebarReport.coverage`).  ``own_period_filed`` flags that risk per
        document.  Presence-only documents (``allocated`` False) are included —
        examinable — but must never be summed with the counted ones.
        """
        return sorted(
            (d for d in self.documents if d.state == "UNKNOWN" and d.window != "expired"),
            key=lambda d: -d.vat_amount,
        )

    def non_deducted_in_window(self) -> list[TimebarDocument]:
        """``E`` documents still inside the window — the decision can be revisited."""
        return sorted(
            (d for d in self.documents if d.state == "E" and d.window != "expired"),
            key=lambda d: -d.vat_amount,
        )

    def at_risk(self) -> list[TimebarDocument]:
        """State B — deducted out of time, so the deduction can be refused."""
        return [d for d in self.documents if d.state == "B"]

    def lost(self) -> list[TimebarDocument]:
        """State D — never submitted and the window has closed."""
        return [d for d in self.documents if d.state == "D"]

    @property
    def unaccounted_total(self) -> Decimal:
        """Filed input VAT across all periods that the archive cannot explain."""
        return sum((c.unaccounted for c in self.coverage), Decimal("0"))


def _canonical_copies(conn: Connection, rows: list, parents=None):
    """One row per pièce plus the map from every copy to it.

    Returns ``(rows, canonical_of)`` — the kept rows, and every live copy's id
    mapped to the row that represents its pièce.

    komptine holds the same invoice several times (a re-scan, the accountant's
    export, a second scan) linked by ``duplicate_of``.  The time-bar does not pick
    the chain's *original* (``duplicate_of IS NULL``): the original is not
    necessarily the copy the bank paid, and the pièce would vanish from the
    report — the original carries no allocation, the allocated copy would be
    filtered out, and its input VAT with it.

    The canonical copy is **whichever one is matched to a bank transaction or a
    journal entry** — that is what makes it the company's purchase in the first
    place.  Where a chain has several such copies they are all kept: such a
    chain bundles *different* invoices (several annual premiums of one sender,
    each with its own payment, or several invoices of one sender), so
    dropping all but one would
    lose real VAT.  Two copies of a genuinely single pièce cannot both be
    allocated without over-allocating the transaction, which the allocation
    audit already refuses.

    Chains with no allocated copy keep their original, listed as presence-only.
    """
    if not rows:
        return rows, {}
    if parents is None:
        parents = {
            r["id"]: r["duplicate_of"]
            for r in conn.execute(
                "SELECT id, duplicate_of FROM documents "
                "WHERE is_void = 0 AND duplicate_of IS NOT NULL"
            ).fetchall()
        }

    def root(doc_id: str) -> str:
        seen: set[str] = set()
        while doc_id in parents and parents[doc_id] and doc_id not in seen:
            seen.add(doc_id)
            doc_id = parents[doc_id]
        return doc_id

    chains: dict[str, list] = {}
    for r in rows:
        chains.setdefault(root(r["id"]), []).append(r)

    keep: set[str] = set()
    canonical_of: dict[str, str] = {}
    for members in chains.values():
        allocated = [m for m in members if m["allocated"]]
        chosen = allocated or [m for m in members if not m["duplicate_of"]] or members[:1]
        chosen_ids = {m["id"] for m in chosen}
        keep.update(chosen_ids)
        # A dropped copy points at the row that represents its pièce, so a
        # journal booking matched to a re-scan still reaches the row the report
        # shows.  A KEPT row represents itself: where a chain holds several
        # allocated copies they are all displayed, and collapsing them onto the
        # first would move every other row's deduction fact off it — that row
        # would read UNKNOWN while its VAT was counted twice, and surface in
        # :func:`unconfirmed_lost_candidates` as a write-off candidate for VAT
        # the archive says was deducted.
        for m in members:
            canonical_of[m["id"]] = m["id"] if m["id"] in chosen_ids else chosen[0]["id"]
    return [r for r in rows if r["id"] in keep], canonical_of


def _deduction_facts(
    conn: Connection, canonical_of: dict[str, str], *, scoped=False
) -> dict[str, tuple]:
    """Each document's deduction fact, read from the accountant's journal archive.

    The fact is derived, never stored: a stored stamp would have to be propagated
    to whichever copy the reports read, would go stale whenever matching changes,
    and could contradict the archive it comes from. The archive already holds
    everything — ``matched_document_id`` and the booking's deducted VAT and
    period — so the fact is derived here, the way every other komptine figure is.

    Several bookings can claim one document (a re-booking across periods, a
    credit note sharing the invoice reference), so each is resolved to one:
    **a booking that deducted VAT beats one that did not**, then the latest
    ``(year, period, booking_no)`` wins. Facts land on the *canonical* copy of
    the pièce — the row the report shows — because that is not necessarily the
    copy the accountant's number matched.

    Returns ``{document_id: (deducted_vat, period)}``; a document with no booking is
    simply absent, which reads as UNKNOWN.
    """
    scope = " AND matched_document_id IN (SELECT value FROM json_each(?))" if scoped else ""
    facts: dict[str, tuple] = {}
    try:
        rows = conn.execute(
            "SELECT matched_document_id, year, period, booking_no, deducted_vat "
            "FROM accountant_journal_bookings WHERE matched_document_id IS NOT NULL" + scope,
            (json.dumps(list(canonical_of)),) if scoped else (),
        ).fetchall()
    except OperationalError:
        return facts  # archive absent: no journals imported yet
    for r in rows:
        doc_id = canonical_of.get(r["matched_document_id"], r["matched_document_id"])
        try:
            deducted_vat = Decimal(str(r["deducted_vat"] or "0"))
        except (ValueError, ArithmeticError):
            continue
        rank = (
            1 if deducted_vat != 0 else 0,
            str(r["year"] or ""),
            str(r["period"] or ""),
            str(r["booking_no"] or ""),
        )
        previous = facts.get(doc_id)
        if previous is None or rank > previous[0]:
            facts[doc_id] = (rank, deducted_vat, r["period"])
    return {k: (v[1], v[2]) for k, v in facts.items()}


@dataclass(frozen=True)
class FiledQuarter:
    """The returns filed for one quarter: its own quarterly return, or monthly ones."""

    complete: bool  # the quarter's own return, or all three of its monthly returns
    dates: tuple[str | None, ...]  # one accusé per return, including missing dates
    grid_59: Decimal  # grid 59 summed over those returns

    @property
    def supports_journal_deduction(self) -> bool:
        return self.complete and self.grid_59 != 0

    def deduction_state(self, deadline: str | None) -> str:
        if not self.supports_journal_deduction:
            return "GRID_59_UNCONFIRMED"
        # The archive identifies the quarter but cannot identify which month carried an invoice.
        if deadline is None:
            return "A"
        late = [day[:10] > deadline if day else None for day in self.dates]
        if all(late):
            return "B"
        if len(late) > 1 and (any(late) or None in late):
            return "TIMING_UNKNOWN"
        return "A"


def filed_quarters(conn: Connection) -> dict[str, FiledQuarter]:
    """Each quarter with at least one filed return, keyed ``'YYYY-Qn'``.

    The journal archive knows a booking's quarter, not its month, so a monthly
    filer's returns are read per quarter: the quarter is settled by its own
    return or by all three monthly ones (``complete``). With one or two months
    filed, a booking of that quarter may sit in a filed month and must be
    reconciled before it is called unclaimed. Keep the receipt dates separately
    because the booking may belong to any of the filed months.
    """
    returns: dict[str, list[tuple[str, str | None, Decimal]]] = {}
    for r in conn.execute(
        "SELECT year, period, period_type, submission_date, grid_data FROM vat_submissions "
        "WHERE period_type IN ('quarter', 'month')"
    ).fetchall():
        if not submission_is_filed(r["grid_data"], submission_date=r["submission_date"]):
            continue
        quarter = r["period"] if r["period_type"] == "quarter" else (r["period"] + 2) // 3
        grid_59 = Decimal(str(parse_submission_grids(r["grid_data"]).get("59") or "0"))
        filed_on = (r["submission_date"] or "").strip() or None
        returns.setdefault(f"{r['year']}-Q{quarter}", []).append(
            (r["period_type"], filed_on, grid_59)
        )
    out: dict[str, FiledQuarter] = {}
    for key, rows in returns.items():
        own = [row for row in rows if row[0] == "quarter"]
        used = own or rows
        out[key] = FiledQuarter(
            complete=bool(own) or len(rows) == 3,
            dates=tuple(filed_on for _, filed_on, _ in used),
            grid_59=sum((grid_59 for _, _, grid_59 in used), Decimal("0")),
        )
    return out


def vat_timebar_states(conn: Connection, *, today=None) -> TimebarReport:
    """Classify every purchase document's input VAT against the deduction window.

    Read-time only — nothing is written.  Covers the **whole ledger**, not just
    the invoices the accountant's journal reached: a document with no journal
    fact lands in ``UNKNOWN`` rather than being silently omitted, so the report
    can never imply more certainty than the data supports.

    Inputs, and which part of the answer each supplies:

    * ``accountant_journal_bookings`` — whether the accountant deducted the
      VAT and into which return period, derived per document by
      :func:`_deduction_facts`.  The archive is written by the purchase-journal
      parse (:mod:`komptine.accountant_journal`), so it is that parse's reliability that
      bounds A/B/C/D/E.
    * ``vat_submissions`` — whether that return was filed (the shared
      :func:`submission_is_filed` predicate) — plus ``submission_date`` for
      *when*, which is what splits A from B.  These rows carry the SPF accusé,
      so states A and B rest on filing data, not on the journals.
    * ``documents.document_date`` — chargeability, hence the deadline.

    Only purchase-side VAT is classified (:data:`PURCHASE_GRIDS`): the deduction
    window governs input VAT.  Output VAT is bounded by the administration's
    assessment period (art. 81bis CBTVA), a different clock with different
    triggers, and is not folded into these states.  Autoliquidation
    lines (grids 86/87/88) carry ``vat_amount = 0`` by construction, so only
    input VAT (81/82/83) can contribute an amount here.  Purchase credit
    notes enter with their negative VAT so state totals are *net* figures.
    Documents of the payroll entity are excluded: their input VAT is claimed
    through ``wage_redistribution_vat``, never through a return line of their
    own, so classifying them here would double-claim.  A booked document with
    nothing on 411 has no VAT to claim or to lose, and is left out.
    """
    import datetime

    today = today or datetime.date.today()
    quarters = filed_quarters(conn)
    submitted_59 = {k: q.grid_59 for k, q in quarters.items() if q.complete}
    documents, _ = _timebar_documents(conn, today, quarters)
    documents = [d for d in documents if d.vat_amount]

    # Coverage: how much of each filed period's grid 59 the archive explains.
    archive: dict[str, tuple[Decimal, int]] = {}
    try:
        for r in conn.execute(
            f"SELECT period, {sql_money_sum('deducted_vat')} AS vat, COUNT(*) AS n "
            "FROM accountant_journal_bookings WHERE period IS NOT NULL GROUP BY period"
        ).fetchall():
            archive[r["period"]] = (Decimal(str(r["vat"] or "0")), r["n"])
    except (OperationalError, IntegrityError):
        archive = {}  # archive table absent — coverage simply unknown

    coverage: list[TimebarPeriodCoverage] = []
    # submitted_59 holds filed periods only (never-filed rows were skipped
    # above): nothing was submitted on those, so there is nothing to cover.
    for period in sorted(submitted_59):
        vat, n = archive.get(period, (Decimal("0"), 0))
        coverage.append(
            TimebarPeriodCoverage(
                period=period,
                filed_on=max((day for day in quarters[period].dates if day), default=None),
                submitted_grid_59=submitted_59[period].quantize(Decimal("0.01")),
                archive_deducted=vat.quantize(Decimal("0.01")),
                archive_bookings=n,
            )
        )

    return TimebarReport(documents=documents, coverage=coverage)


def _vat_on_411(
    conn: Connection, document_ids: list[str], policy: VatDeductibilityPolicy
) -> dict[str, dict[str, Decimal]]:
    """``{document: {account booked: its VAT on 411}}``, as every report derives it.

    411 holds the part of the VAT each account lets the company deduct (art. 45 CTVA), for the
    part of the document that is booked. The rest is in the cost already (art. 3:14 AR/CSA):
    it can be neither claimed nor lost.

    Only the document's own bank and OD links count. A recurring payment borrowing its VAT
    cannot increase that document's claim. A document whose accounts allow no deduction has
    an empty result. One that no entry takes VAT from (not booked, or an OD outside class 6/7)
    is absent.
    """
    from komptine.journal import _ID_BATCH, _vat_expansion_atoms, expandable_line_entry_ids

    if not document_ids:
        return {}
    pairs = {
        (r["entry_id"], r["document_id"])
        for r in conn.execute(
            "SELECT je.id AS entry_id, a.document_id FROM allocations a "
            "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
            "WHERE a.document_id IN (SELECT value FROM json_each(?)) "
            "UNION ALL SELECT entry_id, document_id FROM entry_document_links "
            "WHERE document_id IN (SELECT value FROM json_each(?))",
            (json.dumps(document_ids),) * 2,
        )
    }
    if not pairs:
        return {}
    # Beyond one batch, reading the whole ledger once takes fewer round trips.
    entries: list[int] | None = sorted({entry for entry, _ in pairs})
    if len(entries) > _ID_BATCH // 3:
        entries = None
    amounts: dict[str, dict[str, Decimal]] = {}
    for atom in _vat_expansion_atoms(conn, None, None, True, entries, policy=policy):
        if (
            atom.vat_account != VAT_WRITE_OFF_RECEIVABLE_ACCOUNT
            or (atom.entry_id, atom.document_id) not in pairs
        ):
            continue
        by_account = amounts.setdefault(atom.document_id, {})
        debit, credit = atom.vat_columns
        account = atom.account_code
        by_account[account] = by_account.get(account, Decimal("0")) + debit - credit
    without = [(entry, doc) for entry, doc in pairs if doc not in amounts]
    if without:
        expandable = set(
            expandable_line_entry_ids(
                conn,
                "entry_id IN (SELECT value FROM json_each(?))",
                [json.dumps([entry for entry, _ in without])],
                owner_account=policy.owner_account,
            )
        )
        amounts.update({doc: {} for entry, doc in without if entry in expandable})
    return amounts


def _timebar_documents(conn, today, quarters, parents=None):
    from komptine.journal import _payroll_entity_id

    payroll_eid = _payroll_entity_id(conn)
    payroll_filter = ""
    payroll_params: list = []
    if payroll_eid is not None:
        payroll_filter = "  AND (d.entity_id IS NULL OR d.entity_id != ?) "
        payroll_params = [payroll_eid]

    scope = ""
    if parents is not None:
        scope = " AND d.id IN (SELECT value FROM json_each(?)) "
        payroll_params.append(json.dumps(list(parents)))

    placeholders = ",".join("?" for _ in PURCHASE_GRIDS)
    rows = conn.execute(
        "SELECT d.id, d.duplicate_of, d.document_date, d.supplier_or_customer, "
        "       d.document_number, "
        f"       {sql_money_sum('v.vat_amount')} AS vat, "
        "       (EXISTS(SELECT 1 FROM allocations a WHERE a.document_id = d.id) "
        "        OR EXISTS(SELECT 1 FROM entry_document_links e "
        "                  WHERE e.document_id = d.id)) AS allocated "
        "FROM documents d JOIN document_vat_lines v ON v.document_id = d.id "
        "WHERE d.is_void = 0 "
        "  AND d.not_invoice_or_assimilated = 0 "
        f"{payroll_filter}{scope}"
        f"  AND v.vat_grid_code IN ({placeholders}) "
        f"GROUP BY d.id HAVING {sql_money_sum('v.vat_amount')} <> 0 "
        "ORDER BY d.document_date, d.id",
        tuple(payroll_params) + tuple(sorted(PURCHASE_GRIDS)),
    ).fetchall()
    rows, canonical_of = _canonical_copies(conn, rows, parents)
    facts = _deduction_facts(conn, canonical_of, scoped=parents is not None)
    policy = load_company_vat_policy(conn)

    documents: list[TimebarDocument] = []
    for r in rows:
        vat = Decimal(str(r["vat"])).quantize(Decimal("0.01"))
        year = None
        date_text = (r["document_date"] or "")[:10]
        # Purchases from periods with 0% input-VAT deductibility (exempt, franchise
        # or non-VAT-registered) were already expensed/capitalised gross (art. 3:14
        # AR/CSA) and never had a 411 receivable or an art. 4 AR n° 3 deduction window.
        if not policy.deductible_on(date_text):
            continue
        if date_text[:4].isdigit():
            year = int(date_text[:4])
        deadline = deduction_deadline(year) if year is not None else None
        days_left, window = (None, None)
        if deadline is not None:
            days_left, window = window_status(deadline, today)

        deducted_vat, period = facts.get(r["id"], (None, None))
        filing = quarters.get(period)
        filed_on = (
            filing.dates[0] if filing and len(set(filing.dates)) == 1 and filing.complete else None
        )

        # The quarter the invoice itself falls in — the period it would normally
        # have been deducted in.  For an UNKNOWN document, a filed return there
        # means the VAT may already be inside it (komptine just has no journal for
        # that period), so it must not be treated as simply unclaimed.  None
        # only when the document itself is undated.
        own_period = None
        own_period_filed = None
        if year is not None and date_text[5:7].isdigit():
            month = int(date_text[5:7])
            if 1 <= month <= 12:
                own_period = f"{year}-Q{(month + 2) // 3}"
                own_period_filed = own_period in quarters

        if deducted_vat is None:
            state = "UNKNOWN"
        elif not deducted_vat:
            state = "E"
        elif filing and filing.complete:
            state = filing.deduction_state(deadline)
        elif filing:
            state = "UNKNOWN"  # some months of the booked quarter filed: to reconcile
        elif deadline is None:
            state = "UNKNOWN"
        else:
            state = "C" if today.isoformat() <= deadline else "D"

        documents.append(
            TimebarDocument(
                document_id=r["id"],
                document_date=r["document_date"],
                supplier_or_customer=r["supplier_or_customer"],
                document_number=r["document_number"],
                vat_amount=vat,
                state=state,
                chargeability_year=year,
                deadline=deadline,
                days_left=days_left,
                window=window,
                claimed_period=period,
                deducted_vat=deducted_vat,
                filed_on=filed_on,
                own_period=own_period,
                own_period_filed=own_period_filed,
                allocated=bool(r["allocated"]),
            )
        )

    # A claimed deduction keeps the whole VAT, so that one made out of time stays in sight
    # even where 411 holds nothing.
    unclaimed = [d.document_id for d in documents if d.allocated and d.state in _UNCLAIMED_STATES]
    on_411 = _vat_on_411(conn, unclaimed, policy)
    for i, document in enumerate(documents):
        by_account = on_411.get(document.document_id)
        if by_account is not None:
            documents[i] = replace(
                document,
                vat_amount=sum(by_account.values(), Decimal("0")),
                deductible_by_account=tuple(by_account.items()),
            )
    return documents, canonical_of


# ---------------------------------------------------------------------------
# VAT write-off overlay — booking timebar state D
# ---------------------------------------------------------------------------
#
# The write-off entry's three legs.  The lost VAT is a definitive charge in
# the exercise the window closed, split by the
# ACCESSORY PRINCIPLE: non-recovered VAT follows the income-deduction regime of the
# expense it sits on.  The deductible slice debits 6403 (not in
# DNA_INCOME_DEDUCTIBILITY → fully deductible), the capped slice debits 6404
# (listed at 0 % → full Cadre III add-back), and the credit nets the derived
# 411 receivable down — the balance sheet already combines posted 411 lines
# with the read-time VAT atoms, so the posted credit IS the correction.
VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT = "6403"
VAT_WRITE_OFF_DNA_ACCOUNT = "6404"
VAT_WRITE_OFF_RECEIVABLE_ACCOUNT = "411"


def _income_deductibility(
    account_code: str,
    vehicle_overrides: dict[str, Decimal],
    account_overrides: dict[str, Decimal] | None = None,
) -> Decimal:
    """Income-deductibility of a charge on ``account_code`` (accessory rule).

    Vehicle-mapped accounts use the register's CO2 rate for the document's own
    year; otherwise ``resolve_income_deductibility`` (per-account override,
    then the greedy 4-then-3-char DNA prefix, then fully deductible).
    """
    if account_code in vehicle_overrides:
        return vehicle_overrides[account_code]
    return resolve_income_deductibility(account_code, account_overrides)


@dataclass(frozen=True)
class LostVatDocumentSplit:
    """One lost document's VAT, split deductible/DNA by its booked nature."""

    document_id: str
    document_date: str | None
    supplier_or_customer: str | None
    vat_amount: Decimal
    accounts: tuple[str, ...]  # underlying expense accounts, largest amount first
    rate: Decimal  # income-deductibility applied: the accounts' own, or a decision
    deductible: Decimal
    dna: Decimal
    # False = the books give no split (no booked nature, or a part of the other
    # sign) → conservative full DNA, until a rate decision.
    resolved: bool


@dataclass(frozen=True)
class LostVatPool:
    """State-D VAT sharing one expiry year, ready to book (or booked)."""

    expiry_year: int
    deadline: str
    documents: list[LostVatDocumentSplit]

    @property
    def total(self) -> Decimal:
        return sum((d.vat_amount for d in self.documents), Decimal("0"))

    @property
    def deductible_total(self) -> Decimal:
        return sum((d.deductible for d in self.documents), Decimal("0"))

    @property
    def dna_total(self) -> Decimal:
        return sum((d.dna for d in self.documents), Decimal("0"))

    @property
    def unresolved_total(self) -> Decimal:
        return sum((d.vat_amount for d in self.documents if not d.resolved), Decimal("0"))


def load_lost_deduction_confirmations(conn: Connection) -> dict[str, dict]:
    """Recorded 'never deducted' confirmations, keyed by document id.

    Empty when none exist or the table is absent (pre-migration-121 test
    schemas) — in which case the write-off pool falls back to its automatic
    membership only, the byte-identical no-confirmation behaviour.
    """
    try:
        rows = conn.execute(
            "SELECT document_id, expiry_year, basis, confirmed_by, confirmed_at "
            "FROM lost_deduction_confirmations"
        ).fetchall()
    except OperationalError:
        return {}
    return {r["document_id"]: dict(r) for r in rows}


def _write_off_pool_documents(report, confirmations: dict[str, dict]) -> list:
    """The two-tier lost-VAT pool membership.

    - **State D** — the accountant booked the pièce into a period that was
      never filed: journal-anchored certainty, always in.
    - **Expired, bank-allocated UNKNOWN in a NEVER-filed quarter** — no
      return exists for the document's own quarter, so its VAT cannot sit in
      one: mechanical certainty, in automatically.
    - **Expired, bank-allocated UNKNOWN in a FILED quarter** — the VAT could
      in theory be inside the filed grid 59 (komptine may merely lack that
      period's journal), so 'never deducted' is a judgment: in only with a
      recorded confirmation (:func:`confirm_lost_deduction`).

    Presence-only documents (never allocated) stay out whatever their state —
    the standing rule that VAT is never tallied from mere document presence.
    """
    return [
        d
        for d in report.documents
        if d.state == "D"
        or (
            d.state == "UNKNOWN"
            and d.counted
            and d.window == "expired"
            and (d.own_period_filed is False or d.document_id in confirmations)
        )
    ]


def unconfirmed_lost_candidates(report, confirmations: dict[str, dict]) -> list:
    """Expired allocated UNKNOWN documents in filed quarters, not yet decided.

    The tier-2 queue: each of these needs a recorded confirmation (or a
    finding that the VAT WAS deducted — fixed by importing that period's
    journal) before its expiry year's pool can include it.
    """
    return [
        d
        for d in report.documents
        if d.state == "UNKNOWN"
        and d.counted
        and d.window == "expired"
        and d.own_period_filed is True
        and d.document_id not in confirmations
    ]


def confirm_lost_deduction(
    conn: Connection,
    document_id: str,
    *,
    username: str,
    basis: str,
    today=None,
) -> bool:
    """Record that a filed-quarter document's VAT was never deducted.

    The tier-2 decision of the write-off pool: an expired, bank-allocated
    UNKNOWN document whose own quarter WAS filed could in theory have its VAT
    inside that filed return — stating that it does not is a judgment, so it
    is recorded per document with a mandatory ``basis`` and an audit entry,
    after which the document joins its expiry year's lost pool.

    Refuses (ValueError): a document that is not an expired allocated UNKNOWN
    in a filed quarter (state D and never-filed quarters join automatically;
    A/B are deducted; C/E and open windows are still actionable; presence-only
    documents are never tallied), and any document whose expiry year already
    carries a booked write-off (its frozen breakdown must not silently
    diverge — delete the write-off first).  Returns False without writing
    when the confirmation already exists.
    """
    from komptine.audit import log_audit

    username = str(username or "").strip()
    if not username:
        raise ValueError("confirm_lost_deduction requires a username")
    basis = str(basis or "").strip()
    if not basis:
        raise ValueError(
            "Confirming a lost deduction requires a basis: why is the VAT "
            "certainly absent from the filed return of its own quarter?"
        )

    report = vat_timebar_states(conn, today=today)
    doc = next((d for d in report.documents if d.document_id == document_id), None)
    if doc is None:
        raise ValueError(
            f"Document {document_id} is not in the time-bar report — not a live "
            "purchase document with input VAT to claim, or a non-canonical duplicate copy "
            "(confirm the pièce's canonical row)"
        )
    if doc.state != "UNKNOWN":
        raise ValueError(
            f"Document {document_id} is state {doc.state}, not UNKNOWN — "
            "its treatment is already established by the journal archive"
        )
    if not doc.counted:
        raise ValueError(
            f"Document {document_id} is not allocated to any payment — "
            "presence-only VAT is never tallied, so there is nothing to renounce"
        )
    if doc.window != "expired":
        raise ValueError(
            f"Document {document_id}'s deduction window is still open "
            f"(deadline {doc.deadline}) — reclaim it, don't renounce it"
        )
    if doc.own_period_filed is False:
        raise ValueError(
            f"Document {document_id}'s own quarter {doc.own_period} was never "
            "filed — it joins the pool automatically, no confirmation needed"
        )

    expiry_year = int(doc.deadline[:4])
    booked = conn.execute(
        "SELECT entry_id FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,)
    ).fetchone()
    if booked is not None:
        raise ValueError(
            f"Expiry year {expiry_year} already carries a booked write-off "
            f"(entry #{booked['entry_id']}) — delete it first, then confirm and re-book"
        )

    if document_id in load_lost_deduction_confirmations(conn):
        return False

    conn.execute(
        "INSERT INTO lost_deduction_confirmations "
        "(document_id, expiry_year, basis, confirmed_by) VALUES (?, ?, ?, ?)",
        (document_id, expiry_year, basis, username),
    )
    log_audit(
        conn,
        username,
        "lost_deduction_confirm",
        "document",
        document_id,
        {
            "expiry_year": expiry_year,
            "vat_amount": str(doc.vat_amount),
            "own_period": doc.own_period,
            "basis": basis,
        },
    )
    conn.commit()
    return True


def clear_lost_deduction_confirmation(
    conn: Connection,
    document_id: str,
    *,
    username: str,
    reason: str,
) -> bool:
    """Undo a 'never deducted' confirmation (audited, mandatory reason).

    Refused while the document's expiry year carries a booked write-off — the
    frozen entry embeds the confirmed document, so the register row (and its
    OD) must be deleted first.  Returns False when no confirmation exists.
    """
    from komptine.audit import log_audit

    username = str(username or "").strip()
    if not username:
        raise ValueError("clear_lost_deduction_confirmation requires a username")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("Clearing a lost-deduction confirmation requires a reason")

    row = load_lost_deduction_confirmations(conn).get(document_id)
    if row is None:
        return False
    booked = conn.execute(
        "SELECT entry_id FROM vat_write_offs WHERE expiry_year = ?",
        (row["expiry_year"],),
    ).fetchone()
    if booked is not None:
        raise ValueError(
            f"Expiry year {row['expiry_year']} carries a booked write-off "
            f"(entry #{booked['entry_id']}) that embeds this document — "
            "delete the write-off first"
        )
    conn.execute(
        "DELETE FROM lost_deduction_confirmations WHERE document_id = ?",
        (document_id,),
    )
    log_audit(
        conn,
        username,
        "lost_deduction_clear",
        "document",
        document_id,
        {"expiry_year": row["expiry_year"], "was_basis": row["basis"], "reason": reason},
    )
    conn.commit()
    return True


def load_lost_vat_rate_overrides(conn: Connection) -> dict[str, dict]:
    """Recorded per-document income-deductibility rates for the lost-VAT split.

    Empty when none exist or the table is absent (pre-migration-122 schemas) —
    the byte-identical no-override behaviour.
    """
    try:
        rows = conn.execute(
            "SELECT document_id, rate, basis, decided_by, decided_at FROM lost_vat_rate_overrides"
        ).fetchall()
    except OperationalError:
        return {}
    return {r["document_id"]: dict(r) for r in rows}


def set_lost_vat_rate_override(
    conn: Connection,
    document_id: str,
    *,
    rate,
    username: str,
    basis: str,
) -> bool:
    """Record the income-deductibility rate of a document's lost VAT.

    The accessory-principle split normally reads the document's booked expense
    lines — but a pièce dated in a BNB-filed year can never be matched to its
    payment (closed-year attach requires VAT-neutral documents; cross-year
    allocation trips the filed-year guard), so its nature is underivable and
    the prudent full-DNA default would cost the ISoc deduction for lack of a
    link.  Nor can the nature settle a document whose accounts give a part of
    the other sign (:func:`lost_vat_breakdown`).  The decision states the rate
    instead (1 = fully deductible → 6403,
    0 = full DNA → 6404), with a mandatory ``basis``; it is final and wins
    over a derived nature.  Refused while the document's expiry year carries a
    booked write-off (delete it first).  Returns False without writing when
    the same rate is already recorded; a different rate updates the record.
    """
    from komptine.audit import log_audit

    username = str(username or "").strip()
    if not username:
        raise ValueError("set_lost_vat_rate_override requires a username")
    basis = str(basis or "").strip()
    if not basis:
        raise ValueError(
            "A lost-VAT rate decision requires a basis: what is the expense's "
            "nature and why is that its deduction regime?"
        )
    rate = Decimal(str(rate))
    if not Decimal("0") <= rate <= Decimal("1"):
        raise ValueError(f"Rate must be between 0 and 1, got {rate}")

    doc = conn.execute(
        "SELECT id, document_date FROM documents "
        "WHERE id = ? AND is_void = 0 AND not_invoice_or_assimilated = 0",
        (document_id,),
    ).fetchone()
    if doc is None:
        raise ValueError(f"Document {document_id} not found (or void/excluded)")
    if doc["document_date"]:
        expiry_year = int(doc["document_date"][:4]) + DEDUCTION_WINDOW_YEARS
        booked = conn.execute(
            "SELECT entry_id FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,)
        ).fetchone()
        if booked is not None:
            raise ValueError(
                f"Expiry year {expiry_year} already carries a booked write-off "
                f"(entry #{booked['entry_id']}) — delete it first, then decide and re-book"
            )

    existing = load_lost_vat_rate_overrides(conn).get(document_id)
    if existing is not None and Decimal(str(existing["rate"])) == rate:
        return False

    conn.execute(
        "INSERT INTO lost_vat_rate_overrides (document_id, rate, basis, decided_by) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(document_id) DO UPDATE SET rate = excluded.rate, "
        "basis = excluded.basis, decided_by = excluded.decided_by, "
        "decided_at = datetime('now')",
        (document_id, str(rate), basis, username),
    )
    log_audit(
        conn,
        username,
        "lost_vat_rate_set",
        "document",
        document_id,
        {
            "rate": str(rate),
            "was_rate": str(existing["rate"]) if existing else None,
            "basis": basis,
        },
    )
    conn.commit()
    return True


def clear_lost_vat_rate_override(
    conn: Connection,
    document_id: str,
    *,
    username: str,
    reason: str,
) -> bool:
    """Withdraw a lost-VAT rate decision (audited, mandatory reason).

    Refused while the document's expiry year carries a booked write-off.
    Returns False when no decision exists.
    """
    from komptine.audit import log_audit

    username = str(username or "").strip()
    if not username:
        raise ValueError("clear_lost_vat_rate_override requires a username")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("Clearing a lost-VAT rate decision requires a reason")

    row = load_lost_vat_rate_overrides(conn).get(document_id)
    if row is None:
        return False
    doc = conn.execute(
        "SELECT document_date FROM documents WHERE id = ?", (document_id,)
    ).fetchone()
    if doc is not None and doc["document_date"]:
        expiry_year = int(doc["document_date"][:4]) + DEDUCTION_WINDOW_YEARS
        booked = conn.execute(
            "SELECT entry_id FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,)
        ).fetchone()
        if booked is not None:
            raise ValueError(
                f"Expiry year {expiry_year} carries a booked write-off "
                f"(entry #{booked['entry_id']}) that embeds this rate — "
                "delete the write-off first"
            )
    conn.execute("DELETE FROM lost_vat_rate_overrides WHERE document_id = ?", (document_id,))
    log_audit(
        conn,
        username,
        "lost_vat_rate_clear",
        "document",
        document_id,
        {"was_rate": str(row["rate"]), "was_basis": row["basis"], "reason": reason},
    )
    conn.commit()
    return True


def lost_vat_breakdown(
    conn: Connection, *, today=None, report: TimebarReport | None = None
) -> dict[int, LostVatPool]:
    """The write-off pool grouped by expiry year, each document split by nature.

    Membership is two-tier (:func:`_write_off_pool_documents`): journal-anchored
    state D, plus expired allocated UNKNOWN documents — automatically when
    their own quarter was never filed, by recorded confirmation when it was.

    Per document the VAT on 411 splits over the accounts it was booked on, into
    a deductible and a DNA part by each account's income-deductibility (vehicle
    CO2 override for the document's own year, else the DNA prefix, else fully
    deductible): the deductible part is the sum of each account's amount on 411
    at its own rate, signs kept, so a reversal takes back what its account
    gave. When no entry says what is on 411, the accounts come from its
    allocations (bank path) and entry_document_links (OD path), weighted by
    :func:`komptine.journal.split_entry_document_weights` so a split entry binds
    the document to ITS lines instead of all of them.

    Only class 2 and 6 accounts say what was bought. A supplier, a deposit or
    the director's current account says how it was paid, and weighs nothing.

    A document with **no booked nature** (never allocated, or its entries
    carry no expense line) cannot demonstrate its accessory's regime, so it
    goes to the DNA slice in full — the cautious default: no deduction for a
    nature the books do not show — and is flagged ``resolved=False`` so the
    page can list it.  So does a document whose accounts give a part of the
    other sign (a credit note that charges 21.00 on 411 and reverses 14.70 of
    a hire car's: 13.65 deductible, −7.35 DNA): no entry posts a negative part,
    and the nature cannot settle it.  A recorded
    per-document rate decision (``lost_vat_rate_overrides`` — for pièces in
    BNB-filed years, which can never be matched, and for those) replaces both
    paths and is final.

    ``report`` passes a :func:`vat_timebar_states` already read at ``today``.
    """
    from komptine.journal import split_entry_document_weights
    from komptine.vat_filing import _states_the_purchase
    from komptine.vehicles import vehicle_income_deductibility_overrides

    if report is None:
        report = vat_timebar_states(conn, today=today)
    lost = _write_off_pool_documents(report, load_lost_deduction_confirmations(conn))
    if not lost:
        return {}

    ids = [d.document_id for d in lost]
    weights = split_entry_document_weights(conn)

    # (document → account → weight) over both linking paths, for the accounts that
    # say what was bought.
    acct_weight: dict[str, dict[str, Decimal]] = {}
    for start in range(0, len(ids), 100):
        chunk = ids[start : start + 100]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT a.document_id, jel.id AS line_id, jel.account_code, "
            "       ABS(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)) AS amt "
            "FROM allocations a "
            "JOIN journal_entries je ON je.bank_transaction_id = a.bank_transaction_id "
            "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
            f"WHERE a.document_id IN ({ph}) "
            "UNION ALL "
            "SELECT edl.document_id, jel.id AS line_id, jel.account_code, "
            "       ABS(CAST(jel.debit AS REAL) - CAST(jel.credit AS REAL)) AS amt "
            "FROM entry_document_links edl "
            "JOIN journal_entry_lines jel ON jel.entry_id = edl.entry_id "
            f"WHERE edl.document_id IN ({ph})",
            tuple(chunk) + tuple(chunk),
        ).fetchall():
            if not _states_the_purchase(row["account_code"]):
                continue
            w = weights.get((row["line_id"], row["document_id"]), Decimal("1"))
            share = Decimal(str(row["amt"])) * w
            if share == 0:
                continue
            per_doc = acct_weight.setdefault(row["document_id"], {})
            per_doc[row["account_code"]] = per_doc.get(row["account_code"], Decimal("0")) + share

    rate_overrides = load_lost_vat_rate_overrides(conn)
    income_overrides = load_income_deductibility_overrides(conn)
    vehicle_cache: dict[int, dict[str, Decimal]] = {}
    pools: dict[int, list[LostVatDocumentSplit]] = {}
    deadlines: dict[int, str] = {}
    for d in lost:
        if d.deadline is None or d.chargeability_year is None:
            continue  # undated documents cannot be assigned an expiry year
        expiry_year = int(d.deadline[:4])
        doc_year = d.chargeability_year
        if doc_year not in vehicle_cache:
            vehicle_cache[doc_year] = vehicle_income_deductibility_overrides(conn, doc_year)
        # Signed: a charge and a reversal on 411 keep their signs.
        by_acct = {
            acct: amount
            for acct, amount in d.deductible_by_account
            if amount and _states_the_purchase(acct)
        } or acct_weight.get(d.document_id, {})
        total_w = sum(by_acct.values(), Decimal("0"))
        override = rate_overrides.get(d.document_id)
        # (rate applied, deductible part), None while the books give no split.
        split_by: tuple[Decimal, Decimal] | None = None
        if override is not None:
            # A recorded rate decision is final (mirrors recoverable_vat_override):
            # a pièce in a BNB-filed year can never be matched, so its nature is
            # underivable and the decision states it instead.
            rate = Decimal(str(override["rate"]))
            split_by = (rate, d.vat_amount * rate)
        elif total_w:
            # Each account's amount at its own rate. VAT on 411 outside class 2 and 6
            # (a deposit) follows them pro rata.
            at_rate = sum(
                (
                    w * _income_deductibility(acct, vehicle_cache[doc_year], income_overrides)
                    for acct, w in by_acct.items()
                ),
                Decimal("0"),
            )
            # A part of the other sign (21.00 − 14.70 on 411: 13.65 and −7.35) is no
            # split an entry can post. Unresolved, it waits for a rate decision.
            if Decimal("0") <= at_rate / total_w <= Decimal("1"):
                split_by = (at_rate / total_w, d.vat_amount * at_rate / total_w)
        rate, deductible = split_by or (Decimal("0"), Decimal("0"))
        deductible = deductible.quantize(Decimal("0.01"))
        split = LostVatDocumentSplit(
            document_id=d.document_id,
            document_date=d.document_date,
            supplier_or_customer=d.supplier_or_customer,
            vat_amount=d.vat_amount,
            accounts=tuple(sorted(by_acct, key=lambda a: -abs(by_acct[a]))),
            rate=rate.quantize(Decimal("0.0001")),
            deductible=deductible,
            dna=d.vat_amount - deductible,
            resolved=split_by is not None,
        )
        pools.setdefault(expiry_year, []).append(split)
        deadlines[expiry_year] = d.deadline

    return {
        year: LostVatPool(expiry_year=year, deadline=deadlines[year], documents=docs)
        for year, docs in sorted(pools.items())
    }


@dataclass(frozen=True)
class VatWriteOff:
    """A booked VAT write-off row — one expiry year's lost pool, posted."""

    id: int
    expiry_year: int
    amount: Decimal
    deductible_amount: Decimal
    dna_amount: Decimal
    document_count: int
    breakdown: list[dict]
    entry_id: int
    basis: str
    created_by: str
    created_at: str


def _vat_write_off_from_row(row) -> VatWriteOff:
    return VatWriteOff(
        id=row["id"],
        expiry_year=row["expiry_year"],
        amount=Decimal(row["amount"]),
        deductible_amount=Decimal(row["deductible_amount"]),
        dna_amount=Decimal(row["dna_amount"]),
        document_count=row["document_count"],
        breakdown=json.loads(row["breakdown_json"]),
        entry_id=row["entry_id"],
        basis=row["basis"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


def load_vat_write_off(conn: Connection, expiry_year: int) -> VatWriteOff | None:
    """The booked write-off for ``expiry_year``, or None (tolerates absent table)."""
    try:
        row = conn.execute(
            "SELECT * FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,)
        ).fetchone()
    except OperationalError:
        return None
    return _vat_write_off_from_row(row) if row is not None else None


def load_vat_write_offs(conn: Connection) -> dict[int, VatWriteOff]:
    """All booked VAT write-offs by expiry year (tolerates absent table)."""
    try:
        rows = conn.execute("SELECT * FROM vat_write_offs").fetchall()
    except OperationalError:
        return {}
    return {row["expiry_year"]: _vat_write_off_from_row(row) for row in rows}


def document_deduction_details(conn: Connection, document_ids: list[str], *, today=None) -> dict:
    """Classify only the requested pièces, including bookings on their live copies."""
    import datetime

    if not document_ids:
        return {}
    family = conn.execute(
        "WITH RECURSIVE family(id) AS (SELECT value FROM json_each(?) "
        "UNION SELECT d.duplicate_of FROM documents d JOIN family f ON f.id = d.id "
        "WHERE d.is_void = 0 AND d.duplicate_of IS NOT NULL "
        "UNION SELECT d.id FROM documents d JOIN family f ON d.duplicate_of = f.id "
        "WHERE d.is_void = 0) SELECT d.id, d.duplicate_of, d.document_type "
        "FROM family CROSS JOIN documents d ON d.id = family.id WHERE d.is_void = 0",
        (json.dumps(document_ids),),
    ).fetchall()
    parents = {r["id"]: r["duplicate_of"] for r in family}
    sales = {
        r["id"]
        for r in family
        if r["document_type"] in ("sale_invoice", "credit_note_sale_reversal")
    }
    quarters = filed_quarters(conn)
    docs, canonical = _timebar_documents(conn, today or datetime.date.today(), quarters, parents)
    if not docs:
        return {}
    by_id = {d.document_id: d for d in docs}
    result = {}
    try:
        posted = conn.execute(
            "SELECT w.entry_id, j.value FROM vat_write_offs w, json_each(w.breakdown_json) j "
            "WHERE json_extract(j.value, '$.document_id') IN (SELECT value FROM json_each(?))",
            (json.dumps(list(canonical)),),
        ).fetchall()
    except OperationalError as exc:
        if "no such table: vat_write_offs" not in str(exc):
            raise
        posted = []
    write_offs = {}
    for row in posted:
        item = json.loads(row["value"])
        accounts = [
            account
            for key, account in (
                ("deductible", VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT),
                ("dna", VAT_WRITE_OFF_DNA_ACCOUNT),
            )
            if Decimal(item[key])
        ]
        write_offs[canonical[item["document_id"]]] = (row["entry_id"], accounts)
    for doc_id in document_ids:
        if canonical.get(doc_id) in by_id and doc_id not in sales:
            doc = by_id[canonical[doc_id]]
            write_off = write_offs.get(doc.document_id)
            # With nothing on 411, only what was booked about its VAT is left to show.
            if not doc.vat_amount and doc.deducted_vat is None and write_off is None:
                continue
            result[doc_id] = {
                "doc": doc,
                "label": TIMEBAR_STATES[doc.state],
                "quarter": quarters.get(doc.claimed_period),
                "write_off": write_off,
            }
    return result


def post_vat_write_off(
    conn: Connection,
    expiry_year: int,
    *,
    username: str,
    basis: str,
    today=None,
) -> VatWriteOff:
    """Book the lost-VAT pool of ``expiry_year``.

    NOT a hand-typed OD: the pool is recomputed here from the live timebar
    (state D restricted to this expiry year) and split by
    :func:`lost_vat_breakdown` — never trusted from the caller.  Refuses:

    - a window still open (``today`` on or before ``expiry_year``-12-31) —
      nothing is recognised while a régularisatrice could still claim it;
    - an expiry year that already has a write-off (no double-booking);
    - an empty ``basis``/``username`` (no-silent-defaults);
    - an empty or non-positive pool, or a negative slice (a credit-note-heavy
      pool needs human review, not an automatic negative charge).

    The OD entry is dated ``expiry_year``-12-31 — the day the window closed,
    the prudence trigger and the art. 49 annualité placement — with the
    deductible slice on 6403, the DNA slice on 6404 and the credit netting
    the derived 411.  The per-document split is frozen into the register.
    Audit-logged; commits.
    """
    import datetime

    from komptine.audit import log_audit
    from komptine.journal import JournalEntryLine, create_journal_entry

    username = str(username or "").strip()
    if not username:
        raise ValueError("post_vat_write_off requires a username")
    basis = str(basis or "").strip()
    if not basis:
        raise ValueError(
            "A VAT write-off requires a basis: why is the recovery definitively closed?"
        )

    existing = conn.execute(
        "SELECT * FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,)
    ).fetchone()
    if existing is not None:
        raise ValueError(
            f"A VAT write-off for expiry year {expiry_year} is already booked "
            f"(entry #{existing['entry_id']}, {existing['amount']} EUR) — "
            "delete it first if it must be re-sized"
        )

    if today is None:
        today = datetime.date.today()
    deadline = datetime.date(expiry_year, 12, 31)
    if today <= deadline:
        raise ValueError(
            f"The deduction window for expiry year {expiry_year} is still open "
            f"(until {deadline.isoformat()}) — the VAT is reclaimable, not lost"
        )

    pool = lost_vat_breakdown(conn, today=today).get(expiry_year)
    if pool is None or not pool.documents:
        raise ValueError(f"No lost VAT with expiry year {expiry_year}")
    total = pool.total.quantize(Decimal("0.01"))
    deductible_total = pool.deductible_total.quantize(Decimal("0.01"))
    dna_total = pool.dna_total.quantize(Decimal("0.01"))
    if total <= 0 or deductible_total < 0 or dna_total < 0:
        raise ValueError(
            f"The {expiry_year} pool nets to {total} EUR "
            f"(deductible {deductible_total}, DNA {dna_total}) — a non-positive "
            "or negative-slice pool needs manual review, not an automatic entry"
        )

    chargeability_year = expiry_year - DEDUCTION_WINDOW_YEARS
    description = (
        f"Write-off TVA déductible forclose — exigibilité {chargeability_year}, "
        f"{len(pool.documents)} pièces (art. 4 AR n°3)"
    )
    lines = []
    if deductible_total > 0:
        lines.append(
            JournalEntryLine(
                account_code=VAT_WRITE_OFF_DEDUCTIBLE_ACCOUNT,
                debit=deductible_total,
                credit=Decimal("0"),
            )
        )
    if dna_total > 0:
        lines.append(
            JournalEntryLine(
                account_code=VAT_WRITE_OFF_DNA_ACCOUNT, debit=dna_total, credit=Decimal("0")
            )
        )
    lines.append(
        JournalEntryLine(
            account_code=VAT_WRITE_OFF_RECEIVABLE_ACCOUNT, debit=Decimal("0"), credit=total
        )
    )
    entry_id = create_journal_entry(
        conn,
        deadline.isoformat(),
        "OD",
        description,
        lines,
    )

    breakdown = [
        {
            "document_id": d.document_id,
            "vat": str(d.vat_amount),
            "accounts": list(d.accounts),
            "rate": str(d.rate),
            "deductible": str(d.deductible),
            "dna": str(d.dna),
            "resolved": d.resolved,
        }
        for d in pool.documents
    ]
    conn.execute(
        "INSERT INTO vat_write_offs "
        "(expiry_year, amount, deductible_amount, dna_amount, document_count, "
        " breakdown_json, entry_id, basis, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            expiry_year,
            str(total),
            str(deductible_total),
            str(dna_total),
            len(pool.documents),
            json.dumps(breakdown),
            entry_id,
            basis,
            username,
        ),
    )
    log_audit(
        conn,
        username,
        "create",
        "vat_write_off",
        str(expiry_year),
        {
            "amount": str(total),
            "deductible": str(deductible_total),
            "dna": str(dna_total),
            "documents": len(pool.documents),
            "entry_id": entry_id,
            "basis": basis,
        },
    )
    conn.commit()
    result = load_vat_write_off(conn, expiry_year)
    assert result is not None  # just inserted
    return result


def delete_vat_write_off(conn: Connection, expiry_year: int, *, username: str, reason: str) -> None:
    """Reverse a booked VAT write-off: register row and OD entry together."""
    from komptine.audit import log_audit
    from komptine.journal import delete_journal_entry

    username = str(username or "").strip()
    if not username:
        raise ValueError("delete_vat_write_off requires a username")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("delete_vat_write_off requires a reason")

    row = load_vat_write_off(conn, expiry_year)
    if row is None:
        raise ValueError(f"No VAT write-off is booked for expiry year {expiry_year}")

    conn.execute("DELETE FROM vat_write_offs WHERE expiry_year = ?", (expiry_year,))
    delete_journal_entry(
        conn,
        row.entry_id,
        reason=f"VAT write-off {expiry_year} deleted: {reason}",
        deleted_by=username,
    )
    log_audit(
        conn,
        username,
        "delete",
        "vat_write_off",
        str(expiry_year),
        {
            "amount": str(row.amount),
            "entry_id": row.entry_id,
            "basis": row.basis,
            "reason": reason,
        },
    )
    conn.commit()
