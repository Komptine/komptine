"""The tax advice: the figures it is built from, and the text the dashboard shows.

komptine computes, the agent keeping the books judges. :func:`tax_facts` gathers, for one
fiscal exercise, the figures komptine already computes for the corporate tax return and the
annual accounts — it adds no tax rule of its own, so the advice cannot disagree with what
the company files. The agent writes the advice from them (``docs/playbook/08-tax-advice.md``)
and :func:`publish_advice` stores it, one text per exercise, shown on the dashboard's
« Conseil fiscal » page.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from komptine.audit import log_audit
from komptine.branding import display_name
from komptine.company import require_corporate
from komptine.db import Connection
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import exercise_end, exercise_start, load_closing

TAX_FACTS_FORMAT = "komptine-tax-facts/1"
MAX_ADVICE_CHARS = 100_000
#: The audit log's entity type of the advice: its rows hold the full text of every
#: version, so they are for superuser and user only, like the advice itself.
AUDIT_ENTITY_TYPE = "tax_advice"

_CENT = Decimal("0.01")
_ZERO = Decimal("0")

#: The rule that limits an investment-deduction lot in time, by the regime that
#: generated it (``biztax.lot_expiry`` decides the last year; this only names it).
_EXPIRY_RULE = {
    "ordinary": "former art. 201 §1 al. 3 CIR92 (acquired before 2025)",
    "corona": "art. 201 §1 al. 5 CIR92",
    "digital20": "art. 201 §1 al. 5 CIR92",
}


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(Decimal(str(value)).quantize(_CENT))


class NoBooksError(ValidationError):
    """The books hold no journal entry in the fiscal exercise asked for."""


def exercise_with_books(conn: Connection, year: int) -> tuple[int, ...]:
    """The fiscal exercise of ``year``, when komptine holds books for it.

    Raises :class:`NoBooksError` when no journal entry is dated in the exercise — a
    year before the books, or one not booked yet. Its figures would all be zero and
    read as « no tax due », which nobody computed.
    """
    from komptine.biztax import exercise_for_year

    exercise = exercise_for_year(conn, year)
    start, end = exercise_start(conn, exercise[0]), exercise_end(conn, exercise[-1])
    if not conn.execute(
        "SELECT 1 FROM journal_entries WHERE entry_date >= ? AND entry_date <= ? LIMIT 1",
        (start, end),
    ).fetchone():
        label = str(year) if len(exercise) == 1 else f"{exercise[0]}–{exercise[-1]}"
        raise NoBooksError(
            f"the books hold no journal entry in the exercise {label} ({start} to {end}):"
            f" {display_name()} does not keep that year, or it is not booked yet"
        )
    return exercise


def _lot(lot) -> dict:
    """One investment-deduction lot (``biztax.StockLot``): where it comes from, how long."""
    return {
        "origin_year": lot.origin_year,
        "column": lot.column,
        "regime": lot.regime,
        "amount": _money(lot.amount),
        # The last exercise it may be deducted in; None = no time limit.
        "last_year": lot.expires_after,
        "rule": "no time limit" if lot.expires_after is None else _EXPIRY_RULE[lot.regime],
    }


def _expiry_warnings(stock, year: int) -> list[str]:
    """What the investment-deduction pool lost this year, and what it will lose."""
    found = []
    for lot in stock.expired:
        found.append(
            f"investment deduction: {_money(lot.amount)} from {lot.origin_year} ({lot.regime})"
            f" expired — its last year was {lot.expires_after} ({_EXPIRY_RULE[lot.regime]})"
        )
    for lot in stock.lots_out:
        if lot.expires_after is None:
            continue
        if lot.expires_after <= year:
            what = f"could be deducted until {lot.expires_after} only: it is lost"
        else:
            what = f"can be deducted until {lot.expires_after} only"
        found.append(
            f"investment deduction: {_money(lot.amount)} carried out from {lot.origin_year}"
            f" ({lot.regime}) {what} ({_EXPIRY_RULE[lot.regime]})"
        )
    return found


# ---------------------------------------------------------------------------
# The facts
# ---------------------------------------------------------------------------


def _legal_form_name(code: str | None) -> str | None:
    """« SComm / CommV » for a recorded form's code, None while only the model is known."""
    from komptine.bnb import LEGAL_FORMS

    for form in LEGAL_FORMS:
        if form.code == code:
            return f"{form.fr} / {form.nl}"
    return None


def tax_facts(conn: Connection, year: int, *, linked_conn: Connection | None) -> dict:
    """The figures behind the tax advice of the fiscal exercise ending in ``year``.

    Each one comes from the computation the company files or publishes
    (``biztax.compute_tax_return``, ``reports``, ``vehicles``, ``vat``). Amounts are
    strings with two decimals; ``None`` means not recorded. ``final`` is False while the
    BizTax fill sheet has a blocker (``blockers``): a figure komptine cannot place, so the
    return — and the tax — is not complete. ``linked_conn`` is the linked company's
    database for that fill sheet (``biztax_fillsheet.linked_company_connection``), or
    None.

    A year whose exercise holds no journal entry raises :class:`NoBooksError`; a year
    inside a long first exercise raises ``ValueError`` naming the exercise's end year.
    """
    from komptine.biztax import (
        check_sme_remuneration,
        compute_tax_return,
        load_car_benefit,
        load_constitution_date,
        load_small_company,
        load_sme_rate,
        va_deadline_labels,
    )
    from komptine.biztax_fillsheet import compute_fill_sheet
    from komptine.company import is_partnership, load_company
    from komptine.reports import filed_balance_sheet, profit_and_loss
    from komptine.vat import reconciliation_summary
    from komptine.vehicles import compute_vehicle_dna

    exercise = exercise_with_books(conn, year)
    tax_return = compute_tax_return(conn, year)
    fiscal = tax_return.fiscal_tax
    if fiscal is None:  # compute_tax_return always sets it
        raise ValueError(f"{year}: the tax return carries no fiscal computation")
    start, end = exercise_start(conn, exercise[0]), exercise_end(conn, year)
    try:
        blockers = list(compute_fill_sheet(conn, year, linked_conn=linked_conn).blockers)
    except (ValueError, KomptineError) as exc:
        blockers = [f"the BizTax fill sheet cannot be computed: {exc}"]

    pnl = profit_and_loss(conn, start, end)
    sheet = filed_balance_sheet(conn, end)

    def equity(prefix: str) -> str:
        rows = (r for r in sheet.liabilities_equity if r.account_code.startswith(prefix))
        return _money(sum((r.balance for r in rows), _ZERO))

    remuneration = check_sme_remuneration(
        conn, year, fiscal.taxable_base, from_date=start, to_date=end
    )
    va = fiscal.va_majoration
    cadre_vi = tax_return.cadre_vi
    stock = cadre_vi.stock
    if stock is None:  # compute_cadre_vi always derives it
        raise ValueError(f"{year}: Cadre VI carries no carryforward stock")
    company = load_company(conn)

    vehicle_rows = []
    car_benefits = []
    for member in exercise:
        for row in compute_vehicle_dna(conn, member).rows:
            vehicle_rows.append(
                {
                    "year": member,
                    "vehicle": row.vehicle_description,
                    "account": row.account_code,
                    "expense": _money(row.expense_amount),
                    "deductible_pct": str((row.deductibility_pct * 100).quantize(_CENT)),
                    "non_deductible": _money(row.non_deductible_amount),
                }
            )
        benefit = load_car_benefit(conn, member)
        if benefit is not None:
            car_benefits.append(
                {
                    "year": member,
                    "benefit_in_kind": _money(benefit.atn_amount),
                    "employer_pays_fuel": benefit.employer_pays_fuel,
                    "non_deductible": _money(benefit.dna_amount),
                }
            )

    # VAT stays on the calendar quarter: those that end inside the exercise.
    closing = load_closing(conn)
    quarters = {q for member in exercise for q in closing.quarters_ending_in(member)}
    vat_returns = [
        {
            "period": f"{r.year}-Q{r.period}",  # reconciliation_summary is by quarter
            "filed": _money(r.submitted_net),
            "computed": _money(r.computed_net),
            "difference": _money(r.period_delta),
        }
        for r in reconciliation_summary(conn, year_from=int(start[:4]), year_to=year)
        if (r.year, r.period) in quarters
    ]

    return {
        "format": TAX_FACTS_FORMAT,
        "company": {
            **{
                key: company[key]
                for key in ("name", "legal_form", "vat_number", "enterprise_number")
            },
            # The form by its name, when recorded: an SNC/VOF or SComm/CommV is not an SRL,
            # and the distribution tests of an SRL are not its own.
            "legal_form_name": _legal_form_name(company["legal_form_code"]),
            "partnership": is_partnership(conn),
        },
        "exercise": {
            "year": year,
            "assessment_year": tax_return.assessment_year,
            "from": start,
            "to": end,
            "constitution_date": load_constitution_date(conn),
        },
        # Read first: while the fill sheet has a blocker, the return is not complete
        # and the tax below is not the tax due.
        "final": not blockers,
        "blockers": blockers,
        "accounts": {
            "turnover": _money(
                sum((r.amount for r in pnl.rows if r.account_code.startswith("70")), _ZERO)
            ),
            "result_before_tax": _money(pnl.result_before_tax),
            "tax": _money(pnl.tax_provision),
            "net_result": _money(pnl.net_result),
            "balance_sheet_total": _money(sheet.total_assets),
            "equity": {
                "capital": equity("10"),
                "share_premium": equity("11"),
                "revaluation_surplus": equity("12"),
                "reserves": equity("13"),
                "legal_reserve": equity("130"),
                "result_carried_forward": equity("14"),
                "investment_grants": equity("15"),
                "total": _money(
                    sum(
                        (
                            r.balance
                            for r in sheet.liabilities_equity
                            if r.account_code[:2] in {"10", "11", "12", "13", "14", "15"}
                        ),
                        _ZERO,
                    )
                ),
            },
        },
        "corporate_tax": {
            "taxable_base": _money(fiscal.taxable_base),
            "reduced_rate_applied": fiscal.is_sme,
            "reduced_rate_decision": load_sme_rate(conn, year),
            "small_company_decision": load_small_company(conn, year),
            "tax": _money(fiscal.computed_total),
            "art218_majoration": _money(fiscal.va_majoration_amount),
            "total_due": _money(fiscal.total_with_majoration),
            "non_deductible_expenses": _money(fiscal.non_tax_dna),
            "car_benefit_non_deductible": _money(fiscal.car_benefit_dna),
            "gifts_deduction": _money(fiscal.liberalites_deduction),
            "investment_deduction": _money(fiscal.investment_deduction),
            "losses": {
                "opening": _money(fiscal.opening_fiscal_losses),
                "used": _money(fiscal.losses_consumed),
                "remaining": _money(fiscal.remaining_fiscal_losses),
                "deduction_blocked": fiscal.loss_deduction_blocked,
            },
        },
        "director_remuneration": {
            "account": "6185",
            "amount": _money(remuneration.director_remuneration),
            "threshold": _money(remuneration.threshold),
            "minimum": _money(remuneration.minimum),
            "minimum_confirmed": remuneration.minimum_confirmed,
            "shortfall": _money(remuneration.shortfall),
            "condition_met": remuneration.condition_met,
            "applies": remuneration.applies,
            "period_index": remuneration.period_index,
        },
        "advance_payments": None
        if va is None
        else {
            "deadlines": list(va_deadline_labels(va.closing, year)),
            "paid": [_money(q) for q in va.quarters_paid],
            "undated": _money(va.advance_payments.unallocated),
            "majoration_rate_pct": None if va.rate_pct is None else str(va.rate_pct),
            "exempt": va.exempt,
            "exempt_basis": va.exempt_basis or None,
            "credit": _money(va.va_credit),
            "majoration": _money(va.amount),
            "to_neutralise": [_money(va.payment_to_neutralise(q)) for q in (1, 2, 3, 4)],
        },
        "non_deductible_expenses": {
            "total": _money(tax_return.cadre_iii.total_dna),
            "of_which_tax": _money(tax_return.cadre_iii.tax_provision_dna),
            "rows": [
                {
                    "account": r.account_code,
                    "label": r.account_label,
                    "expense": _money(r.expense_amount),
                    "non_deductible": _money(r.non_deductible_amount),
                }
                for r in tax_return.cadre_iii.rows
            ],
        },
        "investment_deduction": {
            "this_year": _money(cadre_vi.current_year_deduction),
            # What reached this exercise: after the lots that ran out on arrival.
            "carried_in": _money(cadre_vi.carryforward_in),
            "expired": _money(stock.expired_total),
            "used": _money(cadre_vi.deduction_used),
            "carried_out": _money(cadre_vi.carryforward_out),
            # Lot by lot (biztax.carryforward_stock): an expiry is reported, never
            # silently subtracted, and each lot carried out says until when it lasts.
            "lots": {
                "carried_in": [_lot(lot) for lot in stock.lots_in],
                "expired": [_lot(lot) for lot in stock.expired],
                "used": [_lot(lot) for lot in stock.consumed],
                "carried_out": [_lot(lot) for lot in stock.lots_out],
            },
            "assets": [
                {
                    "label": a.label,
                    "acquired": a.acquisition_date,
                    "cost": _money(a.net_acquisition_cost),
                    "category": a.deduction_category,
                    # The register keeps the rate as a percentage (biztax.resolve_deduction_rate).
                    "rate_pct": str(a.deduction_rate.quantize(_CENT)),
                    "deduction": _money(a.deduction_amount),
                }
                for a in cadre_vi.assets
            ],
            "excluded": [
                {
                    "label": a.label,
                    "acquired": a.acquisition_date,
                    "cost": _money(a.net_acquisition_cost),
                    "reason": cadre_vi.exclusion_reason(a),
                }
                for a in cadre_vi.excluded_assets
            ],
            "to_verify": len(cadre_vi.unresolved_assets),
        },
        "vehicles": {"costs": vehicle_rows, "car_benefits": car_benefits},
        "vat_returns": vat_returns,
        "warnings": [*tax_return.warnings, *_expiry_warnings(stock, year)],
    }


def facts_text(facts: dict) -> str:
    """The facts as indented ``key: value`` lines, for a human at the terminal."""
    lines: list[str] = []

    def emit(key: str, value: object, depth: int) -> None:
        pad = "  " * depth
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            for k, v in value.items():
                emit(k, v, depth + 1)
        elif isinstance(value, list):
            lines.append(f"{pad}{key}:" + ("" if value else " —"))
            for item in value:
                if isinstance(item, dict):
                    shown = ", ".join(f"{k}={v}" for k, v in item.items() if v is not None)
                    lines.append(f"{pad}  - {shown}")
                else:
                    lines.append(f"{pad}  - {'—' if item is None else item}")
        else:
            lines.append(f"{pad}{key}: {'—' if value is None else value}")

    if not facts["final"]:
        lines.append(
            f"NOT FINAL: the BizTax fill sheet has {len(facts['blockers'])} blocker(s), listed"
            " under blockers — the tax below is not the tax due until each is resolved."
        )
    for key, value in facts.items():
        emit(key, value, 0)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# The published advice
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Advice:
    """The tax advice published for one fiscal year."""

    year: int
    content: str
    published_by: str
    published_at: str


def load_advice(conn: Connection, year: int) -> Advice | None:
    row = conn.execute(
        "SELECT year, content, published_by, published_at FROM tax_advice WHERE year = ?",
        (year,),
    ).fetchone()
    if row is None:
        return None
    return Advice(
        year=row["year"],
        content=row["content"],
        published_by=row["published_by"],
        published_at=str(row["published_at"]),
    )


def advice_years(conn: Connection) -> list[int]:
    """The years with a published advice, latest first."""
    return [r["year"] for r in conn.execute("SELECT year FROM tax_advice ORDER BY year DESC")]


def publish_advice(conn: Connection, year: int, content: str, *, username: str) -> Advice:
    """Publish ``content`` (Markdown) as the advice of ``year``, replacing the earlier one.

    Audited, with the earlier text, so nothing published is lost. The caller commits.
    """
    require_corporate(conn)
    if not username.strip():
        raise ValidationError("publishing the tax advice needs a username (audited)")
    text = content.strip()
    if not text:
        raise ValidationError("the tax advice is empty")
    if len(text) > MAX_ADVICE_CHARS:
        raise ValidationError(
            f"the tax advice has {len(text)} characters; at most {MAX_ADVICE_CHARS} are kept"
        )
    previous = load_advice(conn, year)
    conn.execute(
        "INSERT INTO tax_advice (year, content, published_by, published_at)"
        " VALUES (?, ?, ?, CURRENT_TIMESTAMP)"
        " ON CONFLICT(year) DO UPDATE SET content = excluded.content,"
        " published_by = excluded.published_by, published_at = excluded.published_at",
        (year, text, username),
    )
    log_audit(
        conn,
        username,
        "publish",
        AUDIT_ENTITY_TYPE,
        year,
        {"content": {"old": previous.content if previous else None, "new": text}},
    )
    published = load_advice(conn, year)
    assert published is not None
    return published


def _link_allowed(url: str) -> bool:
    """markdown-it's own check, and no protocol-relative address.

    ``//host/path`` is another site that reads like a path of this one; the advice has
    no use for it, so it is left as text like a ``javascript:`` link.
    """
    from markdown_it.common.normalize_url import validateLink

    return not url.strip().startswith("//") and validateLink(url)


def _image_as_link(renderer, tokens, idx, options, env) -> str:
    """An image as a link showing its text and its address: nothing loads by itself."""
    from markdown_it.common.utils import escapeHtml

    token = tokens[idx]
    src = str(token.attrGet("src") or "")
    alt = renderer.renderInlineAsText(token.children or [], options, env)
    if not src:
        return escapeHtml(alt)
    shown = f"{alt} ({src})" if alt else src
    return f'<a href="{escapeHtml(src)}" rel="noopener noreferrer">{escapeHtml(shown)}</a>'


def render_advice(content: str) -> str:
    """The advice as HTML. Markdown; any HTML it contains is shown as text, never run.

    Nothing in it is fetched when the page opens: an image is shown as a link with its
    text and its address, so a remote image cannot report the page view to its host
    (the page's Content-Security-Policy forbids remote images as well).
    """
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    md.validateLink = _link_allowed
    md.add_render_rule("image", _image_as_link)
    return md.render(content)
