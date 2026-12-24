"""Financial reports: trial balance, P&L, balance sheet, ledger, unmatched."""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from decimal import Decimal

from komptine.accounts import is_contra_account
from komptine.db import Connection, sql_money_sum
from komptine.exceptions import KomptineError
from komptine.i18n import M_, join_messages

logger = logging.getLogger("komptine.reports")


def _fx_rate_date(date_str: str) -> str:
    """Return the year-end rate date for FX conversion (YYYY-12-31)."""
    return f"{date_str[:4]}-12-31"


@dataclass(frozen=True)
class TrialBalanceRow:
    """A row in the trial balance report."""

    account_code: str
    account_label: str
    opening_debit: Decimal
    opening_credit: Decimal
    period_debit: Decimal
    period_credit: Decimal
    closing_debit: Decimal
    closing_credit: Decimal


@dataclass(frozen=True)
class PnlRow:
    """A row in the P&L report."""

    account_code: str
    account_label: str
    amount: Decimal


@dataclass(frozen=True)
class PnlReport:
    """Profit & Loss report with subtotals.

    ``rows`` carries **at most one row per ``account_code``** — a code that
    accrues both an EUR GL balance and read-time "(derived)" contributions
    (position-register non-EUR flows, injected depreciation, tax provision, FX
    netting) is collapsed to a single authoritative figure by
    :func:`profit_and_loss` before the report is returned.  Consumers may
    therefore key rows by ``account_code`` without clobbering; see the merge
    step at the end of :func:`profit_and_loss`.
    """

    rows: list[PnlRow]
    total_income: Decimal
    total_expenses: Decimal
    result_before_tax: Decimal
    # ISoc + art. 218 majoration — the whole estimated tax debt of the range.
    tax_provision: Decimal
    net_result: Decimal
    # The majoration part of ``tax_provision``, kept separate so
    # the 450 detail can show what the debt is made of.  Zero for every
    # exercise that made its advance payments, owed none, or is exempt.
    tax_majoration: Decimal = Decimal("0")
    # The prior-period part of ``tax_provision``: the cumulative
    # difference between what DEPOSITED exercises were filed with and what the
    # corrected engine now computes for them, recognised in the first exercise
    # that is not BNB-filed.  Kept separate so the P&L and the 450 detail can
    # show "Régularisation impôt exercices antérieurs" as its own line — a
    # reader must be able to tell a correction of filed years apart from this
    # exercise's own tax.  Zero unless a ``filed_provision`` anchor exists.
    tax_catchup: Decimal = Decimal("0")
    # Opening FISCAL losses of the last exercise ending in the range (kept for
    # JSON consumers; the per-exercise chain lives in ``tax_details``).
    carried_losses: Decimal = Decimal("0")
    # One ``biztax.FiscalTax`` per fiscal exercise ending inside the range —
    # the full derivation (base, losses, rates) behind ``tax_provision``
    # (= sum of their ``computed_total``).
    tax_details: tuple = ()
    # Class 69/79 postings of the range: the appropriation of the result, not
    # part of it (69x debit-positive, 79x credit-positive). Outside ``rows``
    # and every total; the balance sheet carries ``appropriation_net`` into
    # the result carried forward. Empty for a BNB-filed exercise, whose 69/79
    # postings stay in the result it was deposited with.
    appropriation_rows: tuple = ()

    @property
    def appropriation_net(self) -> Decimal:
        """What the range's appropriation adds to the result carried forward."""
        return appropriation_net_of(self.appropriation_rows)


@dataclass(frozen=True)
class PnlEntityRow:
    """One entity's net P&L contribution (VAT-excluded)."""

    entity_id: int | None
    entity_name: str
    income: Decimal
    expense: Decimal
    net: Decimal  # income - expense


@dataclass(frozen=True)
class PnlByEntityReport:
    """Income statement broken down by responsible entity.

    Rows are sorted by descending absolute net contribution.  Only booked
    journal entries that resolve to an entity (or the catch-all
    ``(unattributed)`` row) appear in ``rows``.  Derived P&L items that have
    no entity — fixed-asset depreciation, position revaluation, FX
    conversion gains/losses and the tax provision — are summarised in
    ``derived_adjustment`` so that ``entity_net + derived_adjustment``
    reconciles exactly to the P&L ``net_result``.
    """

    rows: list[PnlEntityRow]
    entity_income: Decimal
    entity_expense: Decimal
    entity_net: Decimal
    derived_adjustment: Decimal
    net_result: Decimal


@dataclass(frozen=True)
class BalanceSheetRow:
    """A row in the balance sheet.

    When subrows is set, this row is a group header (net = gross - depreciation).
    """

    account_code: str
    account_label: str
    balance: Decimal
    subrows: tuple[BalanceSheetRow, ...] | None = None


@dataclass(frozen=True)
class BalanceSheet:
    """Balance sheet with assets and liabilities+equity."""

    assets: list[BalanceSheetRow]
    total_assets: Decimal
    liabilities_equity: list[BalanceSheetRow]
    total_liabilities_equity: Decimal


@dataclass(frozen=True)
class CompteCourantCurrencyRow:
    """Balance for a single currency in the compte courant."""

    currency: str
    balance: Decimal
    eur_equivalent: Decimal


@dataclass(frozen=True)
class LedgerRow:
    """A row in an account ledger.

    ``debit``/``credit``/``balance`` are in ``amount_currency`` (``None`` =
    EUR).  A posted non-EUR line that carries a settlement-anchor EUR value
    (``source = "position_anchor"``) shows that EUR value here with the native
    amount preserved in ``original_currency``/``original_amount``; a non-EUR
    balance-sheet line stays native and says so via ``amount_currency``.
    ``source = "position"`` marks a synthetic read-time row from the position
    register (realisation / impairment / écart de conversion).
    ``source = "depreciation"`` marks a shortfall top-up from the fixed-asset
    register (``AMO`` journal code — display and export share these rows).
    """

    entry_date: str
    journal_code: str
    entry_id: int | None
    description: str
    # The single supporting document, or None when the posting has none — or
    # several, in which case read ``document_ids``.  Kept so callers written
    # against the one-document case keep working; ``document_ids`` is the full
    # set and is never a lossy view of it.
    document_id: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal
    original_currency: str | None = None
    original_amount: Decimal | None = None
    document_ids: tuple[str, ...] = ()
    # None = posted journal line; "position" = synthetic position-register row;
    # "position_anchor" = posted line whose EUR anchor value replaced the
    # native amount; "depreciation" = FA-register shortfall
    # top-up (``AMO``); "vat_expansion" = accrual-skew VAT atom.
    source: str | None = None
    # Currency of debit/credit/balance; None = EUR.
    amount_currency: str | None = None
    position_id: int | None = None


@dataclass(frozen=True)
class UnmatchedReport:
    """Bank transactions not booked yet, and documents allocated to no bank payment."""

    unmatched_bank_txns: list[dict]
    unmatched_documents: list[dict]


# PCMN account codes for derived VAT balances.  Both balances are computed
# from ``documents.vat_amount`` at report time — they are never posted as
# journal-entry lines.
VAT_INPUT_ACCOUNT = "411"  # TVA à récupérer (asset)
VAT_OUTPUT_ACCOUNT = "451"  # TVA due (liability)

FX_LOSS_ACCOUNT = "655"  # Écarts de conversion (expense)
FX_GAIN_ACCOUNT = "755"  # Écarts de conversion (income)

# Realised result on disposal of current financial assets: the plus-value account
# (752) and the moins-value account (652). The income statement shows both gross;
# an exercise already deposited keeps the single net line it was deposited with
# (``net_realized_current_asset_result`` and the block in :func:`_pretax_pnl`,
# →DESIGN positions-and-fx).
REALIZED_CURRENT_ASSET_GAIN = "752"  # Plus-values sur réalisation d'actifs circulants (income)
REALIZED_CURRENT_ASSET_LOSS = "652"  # Moins-values sur réalisation d'actifs circulants (expense)

TAX_EXPENSE_ACCOUNT = "670"  # Impôts belges sur le résultat (expense)
TAX_LIABILITY_ACCOUNT = "450"  # Dettes fiscales estimées (liability)

_STANDARD_RATE = Decimal("0.25")
_SME_RATE_REDUCED = Decimal("0.20")
_SME_THRESHOLD = Decimal("100000")

# The limit on the deduction of prior losses (the « corbeille », art. 207 al. 5 CIR92):
# EUR 1,000,000 plus a share of the profit above it. The share is 70 %, and was 40 % for
# a taxable period that started in 2023 (programme law of 26 December 2022, arts. 122 and
# 124: from 1 January 2023, back to 70 % for a period starting from 1 January 2024). The
# losses themselves are those of art. 206.
_BASKET_THRESHOLD = Decimal("1000000")
_BASKET_RATE_ABOVE = Decimal("0.70")
_BASKET_RATE_ABOVE_2023 = Decimal("0.40")


def loss_limit_rate(exercise_start_year: int) -> Decimal:
    """The share of the profit above EUR 1,000,000 that prior losses may offset."""
    return _BASKET_RATE_ABOVE_2023 if exercise_start_year == 2023 else _BASKET_RATE_ABOVE


def _apply_loss_carryforward(
    profit: Decimal,
    carried_losses: Decimal,
    *,
    rate_above: Decimal = _BASKET_RATE_ABOVE,
    limited: bool = True,
) -> tuple[Decimal, Decimal]:
    """Deduct prior losses within the limit of art. 207 al. 5 CIR92.

    ``rate_above`` is the period's share (:func:`loss_limit_rate`). ``limited=False`` lifts
    the limit: al. 6 keeps it off the losses of a small company in its first four taxable
    periods. Returns (taxable_profit, losses_consumed).
    """
    if profit <= Decimal("0") or carried_losses <= Decimal("0"):
        return (max(profit, Decimal("0")), Decimal("0"))

    if not limited or profit <= _BASKET_THRESHOLD:
        max_offset = profit
    else:
        max_offset = _BASKET_THRESHOLD + (profit - _BASKET_THRESHOLD) * rate_above

    consumed = min(max_offset, carried_losses)
    return ((profit - consumed).quantize(Decimal("0.01")), consumed.quantize(Decimal("0.01")))


def compute_tax_provision(
    pre_tax_result: Decimal,
    is_sme: bool = False,
    carried_losses: Decimal = Decimal("0"),
) -> Decimal:
    """Compute Belgian corporate income tax provision.

    Standard rate: 25% flat. SME rate: 20% on first EUR 100k + 25% above.
    Prior losses within the limit of art. 207 al. 5 CIR92: EUR 1M plus 70 % above it.
    """
    if pre_tax_result <= Decimal("0"):
        return Decimal("0")

    taxable, _ = _apply_loss_carryforward(pre_tax_result, carried_losses)

    if taxable <= Decimal("0"):
        return Decimal("0")

    if not is_sme:
        return (taxable * _STANDARD_RATE).quantize(Decimal("0.01"))

    if taxable <= _SME_THRESHOLD:
        return (taxable * _SME_RATE_REDUCED).quantize(Decimal("0.01"))

    reduced = _SME_THRESHOLD * _SME_RATE_REDUCED
    standard = (taxable - _SME_THRESHOLD) * _STANDARD_RATE
    return (reduced + standard).quantize(Decimal("0.01"))


def _is_sme(conn: Connection) -> bool:
    row = conn.execute("SELECT value FROM company_info WHERE key = 'is_sme'").fetchone()
    return row is not None and row["value"].lower() == "true"


def _ouv_141_balance(conn: Connection) -> Decimal:
    """Opening balance of rubric 141 (retained earnings).

    Positive = credit balance (accumulated profits).
    Negative = debit balance (accumulated losses).

    Matched by PREFIX, never by equality: ``141`` is the PCMN rubric, and a
    chart may carry the posting account one or more levels below it (``141000
    Overgedragen verlies``).  An equality test silently returns zero on such a
    chart, and the caller reads that as "no prior losses" — so
    ``compute_fiscal_tax`` anchors the whole loss-carryforward recursion at 0
    and every exercise declares a pool short by the opening balance.  Same
    defect as comparing a 3-character prefix against 6-character
    sub-accounts.  A chart that posts directly to ``141`` is
    unaffected: the prefix is a strict superset of the equality it replaces.
    """
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('credit', minus='debit')}, 0) AS balance "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code LIKE '141%' AND je.journal_code = 'OUV'",
    ).fetchone()
    return Decimal(str(row["balance"])).quantize(Decimal("0.01"))


@dataclass(frozen=True)
class DerivedVatRow:
    """One line of the unified 411 ledger, for document-centric display.

    Built from :func:`account_ledger` so the panel total foots to the ledger
    export (never a second private VAT path).  ``vat_amount`` is the signed
    contribution (debit − credit); ``running_balance`` is the ledger running
    balance after the line.
    """

    tx_date: str
    document_date: str | None
    document_id: str | None
    supplier_or_customer: str
    document_type: str
    vat_amount: Decimal
    running_balance: Decimal
    source: str | None = None  # "vat_expansion" or None (posted 411/451)


def computed_vat_detail(
    conn: Connection,
    account_code: str,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[DerivedVatRow]:
    """Unified 411 detail — byte-identical totals to :func:`account_ledger`.

    Both purchase and sale VAT land on 411; requesting 451 redirects here.
    Rows are the same expansion atoms + real 411/451 postings the ledger
    and its Excel export show, with document identity filled
    in when a supporting pièce is linked.  Display and export cannot diverge.
    """
    if account_code not in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT):
        return []

    ledger = account_ledger(conn, VAT_INPUT_ACCOUNT, from_date=from_date, to_date=to_date)
    doc_ids = sorted({r.document_id for r in ledger if r.document_id})
    docs: dict[str, tuple[str | None, str, str]] = {}
    if doc_ids:
        ph = ",".join("?" for _ in doc_ids)
        for row in conn.execute(
            f"SELECT id, document_date, supplier_or_customer, document_type "
            f"FROM documents WHERE id IN ({ph})",
            doc_ids,
        ).fetchall():
            docs[row["id"]] = (
                row["document_date"],
                row["supplier_or_customer"] or "",
                row["document_type"] or "",
            )

    result: list[DerivedVatRow] = []
    for r in ledger:
        doc_date, supplier, doc_type = (
            docs[r.document_id] if r.document_id and r.document_id in docs else (None, "", "")
        )
        result.append(
            DerivedVatRow(
                tx_date=r.entry_date,
                document_date=doc_date,
                document_id=r.document_id,
                supplier_or_customer=supplier,
                document_type=doc_type,
                vat_amount=r.debit - r.credit,
                running_balance=r.balance,
                source=r.source,
            )
        )
    return result


#: Where the balance sheet carries the earlier years' result (``balance_sheet``
#: groups it under 141 "Report à nouveau"), so the trial balance opens it there.
CARRIED_RESULT_ACCOUNT = "141"


def trial_balance(
    conn: Connection,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[TrialBalanceRow]:
    """Compute the trial balance of a window, opening at the balances on its eve.

    Without ``from_date`` it is :func:`journal_trial_balance` (every entry up to
    ``to_date``). With it, a balance-sheet account (asset, liability, equity)
    opens at its balance on the eve of ``from_date`` — every entry before it, the
    takeover OUV included, and an OUV dated inside the window too — and closes at
    its balance on ``to_date``, as on the balance sheet. A result account
    (income, expense, 69/79 included) opens at zero, and the result of the earlier
    years it carried opens on :data:`CARRIED_RESULT_ACCOUNT`, so the opening
    balances. The movements are :func:`journal_trial_balance`'s for the window.

    An opening made of the OUV alone would lose, from every year after the
    first, the movements of the years before it (all its balance-sheet accounts
    would open and close wrong in SAF-T, the trial-balance exports and the
    closed-year snapshot).
    """
    window = journal_trial_balance(conn, from_date, to_date)
    if from_date is None:
        return window
    return _carry_opening_forward(conn, window, journal_trial_balance(conn, None, to_date))


def _carry_opening_forward(
    conn: Connection,
    window: list[TrialBalanceRow],
    everything: list[TrialBalanceRow],
) -> list[TrialBalanceRow]:
    """Re-open a window's rows at the balances on its eve (see :func:`trial_balance`).

    A balance-sheet account's opening is its closing over every entry up to the
    window's end, less the window's movements; a result account's goes, as the
    earlier years' result, to :data:`CARRIED_RESULT_ACCOUNT`.
    """
    zero, cent = Decimal("0"), Decimal("0.01")
    in_window = {r.account_code: r for r in window}
    up_to_end = {r.account_code: r for r in everything}
    accounts = {
        r["code"]: (r["label"], r["account_type"])
        for r in conn.execute("SELECT code, label, account_type FROM accounts").fetchall()
    }

    def is_result(code: str) -> bool:
        kind = accounts[code][1] if code in accounts else None
        # A derived P&L atom may name an account the chart lacks (651/655/755).
        return kind in ("income", "expense") if kind else code[:1] in ("6", "7")

    opening: dict[str, Decimal] = {}
    for code in set(in_window) | set(up_to_end):
        row = in_window.get(code)
        moved = row.period_debit - row.period_credit if row else zero
        total = up_to_end.get(code)
        before = (total.closing_debit - total.closing_credit if total else zero) - moved
        target = CARRIED_RESULT_ACCOUNT if is_result(code) else code
        opening[target] = opening.get(target, zero) + before

    rows: list[TrialBalanceRow] = []
    for code in sorted(set(opening) | set(in_window)):
        balance = opening.get(code, zero).quantize(cent)
        row = in_window.get(code)
        period_debit = row.period_debit if row else zero
        period_credit = row.period_credit if row else zero
        if balance == zero and period_debit == zero and period_credit == zero:
            continue
        opening_debit = balance if balance > zero else zero
        opening_credit = -balance if balance < zero else zero
        if row:
            label = row.account_label
        elif code in up_to_end:
            label = up_to_end[code].account_label
        else:
            label = (
                accounts[code][0]
                if code in accounts
                else M_("Result carried forward", fr="Résultat reporté")
            )
        rows.append(
            TrialBalanceRow(
                account_code=code,
                account_label=label,
                opening_debit=opening_debit,
                opening_credit=opening_credit,
                period_debit=period_debit,
                period_credit=period_credit,
                closing_debit=opening_debit + period_debit,
                closing_credit=opening_credit + period_credit,
            )
        )
    return rows


def journal_trial_balance(
    conn: Connection,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[TrialBalanceRow]:
    """Compute the journal's trial balance: an OUV opening and the window's movements.

    Opening balances come from OUV journal entries.
    Period movements are all non-OUV entries in the date range.
    Uses bulk GROUP BY queries instead of per-account lookups.
    With a ``from_date`` after the first year this is NOT the balance on the
    window's eve — :func:`trial_balance` is; the BNB appropriation keeps reading
    this form, with which its filed figures were computed.

    When the ledger has positions, non-EUR amounts are EUR-ized through the
    position register: class 6/7 movements at their settlement
    anchor plus the synthetic realisation/impairment/écart atoms, carried B/S
    accounts at their signed EUR carrying — so every row foots to its P&L /
    balance-sheet line.  Fixed-asset depreciation shortfall is added as period
    movement on 63x / 2x9 (same atoms as :func:`account_ledger`), so the TB
    foots to the P&L charge and the ledger.  On a position-free,
    fully-booked-depreciation database the output is unchanged.
    """
    logger.debug("journal_trial_balance: from=%s to=%s", from_date, to_date)
    zero = Decimal("0")

    # Bulk sums are native (all lines); the position overlay below swaps the
    # non-EUR components for their EUR values when the ledger has positions.
    debit_expr = f"COALESCE({sql_money_sum('jel.debit')}, 0)"
    credit_expr = f"COALESCE({sql_money_sum('jel.credit')}, 0)"

    # Bulk opening balances: OUV entries grouped by account.  An OUV entry
    # dated *after* the window end is not this window's opening — an XBRL
    # opening dated 1 January of year N must not bring a 451 balance into a
    # trial balance through 31 December of N-1 — so the window end applies
    # here too, exactly as account_ledger windows every journal.  from_date
    # deliberately does not: an opening before the window start is still the
    # opening the closing column builds on.
    opening_query = (
        f"SELECT jel.account_code, {debit_expr} AS d, {credit_expr} AS c "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.journal_code = 'OUV' "
    )
    opening_params: list = []
    if to_date:
        opening_query += "AND je.entry_date <= ? "
        opening_params.append(to_date)
    opening_query += "GROUP BY jel.account_code"

    opening_data: dict[str, tuple[Decimal, Decimal]] = {}
    for row in conn.execute(opening_query, opening_params).fetchall():
        opening_data[row["account_code"]] = (
            Decimal(str(row["d"])),
            Decimal(str(row["c"])),
        )

    # Bulk period movements: all non-OUV entries in date range grouped by account
    period_query = (
        f"SELECT jel.account_code, {debit_expr} AS d, {credit_expr} AS c "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.journal_code != 'OUV'"
    )
    period_params: list = []
    if from_date:
        period_query += " AND je.entry_date >= ?"
        period_params.append(from_date)
    if to_date:
        period_query += " AND je.entry_date <= ?"
        period_params.append(to_date)
    period_query += " GROUP BY jel.account_code"

    period_data: dict[str, tuple[Decimal, Decimal]] = {}
    for row in conn.execute(period_query, period_params).fetchall():
        period_data[row["account_code"]] = (
            Decimal(str(row["d"])),
            Decimal(str(row["c"])),
        )

    # VAT expansion adjustments: move VAT portion from expense/income accounts
    # to 411/451, derived from document_vat_lines at read time.
    from komptine.journal import vat_expansion_adjustments

    adj, d411, c411, *_ = vat_expansion_adjustments(
        conn,
        from_date=from_date,
        to_date=to_date,
        exclude_ouv=True,
    )

    # Position-register overlay: non-EUR class 6/7 movements are
    # shown at their EUR anchor value plus the synthetic realisation /
    # impairment / écart rows (so the TB foots to the P&L per account), and
    # position-carried B/S accounts at their signed EUR carrying (so the TB
    # foots to the balance sheet).  Empty on a position-free database.
    pos_overlay = position_ledger_overlay(conn, from_date, to_date)

    # FA depreciation shortfall (same atoms as account_ledger / P&L injection).
    dep_period: dict[str, tuple[Decimal, Decimal]] = {}
    for atom in _depreciation_atoms_cached(conn, from_date, to_date, None):
        d, c = dep_period.get(atom.account_code, (zero, zero))
        dep_period[atom.account_code] = (d + atom.debit, c + atom.credit)

    # Collect all account codes with activity.  Accounts carrying only a VAT
    # expansion adjustment (accrual-basis skew: document dated in this period,
    # payment entry booked in another) are included too: their
    # atoms are part of the 411 totals below, so dropping them would unbalance
    # the trial balance.  Accounts that exist only as position-derived P&L
    # (651/655/…) or carrying join through the overlay; FA shortfall-only
    # accounts (e.g. 2429 with no booked OD) join through dep_period.
    all_codes = set(opening_data) | set(period_data) | set(adj) | set(pos_overlay) | set(dep_period)
    if d411 or c411:
        all_codes.add(VAT_INPUT_ACCOUNT)

    # Fetch labels in a single query
    labels: dict[str, str] = {}
    if all_codes:
        ph = ",".join("?" for _ in all_codes)
        for row in conn.execute(
            f"SELECT code, label FROM accounts WHERE code IN ({ph})",
            list(all_codes),
        ).fetchall():
            labels[row["code"]] = row["label"]

    # Build rows from the bulk data, applying VAT expansion adjustments
    cent = Decimal("0.01")
    rows: list[TrialBalanceRow] = []
    for code in sorted(all_codes):
        opening_debit, opening_credit = opening_data.get(code, (zero, zero))
        period_debit, period_credit = period_data.get(code, (zero, zero))

        # Apply VAT expansion: subtract VAT from expense/income accounts
        adj_d, adj_c = adj.get(code, (zero, zero))
        period_debit -= adj_d
        period_credit -= adj_c

        if code == VAT_INPUT_ACCOUNT:
            period_debit += d411
            period_credit += c411

        # FA depreciation shortfall top-up (63x debit / 2x9 credit).
        dep_d, dep_c = dep_period.get(code, (zero, zero))
        period_debit += dep_d
        period_credit += dep_c

        # Apply the position overlay: drop the native non-EUR sums, add the
        # EUR anchor/synthetic atoms, and value carried B/S accounts at their
        # signed EUR carrying (opening at the period-open boundary, movement =
        # Δcarrying).  Quantized: the touched sums mix two REAL aggregates.
        ov = pos_overlay.get(code)
        if ov is not None:
            xd, xc = ov["excl_ouv"]
            opening_debit -= xd
            opening_credit -= xc
            xd, xc = ov["excl_period"]
            period_debit -= xd
            period_credit -= xc
            period_debit += ov["derived_debit"]
            period_credit += ov["derived_credit"]
            if ov["carry_close_signed"] is not None:
                carry_open = ov["carry_open_signed"]
                if carry_open >= zero:
                    opening_debit += carry_open
                else:
                    opening_credit += -carry_open
                delta = ov["carry_close_signed"] - carry_open
                if delta >= zero:
                    period_debit += delta
                else:
                    period_credit += -delta
            opening_debit = opening_debit.quantize(cent)
            opening_credit = opening_credit.quantize(cent)
            period_debit = period_debit.quantize(cent)
            period_credit = period_credit.quantize(cent)

        if all(v == zero for v in (opening_debit, opening_credit, period_debit, period_credit)):
            continue

        lbl = labels.get(code, code)

        rows.append(
            TrialBalanceRow(
                account_code=code,
                account_label=lbl,
                opening_debit=opening_debit,
                opening_credit=opening_credit,
                period_debit=period_debit,
                period_credit=period_credit,
                closing_debit=opening_debit + period_debit,
                closing_credit=opening_credit + period_credit,
            )
        )

    rows.sort(key=lambda r: r.account_code)
    return rows


def net_realized_current_asset_result(gain: Decimal, loss: Decimal) -> tuple[Decimal, Decimal]:
    """Collapse a gross 752 gain and 652 loss into a single net side.

    Both inputs are non-negative magnitudes as they appear in the income
    statement (752 positive = income, 652 positive = expense).  Returns
    ``(net_gain, net_loss)`` where at most one is non-zero: a net plus-value
    lands on 752 (``net_loss == 0``), a net moins-value on 652
    (``net_gain == 0``), and an exact wash returns ``(0, 0)``.  The net is
    ``gain - loss``, so the bottom-line result is preserved exactly.
    """
    net = gain - loss
    if net >= Decimal("0"):
        return net, Decimal("0")
    return Decimal("0"), -net


def _vat_expansion_adjustments_cached(conn: Connection, from_date: str, to_date: str, _cache: dict):
    """Memoised ``vat_expansion_adjustments`` for the P&L/DNA window variant.

    The fiscal-tax replay runs both the pre-tax P&L and the DNA report for
    the same per-year windows, and this query is the expensive part of each —
    memoise it in the shared cache so each window pays it once.
    """
    key = ("vatadj", from_date, to_date)
    if key in _cache:
        return _cache[key]
    from komptine.journal import vat_expansion_adjustments

    result = vat_expansion_adjustments(conn, from_date=from_date, to_date=to_date, exclude_ouv=True)
    _cache[key] = result
    return result


def _position_pnl_details_cached(conn: Connection, from_date: str, to_date: str, _cache: dict):
    """Memoised ``position_pnl_details`` for one full calendar year.

    The atoms behind :func:`_position_pnl_breakdown_cached`, kept so the DNA
    report can read the impairments and realisations of share positions
    (BizTax 1217) without computing the register a second time.
    """
    key = ("position_pnl_details", from_date, to_date)
    if key not in _cache:
        from komptine.positions import position_pnl_details

        _cache[key] = tuple(position_pnl_details(conn, from_date, to_date))
    return _cache[key]


def _position_pnl_breakdown_cached(
    conn: Connection, from_date: str, to_date: str, _cache: dict
) -> dict[str, Decimal]:
    """Memoised ``position_pnl_breakdown`` for one full calendar year.

    The pre-tax P&L and the DNA report both value non-EUR class 6/7 lines at
    their settlement anchor, over the same per-year windows — one computation
    serves both, so the DNA add-back and the P&L cannot value a line twice
    differently.
    """
    key = ("position_pnl", from_date, to_date)
    if key not in _cache:
        from komptine.positions import pnl_breakdown_of

        _cache[key] = pnl_breakdown_of(
            _position_pnl_details_cached(conn, from_date, to_date, _cache)
        )
    return _cache[key]


@dataclass(frozen=True)
class _PretaxPnl:
    """P&L rows and totals BEFORE the 670 tax-provision injection.

    This is the only P&L the fiscal engine (``biztax.compute_fiscal_tax``)
    may consume: the provision it computes is what :func:`profit_and_loss`
    injects, so letting the engine read the injecting P&L would recurse.

    ``appropriation_rows`` are the class 69/79 postings of the window, kept
    out of ``rows`` and of every total (see :func:`_appropriation_split`).
    """

    rows: tuple[PnlRow, ...]
    total_income: Decimal
    total_expenses: Decimal
    result_before_tax: Decimal
    appropriation_rows: tuple[PnlRow, ...] = ()


def appropriation_net_of(rows) -> Decimal:
    """What appropriation rows add to the result carried forward (credit − debit).

    69x rows carry the debit-positive amount of an allocation, 79x rows the
    credit-positive amount of a drawing (:func:`_appropriation_split`).
    """
    total = Decimal("0")
    for r in rows:
        total += r.amount if r.account_code.startswith("79") else -r.amount
    return total


def _appropriation_split(
    conn: Connection,
    acct_by_code: dict,
    adj: dict,
    from_date: str,
    to_date: str,
    _cache: dict,
) -> list[PnlRow]:
    """Take classes 69/79 out of the P&L rows; return them as appropriation rows.

    69/79 appropriate the result (``accounts.is_appropriation_account``): a
    dotation to the reserves, a dividend or a carried-forward balance is not a
    charge of the year. Summed into the result, a booked D 6920 / C 130 cut the
    pre-tax result, the ISoc base and 9905, and section 5 then subtracted it a
    second time (9904 ≠ 9905, CBSO va_04.00.0_0012). The rows leave
    ``acct_by_code`` (mutated in place) and come back as ``PnlRow``s — 69x
    debit-positive, 79x credit-positive — which the balance sheet adds to the
    year's carried-forward result and section 5 reads from the trial balance.

    A line dated in a BNB-filed exercise (``year_close.bnb_filed_calendar_years``)
    stays in the result: those accounts were deposited, and a filed year keeps
    its figures. A database without 69/79 postings never reaches the query below.
    """
    from komptine.accounts import is_appropriation_account

    codes = [c for c in acct_by_code if is_appropriation_account(c)]
    if not codes:
        return []
    key = ("bnb_filed_years",)
    if key not in _cache:
        from komptine.year_close import bnb_filed_calendar_years

        _cache[key] = bnb_filed_calendar_years(conn)
    filed: frozenset[int] = _cache[key]
    window_years = set(range(int(from_date[:4]), int(to_date[:4]) + 1))

    zero = Decimal("0")
    # Per code: (open debit, open credit, filed debit, filed credit).
    parts: dict[str, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    if not window_years & filed:
        for code in codes:
            row = acct_by_code[code]
            parts[code] = (
                Decimal(str(row["total_debit"])),
                Decimal(str(row["total_credit"])),
                zero,
                zero,
            )
    elif window_years - filed:
        ph = ",".join("?" for _ in codes)
        for r in conn.execute(
            "SELECT jel.account_code AS code, CAST(SUBSTR(je.entry_date, 1, 4) AS INTEGER) AS yr, "
            f"COALESCE({sql_money_sum('jel.debit')}, 0) AS d, "
            f"COALESCE({sql_money_sum('jel.credit')}, 0) AS c "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON jel.entry_id = je.id "
            "WHERE je.journal_code != 'OUV' "
            "AND je.entry_date >= ? AND je.entry_date <= ? "
            "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
            f"AND jel.account_code IN ({ph}) "
            "GROUP BY jel.account_code, yr",
            (from_date, to_date, *codes),
        ).fetchall():
            od, oc, fd, fc = parts.get(r["code"], (zero, zero, zero, zero))
            d, c = Decimal(str(r["d"])), Decimal(str(r["c"]))
            if r["yr"] in filed:
                parts[r["code"]] = (od, oc, fd + d, fc + c)
            else:
                parts[r["code"]] = (od + d, oc + c, fd, fc)

    rows: list[PnlRow] = []
    for code in codes:
        if code not in parts:
            continue
        row = acct_by_code[code]
        debit, credit, filed_debit, filed_credit = parts[code]
        if debit == zero and credit == zero:
            continue
        if filed_debit == zero and filed_credit == zero:
            # The account leaves the P&L entirely, with its VAT adjustment.
            adj_d, adj_c = adj.get(code, (zero, zero))
            debit -= adj_d
            credit -= adj_c
            del acct_by_code[code]
        else:
            # A window across a filed and an open exercise: the filed lines
            # (and any VAT adjustment) stay in the result.
            acct_by_code[code] = {
                "code": code,
                "label": row["label"],
                "account_type": row["account_type"],
                "total_debit": filed_debit,
                "total_credit": filed_credit,
            }
        amount = credit - debit if code.startswith("79") else debit - credit
        if amount != zero:
            rows.append(PnlRow(account_code=code, account_label=row["label"], amount=amount))
    return rows


def _pretax_pnl(
    conn: Connection,
    from_date: str,
    to_date: str,
    *,
    _cache: dict | None = None,
) -> _PretaxPnl:
    """Compute the pre-tax P&L for the given date range.

    Class 6 = expenses, Class 7 = income.  Depreciation (630x) is injected
    on the fly from the fixed-asset register, net of any dotation OD already
    booked in the journal (shortfall-aware — see
    :func:`komptine.fixed_assets.depreciation_shortfall_by_account`): register-only
    books get the full injection, booked ODs flow through the journal rows
    and suppress it.  Requires a full calendar year range to include
    depreciation.
    """
    if _cache is None:
        _cache = {}
    cache_key = ("pretax", from_date, to_date)
    if cache_key in _cache:
        return _cache[cache_key]

    rows: list[PnlRow] = []
    total_income = Decimal("0")
    total_expenses = Decimal("0")

    # EUR / untagged class 6-7 only.  Non-EUR income/expense is NOT converted
    # at the year-end rate here — its EUR value comes from the settlement
    # anchor via position_pnl_breakdown (see below).
    acct_rows = conn.execute(
        "SELECT a.code, a.label, a.account_type, "
        f"COALESCE({sql_money_sum('jel.debit')}, 0) as total_debit, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) as total_credit "
        "FROM accounts a "
        "JOIN journal_entry_lines jel ON a.code = jel.account_code "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.journal_code != 'OUV' "
        "AND je.entry_date >= ? AND je.entry_date <= ? "
        "AND (a.account_type = 'expense' OR a.account_type = 'income') "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "GROUP BY a.code "
        "ORDER BY a.code",
        (from_date, to_date),
    ).fetchall()

    # VAT expansion: subtract VAT from expense/income gross amounts
    adj, *_ = _vat_expansion_adjustments_cached(conn, from_date, to_date, _cache)

    # Index actual GL rows by code
    acct_by_code = {row["code"]: row for row in acct_rows}

    # Never drop a VAT adjustment: accrual-basis skew (a document
    # dated in this period whose payment entry is booked in another period, or
    # an account whose gross lines are all non-EUR) can leave an account with
    # a VAT adjustment but no gross row above.  The balance-sheet 411/451
    # totals include the same cent-quantized atoms unconditionally, so
    # dropping the adjustment here would shift the net result and break
    # assets == liabilities + equity whenever lines move between accounts.
    # Materialise those accounts with zero gross instead.
    adj_only = sorted(set(adj) - set(acct_by_code))
    if adj_only:
        ph = ",".join("?" for _ in adj_only)
        for arow in conn.execute(
            f"SELECT code, label, account_type FROM accounts WHERE code IN ({ph}) "
            "AND account_type IN ('expense', 'income')",
            adj_only,
        ).fetchall():
            acct_by_code[arow["code"]] = {
                "code": arow["code"],
                "label": arow["label"],
                "account_type": arow["account_type"],
                "total_debit": 0,
                "total_credit": 0,
            }

    # Classes 69/79 appropriate the result instead of forming it.
    appropriation_rows = _appropriation_split(conn, acct_by_code, adj, from_date, to_date, _cache)

    for code in sorted(acct_by_code):
        row = acct_by_code[code]
        debit = Decimal(str(row["total_debit"]))
        credit = Decimal(str(row["total_credit"]))
        label = row["label"]
        acct_type = row["account_type"]

        adj_d, adj_c = adj.get(code, (Decimal("0"), Decimal("0")))
        debit -= adj_d
        credit -= adj_c

        if acct_type == "expense":
            amount = debit - credit
            total_expenses += amount
        else:
            amount = credit - debit
            total_income += amount

        if amount != Decimal("0"):
            rows.append(
                PnlRow(
                    account_code=code,
                    account_label=label,
                    amount=amount,
                )
            )

    # Inject fixed-asset depreciation as synthetic expense rows (issue #5),
    # net of any dotation OD already booked in the journal for the same
    # window (booked-OD convention) — the journal rows above carry the booked
    # part, so injecting the full register expectation would double-count.
    # depreciation_shortfall_by_account requires a single full calendar year,
    # so loop per-year when the period spans multiple years.
    from komptine.fixed_assets import depreciation_shortfall_by_account

    dep_by_account: dict[str, Decimal] = {}
    for _yr in range(int(from_date[:4]), int(to_date[:4]) + 1):
        _yr_start = f"{_yr}-01-01"
        _yr_end = f"{_yr}-12-31"
        if _yr_start >= from_date and _yr_end <= to_date:
            for _acct, _shortfall in depreciation_shortfall_by_account(
                conn, _yr_start, _yr_end
            ).items():
                dep_by_account[_acct] = dep_by_account.get(_acct, Decimal("0")) + _shortfall
    for account_code, amount in sorted(dep_by_account.items()):
        if amount == Decimal("0"):
            continue
        label_row = conn.execute(
            "SELECT label FROM accounts WHERE code = ?", (account_code,)
        ).fetchone()
        label = label_row["label"] if label_row else account_code
        rows.append(PnlRow(account_code=account_code, account_label=label, amount=amount))
        total_expenses += amount

    # Non-EUR P&L: sourced SOLELY from the position register and settlement
    # anchors — never the year-end rate.  position_pnl_breakdown attributes
    # each non-EUR class 6-7 flow to its real account at its anchor value, and
    # routes pure revaluation to 655/755 and realisations to 752/652.  Its
    # total equals Δ(net_position_carrying) − funding_into_positions, so the
    # books balance by construction.
    pos_pnl: dict[str, Decimal] = {}
    for _yr in range(int(from_date[:4]), int(to_date[:4]) + 1):
        _ys, _ye = f"{_yr}-01-01", f"{_yr}-12-31"
        if _ye <= to_date and _ys >= from_date:
            for code, amount in _position_pnl_breakdown_cached(conn, _ys, _ye, _cache).items():
                pos_pnl[code] = pos_pnl.get(code, Decimal("0")) + amount
    for account_code, amount in sorted(pos_pnl.items()):
        if amount == Decimal("0"):
            continue
        label_row = conn.execute(
            "SELECT label, account_type FROM accounts WHERE code = ?",
            (account_code,),
        ).fetchone()
        label = label_row["label"] if label_row else account_code
        acct_type = label_row["account_type"] if label_row else "expense"
        rows.append(PnlRow(account_code, M_("{label} (derived)", label=label), amount))
        if acct_type == "expense":
            total_expenses += amount
        else:
            total_income += amount

    result_before_tax = total_income - total_expenses

    # Net FX rows (655/755) across all sources (cross-currency gap,
    # position corrections) into a single gain or loss line.
    # Adjust total_income/total_expenses to match — they were accumulated
    # pre-netting and must reflect the post-netting single line.
    fx_codes = {FX_LOSS_ACCOUNT, FX_GAIN_ACCOUNT}
    fx_net = Decimal("0")
    fx_gains_gross = Decimal("0")
    fx_losses_gross = Decimal("0")
    non_fx = []
    for r in rows:
        if r.account_code in fx_codes:
            if r.account_code == FX_GAIN_ACCOUNT:
                fx_net += r.amount
                fx_gains_gross += r.amount
            else:
                fx_net -= r.amount
                fx_losses_gross += r.amount
        else:
            non_fx.append(r)
    rows = non_fx
    total_income -= fx_gains_gross
    total_expenses -= fx_losses_gross
    fx_label = M_(
        "{label} (derived)",
        label=M_("Currency translation differences", fr="Écarts de conversion des devises"),
    )
    if fx_net > Decimal("0"):
        rows.append(PnlRow(FX_GAIN_ACCOUNT, fx_label, fx_net))
        total_income += fx_net
    elif fx_net < Decimal("0"):
        rows.append(PnlRow(FX_LOSS_ACCOUNT, fx_label, -fx_net))
        total_expenses += -fx_net

    # The realised gains (752) and losses (652) on current financial assets show
    # gross: charges and income are not netted (royal decree of 29 April 2019,
    # art. 3:2 §2). They were shown as one net line until this rule, and the deposits
    # of those years carry it: a window that lies wholly in exercises already at the
    # BNB keeps that form, on whichever side the net falls. Net-neutral either way, so
    # result_before_tax / tax_provision computed above are unaffected, and the journal
    # entries and trial balance are gross in both (→DESIGN positions-and-fx).
    realized_gain_gross = Decimal("0")
    realized_loss_gross = Decimal("0")
    non_realized = []
    for r in rows:
        if r.account_code == REALIZED_CURRENT_ASSET_GAIN:
            realized_gain_gross += r.amount
        elif r.account_code == REALIZED_CURRENT_ASSET_LOSS:
            realized_loss_gross += r.amount
        else:
            non_realized.append(r)
    net_as_deposited = False
    if realized_gain_gross or realized_loss_gross:
        filed_key = ("bnb_filed_years",)
        if filed_key not in _cache:
            from komptine.year_close import bnb_filed_calendar_years

            _cache[filed_key] = bnb_filed_calendar_years(conn)
        window_years = set(range(int(from_date[:4]), int(to_date[:4]) + 1))
        net_as_deposited = window_years <= _cache[filed_key]
    if net_as_deposited:
        rows = non_realized
        total_income -= realized_gain_gross
        total_expenses -= realized_loss_gross
        net_gain, net_loss = net_realized_current_asset_result(
            realized_gain_gross, realized_loss_gross
        )
        if net_gain != Decimal("0"):
            label_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?",
                (REALIZED_CURRENT_ASSET_GAIN,),
            ).fetchone()
            label = label_row["label"] if label_row else REALIZED_CURRENT_ASSET_GAIN
            rows.append(PnlRow(REALIZED_CURRENT_ASSET_GAIN, label, net_gain))
            total_income += net_gain
        elif net_loss != Decimal("0"):
            label_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?",
                (REALIZED_CURRENT_ASSET_LOSS,),
            ).fetchone()
            label = label_row["label"] if label_row else REALIZED_CURRENT_ASSET_LOSS
            rows.append(PnlRow(REALIZED_CURRENT_ASSET_LOSS, label, net_loss))
            total_expenses += net_loss

    pretax_result = _PretaxPnl(
        rows=tuple(rows),
        total_income=total_income,
        total_expenses=total_expenses,
        result_before_tax=result_before_tax,
        appropriation_rows=tuple(appropriation_rows),
    )
    _cache[cache_key] = pretax_result
    return pretax_result


def profit_and_loss(
    conn: Connection,
    from_date: str,
    to_date: str,
    *,
    _cache: dict | None = None,
) -> PnlReport:
    """Compute Profit & Loss report for the given date range.

    Wraps :func:`_pretax_pnl` (see its docstring for what the rows carry) and
    injects the synthetic 670 income-tax charge from the BizTax fiscal
    computation: for every fiscal exercise ENDING inside the
    range, ``biztax.compute_fiscal_tax`` derives pre-tax result + non-tax DNA
    − investment deduction − fiscal loss carryforward → SME/standard rates.
    The full per-exercise breakdown is exposed as ``PnlReport.tax_details``.
    Neither an enrolled assessment nor an accroissement d'impôt
    (art. 444 CIR92 — the administration's sanction, not a declaration figure)
    ever enters this charge.

    The fiscal engine consumes only the pre-tax path, so the recursion
    provision→P&L→provision is structurally impossible.
    """
    if _cache is not None and (from_date, to_date) in _cache:
        return _cache[(from_date, to_date)]

    # Always memoize within a single computation.  The fiscal-tax injection
    # replays every prior exercise's pre-tax P&L, and each replayed year
    # replays its own priors — without a shared cache this recursion is
    # exponential.  A top-level caller passing no cache previously defeated
    # the memoization entirely; create one here so the recursion stays linear
    # in the number of years.
    if _cache is None:
        _cache = {}

    core = _pretax_pnl(conn, from_date, to_date, _cache=_cache)

    from komptine.biztax import fiscal_details_for_range

    tax_details = fiscal_details_for_range(conn, from_date, to_date, _cache=_cache)
    # ISoc + the art. 218 majoration for absent advance payments.
    # The majoration is part of the estimated tax debt, not a memo item: at the
    # balance-sheet date every VA deadline has passed, so it is certain and
    # determinable rather than contingent, and it is enrolled together with the
    # tax.  Rubric 450 is *dettes fiscales estimées* and this charge must be the
    # best estimate of what will actually be enrolled, so leaving a
    # knowable component out would understate the debt.  It stays OUT of
    # ``FiscalTax.computed_total`` — that is the art. 215–217 tax Cadre VIII
    # declares — and is added only here, where the accounts are formed.
    #
    # A DEPOSITED exercise is pinned to the provision it was filed with
    # : the synthetic provision is recomputed on every render, so
    # without this a later engine correction silently restates annual accounts
    # already at the BNB.  Belgian practice corrects a prior-period error in
    # the exercise of constatation, not by restating the deposit — so the
    # cumulative difference is carried into the first non-filed exercise as a
    # separate charge (``_filed_provision_catchup`` below).  The pin lives
    # here, on the accounts path, and NEVER in ``compute_fiscal_tax``: the
    # declared tax (Cadre VIII, the BizTax PDF, the XBRL) stays komptine's own
    # corrected computation.  No anchor rows ⇒ byte-identical behaviour.
    anchors = _load_filed_provisions(conn)
    tax_provision = sum(
        (
            anchors[d.year].amount if d.year in anchors else d.total_with_majoration
            for d in tax_details
        ),
        Decimal("0"),
    ).quantize(Decimal("0.01"))
    # The majoration split is a disclosure of what the debt is made of.  A
    # pinned exercise reports the majoration it was deposited with, which is not
    # held separately — so an anchored year contributes none, and the 450
    # detail shows the pinned amount as estimated tax alone.
    tax_majoration = sum(
        (Decimal("0") if d.year in anchors else d.va_majoration_amount for d in tax_details),
        Decimal("0"),
    ).quantize(Decimal("0.01"))
    catchup = _filed_provision_catchup(conn, tax_details, anchors, _cache=_cache)

    rows = list(core.rows)
    total_income = core.total_income
    total_expenses = core.total_expenses
    result_before_tax = core.result_before_tax

    # The prior-period catch-up rides on 670 together with the year's own
    # provision, and is surfaced separately through ``PnlReport.tax_catchup``
    # rather than as a second ``rows`` entry: the by-account-code collapse
    # below is load-bearing (the BNB aggregation and the by-year matrix pivot
    # on it), so two 670 rows would be merged back into one anyway.
    # Presentation splits the line, exactly as the balance sheet already splits
    # 450 into "Impôt estimé {yr}" / "Majoration VA {yr}".
    tax_charge = (tax_provision + catchup).quantize(Decimal("0.01"))
    if tax_charge != Decimal("0"):
        label_row = conn.execute(
            "SELECT label FROM accounts WHERE code = ?",
            (TAX_EXPENSE_ACCOUNT,),
        ).fetchone()
        label = (
            label_row["label"]
            if label_row
            else M_("Belgian income taxes", fr="Impôts belges sur le résultat")
        )
        rows.append(
            PnlRow(
                account_code=TAX_EXPENSE_ACCOUNT,
                account_label=M_("{label} (derived)", label=label),
                amount=tax_charge,
            )
        )
        total_expenses += tax_charge

    # Collapse rows that share an account code into a single authoritative row.
    # A code can legitimately receive several PnlRow atoms: the EUR GL balance
    # (first loop) plus read-time "(derived)" contributions from the position
    # register (non-EUR income/expense — e.g. 703 foreign-currency sales),
    # injected fixed-asset depreciation, the tax provision and FX netting.  Their
    # sum is the account's real P&L figure.  Emitting them as separate same-code
    # rows silently breaks any consumer that pivots by account_code — the by-year
    # matrix undercounted 703 to the tiny derived part alone (all other legs
    # clobbered).  Merge here so ``PnlReport.rows`` holds one row per code for
    # every consumer (single-year page, by-year matrix, BNB aggregation, JSON /
    # Excel exports).  Totals are accumulated independently above, so this is
    # display-only and leaves net_result untouched.  The plain GL label wins over
    # a "(derived)" one; a zero net (GL +X vs derived -X) drops out, matching the
    # per-row ``if amount != 0`` guard used when the rows were first appended.
    merged: dict[str, PnlRow] = {}
    for r in rows:
        existing = merged.get(r.account_code)
        if existing is None:
            merged[r.account_code] = r
            continue
        label = existing.account_label
        if label.endswith("(derived)") and not r.account_label.endswith("(derived)"):
            label = r.account_label
        merged[r.account_code] = PnlRow(
            account_code=r.account_code,
            account_label=label,
            amount=existing.amount + r.amount,
        )
    rows = [r for r in merged.values() if r.amount != Decimal("0")]

    rows.sort(key=lambda r: r.account_code)
    result = PnlReport(
        rows=rows,
        total_income=total_income,
        total_expenses=total_expenses,
        result_before_tax=result_before_tax,
        # The whole 670 charge of the range: this exercise's own provision plus
        # any prior-period catch-up.  ``balance_sheet`` sums this into 450, so
        # the liability ends up at the corrected total even though each filed
        # year reports the figure it was deposited with.
        tax_provision=tax_charge,
        tax_majoration=tax_majoration,
        tax_catchup=catchup,
        net_result=total_income - total_expenses,
        carried_losses=(tax_details[-1].opening_fiscal_losses if tax_details else Decimal("0")),
        tax_details=tax_details,
        appropriation_rows=core.appropriation_rows,
    )
    _cache[(from_date, to_date)] = result
    return result


def _load_filed_provisions(conn: Connection) -> dict:
    """Deposited-provision anchors by year, ``{}`` when none.

    Tolerates the table being absent, so hand-built test schemas and a fresh
    instance read no anchor.
    """
    from komptine.biztax import load_all_filed_provisions

    try:
        return load_all_filed_provisions(conn)
    except Exception:
        return {}


def _filed_provision_catchup(
    conn: Connection,
    tax_details: tuple,
    anchors: dict,
    *,
    _cache: dict | None = None,
) -> Decimal:
    """Prior-period tax catch-up recognised in this range, if any.

    Σ over anchored (= deposited) exercises of ``computed − filed``, recognised
    in the **first exercise that is not BNB-filed** — the exercise of
    constatation.  A deposited year is never restated: it reports the figure it
    was filed with, and the whole accumulated difference lands here, once.

    Returns zero unless this range covers exactly that exercise, so every other
    period is untouched.  Zero anchors ⇒ always zero.

    A year whose definitive assessment was written off (``tax_write_offs``)
    already carries part of its excess in a booked 671, so what it still owes
    the ledger is ``max(computed, borne) − filed − written off``: the 671 is
    netted, not charged a second time, and the borne figure is a floor — the
    réclamation window has lapsed, so the company bears at least that whatever
    the engine computes, while a computed tax above it stays owed exactly as
    ``write_off_due`` leaves it.
    """
    if not anchors or not tax_details:
        return Decimal("0")

    from komptine.biztax import compute_fiscal_tax, load_tax_write_off
    from komptine.year_close import is_bnb_filed

    # The catch-up year: the earliest exercise after every anchored one that is
    # not itself deposited.  Derived, never stored — a year becoming filed must
    # move it forward on its own.
    start = max(anchors) + 1
    catchup_year = None
    for candidate in range(start, start + 25):
        try:
            if not is_bnb_filed(conn, candidate):
                catchup_year = candidate
                break
        except Exception:
            return Decimal("0")
    if catchup_year is None:
        return Decimal("0")
    if not any(d.year == catchup_year for d in tax_details):
        return Decimal("0")

    total = Decimal("0")
    for year, rec in sorted(anchors.items()):
        try:
            fiscal = compute_fiscal_tax(conn, year, _cache=_cache)
        except Exception:
            continue
        owed = fiscal.total_with_majoration
        recognised = rec.amount
        write_off = load_tax_write_off(conn, year)
        if write_off is not None:
            borne = (
                write_off.borne_amount
                if write_off.borne_amount is not None
                else write_off.enrolled_amount
            )
            owed = max(owed, borne)
            recognised += write_off.amount
        total += owed - recognised
    return total.quantize(Decimal("0.01"))


def _entry_entity_map(conn: Connection, from_date: str, to_date: str) -> dict[int, int | None]:
    """Map each booked journal entry in the period to its responsible entity.

    Resolution mirrors the document/bank linkage used elsewhere:

    1. Bank-transaction entries take ``bank_transactions.entity_id``.
    2. Failing that, the single distinct allocated document entity.
    3. Non-bank OD entries resolve through ``entry_document_links``.

    Entries that resolve ambiguously (batch payments spanning several
    entities) or not at all map to ``None`` (the ``(unattributed)`` bucket).
    Built with three set-based queries rather than per-entry lookups.
    """
    base = conn.execute(
        "SELECT je.id AS entry_id, je.bank_transaction_id AS btx, "
        "bt.entity_id AS bt_entity "
        "FROM journal_entries je "
        "LEFT JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "WHERE je.journal_code != 'OUV' "
        "AND je.entry_date >= ? AND je.entry_date <= ?",
        (from_date, to_date),
    ).fetchall()

    alloc_entities: dict[int, set[int]] = {}
    for r in conn.execute(
        "SELECT a.bank_transaction_id AS btx, d.entity_id AS eid "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "WHERE d.entity_id IS NOT NULL "
        "GROUP BY a.bank_transaction_id, d.entity_id"
    ).fetchall():
        alloc_entities.setdefault(r["btx"], set()).add(int(r["eid"]))

    edl_entities: dict[int, set[int]] = {}
    for r in conn.execute(
        "SELECT edl.entry_id AS entry_id, d.entity_id AS eid "
        "FROM entry_document_links edl "
        "JOIN documents d ON d.id = edl.document_id AND d.is_void = 0 "
        "WHERE d.entity_id IS NOT NULL "
        "GROUP BY edl.entry_id, d.entity_id"
    ).fetchall():
        edl_entities.setdefault(r["entry_id"], set()).add(int(r["eid"]))

    def _single(candidates: set[int] | None) -> int | None:
        if candidates and len(candidates) == 1:
            return next(iter(candidates))
        return None

    mapping: dict[int, int | None] = {}
    for r in base:
        entry_id = r["entry_id"]
        if r["bt_entity"] is not None:
            mapping[entry_id] = int(r["bt_entity"])
        elif r["btx"] is not None:
            mapping[entry_id] = _single(alloc_entities.get(r["btx"]))
        else:
            mapping[entry_id] = _single(edl_entities.get(entry_id))
    return mapping


def pnl_by_entity(
    conn: Connection,
    from_date: str,
    to_date: str,
    *,
    _pnl_cache: dict | None = None,
) -> PnlByEntityReport:
    """Income statement broken down by the entity responsible for each entry.

    Amounts are net of recoverable VAT and converted to EUR at the year-end
    rate, mirroring :func:`profit_and_loss` exactly so that the per-entity
    contributions reconcile to the income statement.  The VAT netting reuses
    the same proportion- and DNA-aware logic as
    :func:`komptine.journal.vat_expansion_adjustments`, re-keyed from accounts to
    the entity responsible for each entry.

    Entries with no resolvable entity are grouped under ``(unattributed)``.
    Derived P&L items without an entity (depreciation, position revaluation,
    FX conversion, tax provision) are folded into ``derived_adjustment`` so
    that ``entity_net + derived_adjustment == net_result``.  Rows are sorted
    by descending absolute net contribution.

    Implemented with a handful of set-based queries (no per-entry round
    trips), so it stays responsive against the remote database.

    ``_pnl_cache`` is forwarded to :func:`profit_and_loss` so that a caller
    computing several years (e.g. the all-years matrix) shares the recursive
    carried-loss replay across years instead of repeating it per year.
    """
    from komptine.journal import (
        _PURCHASE_TYPES,
        _payroll_entity_id,
        split_entry_document_weights,
    )
    from komptine.vat import load_vat_deductibility_overrides, resolve_vat_deductibility

    entry_entity = _entry_entity_map(conn, from_date, to_date)
    vat_overrides = load_vat_deductibility_overrides(conn)

    income_by_entity: dict[int | None, Decimal] = {}
    expense_by_entity: dict[int | None, Decimal] = {}

    # 1. Gross EUR class 6/7 totals per entry (EUR/untagged only), like
    #    profit_and_loss.  Non-EUR income/expense is not converted at the
    #    year-end rate here; its EUR value flows through the position register
    #    and lands in ``derived_adjustment`` below (it has no per-entity GL
    #    home), keeping entity_net + derived_adjustment == net_result.
    #    Classes 69/79 appropriate the result (``_appropriation_split``): their
    #    lines sit outside every entity row, except in a BNB-filed exercise,
    #    whose result keeps them.
    gross_rows = conn.execute(
        "SELECT je.id AS entry_id, acc.account_type AS account_type, "
        "je.entry_date AS entry_date, "
        "CASE WHEN substr(jel.account_code, 1, 2) IN ('69', '79') THEN 1 ELSE 0 END "
        "AS appropriation, "
        f"COALESCE({sql_money_sum('jel.debit')}, 0) AS total_debit, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) AS total_credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "WHERE je.journal_code != 'OUV' "
        "AND je.entry_date >= ? AND je.entry_date <= ? "
        "AND (acc.account_type = 'expense' OR acc.account_type = 'income') "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "GROUP BY je.id, acc.account_type, appropriation",
        (from_date, to_date),
    ).fetchall()

    filed_years: frozenset[int] = frozenset()
    if any(row["appropriation"] for row in gross_rows):
        from komptine.year_close import bnb_filed_calendar_years

        filed_years = bnb_filed_calendar_years(conn)
    entry_year = {row["entry_id"]: int(row["entry_date"][:4]) for row in gross_rows}

    def _appropriated(entry_id: int, account_code: str) -> bool:
        """A 69/79 line outside a filed exercise: not part of the result."""
        if not account_code.startswith(("69", "79")):
            return False
        return entry_year.get(entry_id) not in filed_years

    for row in gross_rows:
        if row["appropriation"] and entry_year[row["entry_id"]] not in filed_years:
            continue
        eid = entry_entity.get(row["entry_id"])
        debit = Decimal(str(row["total_debit"]))
        credit = Decimal(str(row["total_credit"]))
        if row["account_type"] == "expense":
            expense_by_entity[eid] = expense_by_entity.get(eid, Decimal("0")) + debit - credit
        else:
            income_by_entity[eid] = income_by_entity.get(eid, Decimal("0")) + credit - debit

    # 2. VAT to net out per entry — same three-branch source and proportion/DNA
    #    logic as vat_expansion_adjustments, but carrying je.id so the VAT can
    #    be attributed to the entry's entity.  Reducing a debit (credit) line by
    #    the deductible VAT lowers (raises) the expense magnitude, and the
    #    converse for income — exactly how profit_and_loss applies the per
    #    account adjustment.
    payroll_eid = _payroll_entity_id(conn)
    payroll_filter = ""
    payroll_params: list = []
    if payroll_eid is not None:
        payroll_filter = "AND bt.entity_id != ? "
        payroll_params = [payroll_eid]

    # Accrual basis — mirror vat_expansion_adjustments() exactly so the
    # per-entity P&L reconciles to the total P&L: direct allocations recognise
    # VAT on the document_date, OD links on edl.vat_date, implied VAT on the
    # target's je.entry_date. (See vat_expansion_adjustments for the
    # gross-vs-VAT period-skew caveat.)
    base_where = "WHERE je.journal_code != 'OUV' "
    direct_clause = "AND d.document_date >= ? AND d.document_date <= ? "
    implied_clause = "AND je.entry_date >= ? AND je.entry_date <= ? "
    edl_clause = "AND edl.vat_date >= ? AND edl.vat_date <= ? "
    date_params = [from_date, to_date]

    weights = split_entry_document_weights(conn)
    vat_rows = conn.execute(
        "SELECT entry_id, line_id, document_id, account_code, vat_amount, is_debit, "
        "document_type, account_type, allocated_amount, amount_incl_vat FROM ("
        "SELECT je.id AS entry_id, jel.id AS line_id, d.id AS document_id, "
        "jel.account_code, dvl.vat_amount, "
        "CASE WHEN jel.debit > '0' THEN 1 ELSE 0 END AS is_debit, "
        "d.document_type, acc.account_type, "
        "a.allocated_amount, d.amount_incl_vat "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN allocations a ON a.bank_transaction_id = je.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{direct_clause}"
        "AND jel.account_code != bt.account_code "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT je.id AS entry_id, jel.id AS line_id, d.id AS document_id, "
        "jel.account_code, dvl.vat_amount, "
        "CASE WHEN jel.debit > '0' THEN 1 ELSE 0 END AS is_debit, "
        "d.document_type, acc.account_type, "
        "a.allocated_amount, d.amount_incl_vat "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN bank_transaction_implied_vat iv "
        "  ON iv.bank_transaction_id = je.bank_transaction_id "
        "JOIN allocations a ON a.bank_transaction_id = iv.source_bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{implied_clause}"
        "AND jel.account_code != bt.account_code "
        f"{payroll_filter}"
        "UNION ALL "
        "SELECT je.id AS entry_id, jel.id AS line_id, d.id AS document_id, "
        "jel.account_code, dvl.vat_amount, "
        "CASE WHEN jel.debit > '0' THEN 1 ELSE 0 END AS is_debit, "
        "d.document_type, acc.account_type, "
        "edl.allocated_amount, d.amount_incl_vat "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts acc ON acc.code = jel.account_code "
        "JOIN entry_document_links edl ON edl.entry_id = je.id "
        "JOIN documents d ON d.id = edl.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        f"{base_where}{edl_clause}"
        "AND substr(jel.account_code, 1, 1) IN ('6', '7')"
        ")",
        date_params + payroll_params + date_params + payroll_params + date_params,
    ).fetchall()

    for row in vat_rows:
        if row["account_type"] not in ("expense", "income"):
            continue
        if _appropriated(row["entry_id"], row["account_code"]):
            continue
        doc_abs = abs(Decimal(str(row["amount_incl_vat"])))
        alloc_abs = abs(Decimal(str(row["allocated_amount"])))
        proportion = alloc_abs / doc_abs if doc_abs else Decimal("1")
        weight = weights.get((row["line_id"], row["document_id"]), Decimal("1"))
        if weight == Decimal("0"):
            continue
        vat = (Decimal(str(row["vat_amount"])) * proportion * weight).quantize(Decimal("0.01"))
        is_purchase = row["document_type"] in _PURCHASE_TYPES
        deductibility = (
            resolve_vat_deductibility(row["account_code"], vat_overrides)
            if is_purchase
            else Decimal("1")
        )
        deductible_vat = (vat * deductibility).quantize(Decimal("0.01"))
        if deductible_vat == Decimal("0"):
            continue

        eid = entry_entity.get(row["entry_id"])
        is_debit = bool(row["is_debit"])
        if row["account_type"] == "expense":
            delta = -deductible_vat if is_debit else deductible_vat
            expense_by_entity[eid] = expense_by_entity.get(eid, Decimal("0")) + delta
        else:
            delta = deductible_vat if is_debit else -deductible_vat
            income_by_entity[eid] = income_by_entity.get(eid, Decimal("0")) + delta

    # Resolve entity names in one pass.
    eids = {e for e in (income_by_entity.keys() | expense_by_entity.keys()) if e is not None}
    names: dict[int, str] = {}
    if eids:
        placeholders = ",".join("?" for _ in eids)
        for r in conn.execute(
            f"SELECT id, name FROM entities WHERE id IN ({placeholders})",
            tuple(eids),
        ).fetchall():
            names[int(r["id"])] = r["name"]

    rows: list[PnlEntityRow] = []
    entity_income = Decimal("0")
    entity_expense = Decimal("0")
    for eid in income_by_entity.keys() | expense_by_entity.keys():
        income = income_by_entity.get(eid, Decimal("0"))
        expense = expense_by_entity.get(eid, Decimal("0"))
        net = income - expense
        if income == Decimal("0") and expense == Decimal("0"):
            continue
        entity_income += income
        entity_expense += expense
        name = M_("(unattributed)") if eid is None else names.get(eid, f"#{eid}")
        rows.append(
            PnlEntityRow(
                entity_id=eid,
                entity_name=name,
                income=income,
                expense=expense,
                net=net,
            )
        )

    rows.sort(key=lambda r: abs(r.net), reverse=True)

    pnl = profit_and_loss(conn, from_date, to_date, _cache=_pnl_cache)
    entity_net = entity_income - entity_expense
    derived_adjustment = pnl.net_result - entity_net

    return PnlByEntityReport(
        rows=rows,
        entity_income=entity_income,
        entity_expense=entity_expense,
        entity_net=entity_net,
        derived_adjustment=derived_adjustment,
        net_result=pnl.net_result,
    )


def _group_fixed_assets(assets: list[BalanceSheetRow]) -> list[BalanceSheetRow]:
    """Group fixed asset accounts with their depreciation contra-accounts.

    For each asset account (e.g. 221) that has a matching xxx9 row (e.g. 2219),
    produce a single group row with net balance and subrows for gross/depreciation.
    Multiple rows with the same code (e.g. GL-posted + derived) are merged first.
    """
    from collections import defaultdict

    rows_by_code: dict[str, list[BalanceSheetRow]] = defaultdict(list)
    code_order: list[str] = []
    for r in assets:
        if r.account_code not in rows_by_code:
            code_order.append(r.account_code)
        rows_by_code[r.account_code].append(r)

    def _merge(rows: list[BalanceSheetRow]) -> BalanceSheetRow:
        """Merge multiple rows with the same account code into one."""
        if len(rows) == 1:
            return rows[0]
        total = sum(r.balance for r in rows)
        label = rows[0].account_label
        return BalanceSheetRow(rows[0].account_code, label, total)

    consumed: set[str] = set()
    result: list[BalanceSheetRow] = []

    for code in code_order:
        if code in consumed:
            continue
        merged = _merge(rows_by_code[code])
        dep_code = code + "9"
        if (
            len(code) == 3
            and code[:2] in ("20", "21", "22", "23", "24", "25", "26", "27")
            and dep_code in rows_by_code
        ):
            dep_merged = _merge(rows_by_code[dep_code])
            net = merged.balance + dep_merged.balance
            result.append(
                BalanceSheetRow(
                    account_code=code,
                    account_label=merged.account_label,
                    balance=net,
                    subrows=(merged, dep_merged),
                )
            )
            consumed.add(code)
            consumed.add(dep_code)
        else:
            result.append(merged)

    return result


def _signed_position_carrying(
    conn: Connection, pos_totals: dict[str, Decimal], as_of_date: str
) -> dict[str, Decimal]:
    """EUR carrying per position account, signed by native balance direction.

    ``+carrying`` when the account holds a (debit) receivable/asset position,
    ``-carrying`` when it holds a (credit) payable/liability position — i.e. the
    same sign as a GL ``debit − credit`` balance, so the balance sheet places it
    on the correct side regardless of the account's chart type.
    """
    from komptine.positions import position_balance_directions

    direction = position_balance_directions(conn, set(pos_totals), as_of_date)
    return {
        acct: direction.get(acct, Decimal("1")) * carrying for acct, carrying in pos_totals.items()
    }


def balance_sheet(
    conn: Connection,
    as_of_date: str,
) -> BalanceSheet:
    """Compute balance sheet as of the given date.

    Classes 1-5 only (not 6/7 — those go to P&L).  EUR balances are summed
    trivially; non-EUR balances come solely from the position register.
    """
    pnl_cache: dict[tuple[str, str], PnlReport] = {}

    assets: list[BalanceSheetRow] = []
    liab_equity: list[BalanceSheetRow] = []
    total_assets = Decimal("0")
    total_liab_equity = Decimal("0")

    # EUR / untagged class 1-5 only.  Non-EUR balance-sheet accounts get their
    # EUR value SOLELY from the position register below (all_position_carrying),
    # never from a year-end-rate conversion of journal lines.
    acct_rows = conn.execute(
        "SELECT a.code, a.label, a.account_type, "
        f"COALESCE({sql_money_sum('jel.debit')}, 0) as total_debit, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) as total_credit "
        "FROM accounts a "
        "JOIN journal_entry_lines jel ON a.code = jel.account_code "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE je.entry_date <= ? "
        "AND a.account_type IN ('asset', 'liability', 'equity') "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') "
        "GROUP BY a.code "
        "ORDER BY a.code",
        (as_of_date,),
    ).fetchall()

    # VAT expansion adjustments: move VAT from expense/income to 411/451
    from komptine.journal import vat_expansion_adjustments

    adj, d411, c411, pnl_d411, pnl_c411 = vat_expansion_adjustments(
        conn,
        to_date=as_of_date,
        exclude_ouv=True,
    )

    # Mirror profit_and_loss: a class 1-5 account can carry a VAT
    # adjustment without any gross row up to as_of_date (payment entry dated
    # after as_of_date for a document dated on or before it).  Its atoms are in
    # d411/c411 regardless, so materialise the account with zero gross rather
    # than dropping the adjustment.
    adj_only = sorted(set(adj) - {row["code"] for row in acct_rows})
    extra_rows: list[dict] = []
    if adj_only:
        ph = ",".join("?" for _ in adj_only)
        extra_rows = [
            {
                "code": arow["code"],
                "label": arow["label"],
                "account_type": arow["account_type"],
                "total_debit": 0,
                "total_credit": 0,
            }
            for arow in conn.execute(
                f"SELECT code, label, account_type FROM accounts WHERE code IN ({ph}) "
                "AND account_type IN ('asset', 'liability', 'equity')",
                adj_only,
            ).fetchall()
        ]

    # Accumulate real 411/451 journal postings to combine with expansion
    real_vat_balance = Decimal("0")
    for row in [*acct_rows, *extra_rows]:
        code = row["code"]
        debit = Decimal(str(row["total_debit"]))
        credit = Decimal(str(row["total_credit"]))

        if code in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT):
            real_vat_balance += debit - credit
            continue

        adj_d, adj_c = adj.get(code, (Decimal("0"), Decimal("0")))
        debit -= adj_d
        credit -= adj_c

        balance = (debit - credit).quantize(Decimal("0.01"))
        if balance == Decimal("0"):
            continue

        if row["account_type"] == "asset":
            assets.append(BalanceSheetRow(code, row["label"], balance))
            total_assets += balance
        else:
            liab_equity.append(BalanceSheetRow(code, row["label"], -balance))
            total_liab_equity += -balance

    # Net VAT position: expansion-derived + real postings to 411/451
    net_vat = (real_vat_balance + d411 - c411).quantize(Decimal("0.01"))
    if net_vat > Decimal("0"):
        assets.append(BalanceSheetRow(VAT_INPUT_ACCOUNT, "TVA à récupérer", net_vat))
        total_assets += net_vat
    elif net_vat < Decimal("0"):
        liab_equity.append(BalanceSheetRow(VAT_OUTPUT_ACCOUNT, "TVA due", -net_vat))
        total_liab_equity += -net_vat

    # Derived accumulated depreciation (contra-asset, subtracted from assets)
    try:
        from komptine.fixed_assets import accumulated_by_account

        dep_by_account = accumulated_by_account(conn, as_of_date)
    except Exception:
        dep_by_account = {}
    for account_code, balance in sorted(dep_by_account.items()):
        if balance == Decimal("0"):
            continue
        label_row = conn.execute(
            "SELECT label FROM accounts WHERE code = ?", (account_code,)
        ).fetchone()
        label = label_row["label"] if label_row else account_code
        # Amortissements are contra-assets: reduce assets by the accumulated amount
        assets.append(BalanceSheetRow(account_code, M_("{label} (derived)", label=label), -balance))
        total_assets -= balance

    # Non-EUR balance-sheet value comes SOLELY from the position register.
    # Every non-EUR class 1-5 balance must be position-covered (fail loud if
    # not — positions are the single source of non-EUR B/S value).
    from komptine.positions import all_position_carrying, coverage_check

    mismatches = coverage_check(conn, as_of_date)
    if mismatches:
        detail = "; ".join(
            f"{m['account_code']}/{m['currency']} Δ={m['delta']}" for m in mismatches
        )
        raise KomptineError(
            f"Non-EUR balance(s) not covered by a position at {as_of_date}: "
            f"{detail}. Positions are the sole source of non-EUR balance-sheet "
            f"value; create positions covering these balances."
        )

    pos_totals, pos_details = all_position_carrying(conn, as_of_date)
    signed_carrying = _signed_position_carrying(conn, pos_totals, as_of_date)

    for adj_code in sorted(set(pos_totals) | set(pos_details)):
        details = pos_details.get(adj_code, [])
        adj_acct = conn.execute(
            "SELECT label, account_type FROM accounts WHERE code = ?", (adj_code,)
        ).fetchone()
        adj_label = adj_acct["label"] if adj_acct else adj_code
        adj_type = adj_acct["account_type"] if adj_acct else "asset"
        target = assets if adj_type == "asset" else liab_equity

        # signed_carrying is the EUR carrying signed by balance direction
        # (debit +, credit −) — the same convention as a GL "debit − credit"
        # balance, so assets add it directly and liabilities/equity flip it.
        signed = signed_carrying.get(adj_code, Decimal("0"))
        row_balance = signed if adj_type == "asset" else -signed

        # Present each position on the same footing as the row that totals them.
        # ``carrying_value_eur`` is unsigned magnitude, while ``row_balance``
        # carries both the balance direction (debit +, credit −) and the flip
        # applied to liability-typed accounts — so the raw details could sum to
        # the *negative* of their own parent (a negative row over subrows summing
        # to its opposite). Totals were never affected (the parent row
        # is what is summed), but the displayed breakdown contradicted its total.
        # ``carrying_total`` is ±``row_balance``, so the factor is exactly ±1.
        carrying_total = pos_totals.get(adj_code, Decimal("0"))
        sign_factor = (
            row_balance / carrying_total if carrying_total != Decimal("0") else Decimal("1")
        )
        pos_subrows = tuple(
            BalanceSheetRow("", d.description, d.carrying_value_eur * sign_factor) for d in details
        )
        grouped = BalanceSheetRow(
            adj_code,
            adj_label,
            row_balance,
            subrows=pos_subrows if pos_subrows else None,
        )

        # EUR-only GL excludes non-EUR accounts, so normally there is no
        # existing row; guard for the rare account holding both.
        existing_idx = next(
            (i for i, r in enumerate(target) if r.account_code == adj_code),
            None,
        )
        if existing_idx is not None:
            prev = target[existing_idx].balance
            target[existing_idx] = grouped
            delta = row_balance - prev
        else:
            target.append(grouped)
            delta = row_balance

        if adj_type == "asset":
            total_assets += delta
        else:
            total_liab_equity += delta

    assets.sort(key=lambda r: r.account_code)
    assets = _group_fixed_assets(assets)
    liab_equity.sort(key=lambda r: (r.account_code == "", r.account_code))

    # Per-year net result (class 6/7) broken down by fiscal year.
    # Must cover all years through as_of_date — years without P&L entries
    # still need depreciation/position deltas to keep the B/S balanced.
    pnl_years = conn.execute(
        "SELECT DISTINCT CAST(SUBSTR(je.entry_date, 1, 4) AS INTEGER) AS yr "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "JOIN accounts a ON a.code = jel.account_code "
        "WHERE je.entry_date <= ? "
        "AND a.account_type IN ('income', 'expense') "
        "ORDER BY yr",
        (as_of_date,),
    ).fetchall()
    year_set = {yr_row["yr"] for yr_row in pnl_years}
    as_of_year = int(as_of_date[:4])
    # Anchor at the first journal entry year, not the first P&L year: derived
    # charges (depreciation, position deltas) can hit years whose journal
    # activity touches only balance-sheet accounts, and skipping such a year
    # would drop its result row and unbalance the B/S.
    first_entry = conn.execute(
        "SELECT MIN(CAST(SUBSTR(entry_date, 1, 4) AS INTEGER)) AS yr "
        "FROM journal_entries WHERE entry_date <= ?",
        (as_of_date,),
    ).fetchone()
    if first_entry and first_entry["yr"]:
        year_set.add(first_entry["yr"])
    if year_set:
        year_set.update(range(min(year_set), as_of_year + 1))

    # Each year's P&L is converted at its own year-end FX rate so that
    # closed-year "Résultat YYYY" figures are stable across successive B/Ses.
    subrows: list[BalanceSheetRow] = []
    tax_liability_total = Decimal("0")
    # Per-year estimated-tax subrows for the derived 450, so the liability
    # stays inspectable year by year.  Always OUR computed
    # estimate — an enrolled assessment never lands here.
    tax_subrows: list[BalanceSheetRow] = []

    for yr in sorted(year_set):
        yr_end = min(f"{yr}-12-31", as_of_date)
        pnl_yr = profit_and_loss(conn, f"{yr}-01-01", yr_end, _cache=pnl_cache)
        # REAL-cast SUMs leave float tails on the P&L atoms; the true values
        # are cent-exact, so quantize here to keep rows and totals exact.
        yr_pretax = pnl_yr.result_before_tax.quantize(Decimal("0.01"))
        yr_tax = pnl_yr.tax_provision.quantize(Decimal("0.01"))

        # What the year leaves in the result carried forward: its result, plus
        # the appropriation booked on 69/79 — outside the result, but its
        # counterpart sits on 13x/47x/11x, so the balance sheet needs it here.
        yr_net = yr_pretax - yr_tax
        if pnl_yr.appropriation_rows:
            yr_net += pnl_yr.appropriation_net.quantize(Decimal("0.01"))
        tax_liability_total += yr_tax

        if yr_net != Decimal("0"):
            subrows.append(
                BalanceSheetRow("", M_("Result {year}", fr="Résultat {year}", year=yr), yr_net)
            )

        # Split the year's tax debt into the ISoc and the art. 218 majoration
        # : both are owed and both are enrolled, but they arise
        # from different facts — the result, and the absence of advance
        # payments — so a reader must be able to tell them apart.
        yr_majoration = pnl_yr.tax_majoration.quantize(Decimal("0.01"))
        # The prior-period catch-up is part of the debt but not
        # of this exercise's own tax: it corrects the provisions of exercises
        # already DEPOSITED, whose accounts are not restated.  Same reasoning
        # as the majoration split — a reader must be able to tell the three
        # apart, because they arise from three different facts.
        yr_catchup = pnl_yr.tax_catchup.quantize(Decimal("0.01"))
        yr_isoc = yr_tax - yr_majoration - yr_catchup
        if yr_isoc != Decimal("0"):
            tax_subrows.append(
                BalanceSheetRow(
                    "", M_("Estimated tax {year}", fr="Impôt estimé {year}", year=yr), yr_isoc
                )
            )
        if yr_majoration != Decimal("0"):
            tax_subrows.append(
                BalanceSheetRow(
                    "",
                    M_("Advance payments surcharge {year}", fr="Majoration VA {year}", year=yr),
                    yr_majoration,
                )
            )
        if yr_catchup != Decimal("0"):
            tax_subrows.append(
                BalanceSheetRow(
                    "",
                    M_(
                        "Prior years adjustment {year}",
                        fr="Régularisation exercices antérieurs {year}",
                        year=yr,
                    ),
                    yr_catchup,
                )
            )

    # Replace 141 with a grouped row: OUV balance + per-year P&L = total
    ouv_idx = next(
        (i for i, r in enumerate(liab_equity) if r.account_code == "141"),
        None,
    )
    if ouv_idx is not None:
        ouv_row = liab_equity[ouv_idx]
        all_subrows = [
            BalanceSheetRow(
                "",
                M_("Opening carry-forward (OUV)", fr="Report à nouveau (OUV)"),
                ouv_row.balance,
            ),
        ]
        all_subrows.extend(subrows)
        yearly_total = sum(s.balance for s in subrows)
        grouped = BalanceSheetRow(
            "141",
            ouv_row.account_label,
            ouv_row.balance + yearly_total,
            subrows=tuple(all_subrows),
        )
        liab_equity[ouv_idx] = grouped
        total_liab_equity += yearly_total
    elif subrows:
        yearly_total = sum(s.balance for s in subrows)
        lbl_row = conn.execute("SELECT label FROM accounts WHERE code = '141'").fetchone()
        lbl = lbl_row["label"] if lbl_row else M_("Result carried forward", fr="Résultat reporté")
        grouped = BalanceSheetRow(
            "141",
            lbl,
            yearly_total,
            subrows=tuple(subrows),
        )
        liab_equity.append(grouped)
        liab_equity.sort(key=lambda r: r.account_code)
        total_liab_equity += yearly_total

    if tax_liability_total != Decimal("0"):
        existing_450 = next(
            (i for i, r in enumerate(liab_equity) if r.account_code == TAX_LIABILITY_ACCOUNT),
            None,
        )
        if existing_450 is not None:
            old = liab_equity[existing_450]
            liab_equity[existing_450] = BalanceSheetRow(
                old.account_code,
                old.account_label,
                old.balance + tax_liability_total,
                subrows=tuple(
                    [
                        BalanceSheetRow(
                            "",
                            M_("Booked balance (450)", fr="Solde comptabilisé (450)"),
                            old.balance,
                        )
                    ]
                    + tax_subrows
                ),
            )
            total_liab_equity += tax_liability_total
        else:
            tax_lbl_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?",
                (TAX_LIABILITY_ACCOUNT,),
            ).fetchone()
            tax_lbl = (
                tax_lbl_row["label"]
                if tax_lbl_row
                else M_("Estimated tax liabilities", fr="Dettes fiscales estimées")
            )
            liab_equity.append(
                BalanceSheetRow(
                    TAX_LIABILITY_ACCOUNT,
                    M_("{label} (derived)", label=tax_lbl),
                    tax_liability_total,
                    subrows=tuple(tax_subrows),
                )
            )
            total_liab_equity += tax_liability_total
        liab_equity.sort(key=lambda r: (r.account_code == "", r.account_code))

    return BalanceSheet(
        assets=assets,
        total_assets=total_assets,
        liabilities_equity=liab_equity,
        total_liabilities_equity=total_liab_equity,
    )


def currency_family_key(account_code: str) -> str | None:
    """The class-5 currency family a sub-account belongs to, or None.

    Sub-accounts of one financial account split only by currency or leg —
    e.g. 5101x "<currency> pool" sub-accounts and a 5102 leg held with the
    same counterparty — are ONE account with that counterparty, so their
    balances COMPENSATE: a leg in credit nets against the other legs; it is
    not a debt to a third party, and the deposit and the dashboard both show
    the net.

    Class 51 (placements) nets at the **3-character** level ("the 510
    level" — every 510x sub-account is one placements family); other class-5
    accounts net at the 4-character parent
    (a 4-character bank account — e.g. 5500 and 5502 at two banks — is its own account,
    never grouped, and distinct banks never net).
    """
    if account_code.startswith("51") and len(account_code) > 3:
        return account_code[:3]
    if account_code.startswith("5") and len(account_code) > 4:
        return account_code[:4]
    return None


def currency_family_label(labels: list[str]) -> str:
    """Display label for a netted currency family, from its members' labels.

    The members' labels usually differ only by a leading currency token
    ("USD pool" / "EUR pool") — when the remainder agrees it
    is the family's name; otherwise fall back to the first member's label.
    """
    tails = {tuple(label.split()[1:]) for label in labels if label}
    if len(tails) == 1:
        tail = " ".join(next(iter(tails)))
        if tail:
            return tail[0].upper() + tail[1:]
    return labels[0]


def currency_family_display(
    conn: Connection | None,
    family_key: str,
    member_labels: list[str],
) -> tuple[str, str]:
    """(code, label) a netted currency family displays as.

    The nearest ancestor account that actually exists in the chart names the
    line — a chart with no "510" account shows the family as "51 Placements"
    (the rule: use 51 if 510 does not exist).  Without a connection,
    falls back to the family key + the shared-label heuristic.
    """
    if conn is not None:
        ancestor = family_key
        while ancestor:
            row = conn.execute(
                "SELECT code, label FROM accounts WHERE code = ?", (ancestor,)
            ).fetchone()
            if row:
                return row["code"], row["label"]
            ancestor = ancestor[:-1]
    return family_key, currency_family_label(member_labels)


def filed_wrong_side_rule(conn: Connection, as_of_date: str | None) -> bool:
    """Whether a balance sheet at ``as_of_date`` keeps the wrong-side rule it was filed under.

    The rule follows ``accounts.is_contra_account``. A date inside a BNB-filed
    exercise keeps the form it was deposited in, which left every class-2 row in
    place (unless purely derived) and moved every other negative asset: a
    credit on 2810 stayed netted in rubric 28 and a 409 write-down was
    presented as a debt. The deposit stands as filed.
    """
    if as_of_date is None:
        return False
    from komptine.year_close import bnb_filed_calendar_years

    return int(as_of_date[:4]) in bnb_filed_calendar_years(conn)


def present_balance_sheet(
    conn: Connection, bs: BalanceSheet, as_of_date: str | None = None
) -> BalanceSheet:
    """Return the FILED presentation of *bs* (Belgian non-compensation).

    Reached through :func:`filed_balance_sheet`, which every surface that shows
    or hands out a balance sheet uses (komptine never shows a balance sheet
    other than the one filed). It is never applied inside
    :func:`balance_sheet`, whose sign-faithful rows the BNB rubric aggregation
    consumes (it applies the same moves at rubric level) and the book audits
    check. Every move below is a debit/credit-neutral reclassification, so the
    balance equation (and any pre-existing rounding gap) is preserved exactly.

    Three rules give the statement the signs a reader expects:

    1. **Compte courant associé.** The owner/shareholder current-account
       sub-accounts — chart label ``Compte courant …`` (one per currency) on a
       class 47/48 account, the same scope as the BNB's ``_reclass_cc`` (a
       cash account labelled ``Compte courant postal`` stays a cash account) —
       are summed into one netted rubric and shown on whichever side the net
       lands: a net credit is a debt owed *to* the associate (liability side),
       a net debit a receivable *from* them (asset side).  This collapses the
       mixed ``+/-`` per-currency sub-accounts into a single clean line.
    2. **Résultat reporté.** The result carried forward (rubric 14) is labelled
       ``Bénéfice reporté`` when it is a credit (a retained profit) and
       ``Perte reportée`` when a debit (an accumulated loss).  The signed value
       stays on the equity side — a cumulative loss genuinely reduces equity.
    3. **Wrong-side balances.** Any other account carrying the opposite sign
       of its natural side (a creditor with a debit balance, a credit card
       booked under cash, an over-withheld tax, a receivable on an affiliated
       company in credit) is reclassified to the other side at its absolute
       value — grossing up both totals rather than netting against unrelated
       balances.

    Equity components (a deficit is legitimately negative) and the contra
    accounts (``accounts.is_contra_account``: depreciation and write-downs
    such as 2409, 2809, 349, 409, whose credit balance is natural) are never
    flipped. A BNB-filed year keeps the rule it was deposited under, which
    left every class-2 row in place unless purely derived
    (``year_close.bnb_filed_calendar_years``).
    """
    acct_type = {
        r["code"]: r["account_type"]
        for r in conn.execute("SELECT code, account_type FROM accounts").fetchall()
    }
    cc_codes = {
        r["code"]
        for r in conn.execute(
            "SELECT code FROM accounts WHERE label LIKE 'Compte courant%' "
            "AND (code LIKE '47%' OR code LIKE '48%')"
        ).fetchall()
    }

    def _negate_subrows(row: BalanceSheetRow) -> tuple[BalanceSheetRow, ...] | None:
        if not row.subrows:
            return None
        return tuple(
            BalanceSheetRow(s.account_code, s.account_label, -s.balance, s.subrows)
            for s in row.subrows
        )

    # ── Rule 1 (gather): pull the owner current-account family off both sides ──
    cc_members: list[tuple[bool, BalanceSheetRow]] = []  # (from_liability, row)
    assets: list[BalanceSheetRow] = []
    liab: list[BalanceSheetRow] = []
    for r in bs.assets:
        (cc_members.append((False, r)) if r.account_code in cc_codes else assets.append(r))
    for r in bs.liabilities_equity:
        (cc_members.append((True, r)) if r.account_code in cc_codes else liab.append(r))

    # ── Rule 1b: net class-5 currency families (one account, several
    #    currencies — e.g. 5101x sub-accounts by currency).  Balances inside the
    #    family compensate: the statement shows ONE netted line (with the
    #    per-currency members as subrows), on whichever side the net lands —
    #    rule 3 below moves a net-negative family to the liability side like
    #    any other genuinely-owed balance.
    fam_groups: dict[str, list[BalanceSheetRow]] = {}
    for r in assets:
        fk = currency_family_key(r.account_code)
        if fk is not None:
            fam_groups.setdefault(fk, []).append(r)
    for fk, members in fam_groups.items():
        if len(members) < 2:
            continue
        member_ids = {id(m) for m in members}
        assets = [r for r in assets if id(r) not in member_ids]
        net = sum((m.balance for m in members), Decimal("0"))
        code, label = currency_family_display(conn, fk, [m.account_label for m in members])
        sub = tuple(
            BalanceSheetRow(m.account_code, m.account_label, m.balance)
            for m in sorted(members, key=lambda m: m.account_code)
        )
        assets.append(BalanceSheetRow(code, label, net, sub))

    # ── Rule 3: reclassify wrong-side balances (skip equity & contra accounts) ──
    filed_rule = filed_wrong_side_rule(conn, as_of_date)

    def _derived_only(code: str) -> bool:
        """True when the account has never carried a journal line — its balance
        is purely read-time (e.g. an accrual-VAT skew atom on a next-year
        capitalisation account).  Such a negative is a
        timing artifact, not a wrongly-posted fixed asset, so the filed-year
        form of rule 3 applies to it."""
        if code.endswith("9"):
            # depreciation contra accounts (xxx9) are derived-negative by
            # design — they belong netted under their parent, never flipped
            return False
        if as_of_date is not None:
            row = conn.execute(
                "SELECT 1 FROM journal_entry_lines jel "
                "JOIN journal_entries je ON je.id = jel.entry_id "
                "WHERE jel.account_code = ? AND je.entry_date <= ? LIMIT 1",
                (code, as_of_date),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM journal_entry_lines WHERE account_code = ? LIMIT 1",
                (code,),
            ).fetchone()
        return row is None

    def _wrong_side(r: BalanceSheetRow) -> bool:
        if r.balance >= 0:
            return False
        if filed_rule:
            return not r.account_code.startswith("2") or _derived_only(r.account_code)
        return not is_contra_account(r.account_code)

    kept_assets, moved_to_liab = [], []
    for r in assets:
        if _wrong_side(r):
            moved_to_liab.append(
                BalanceSheetRow(r.account_code, r.account_label, -r.balance, _negate_subrows(r))
            )
        else:
            kept_assets.append(r)
    kept_liab, moved_to_asset = [], []
    for r in liab:
        if r.balance < 0 and acct_type.get(r.account_code) != "equity":
            moved_to_asset.append(
                BalanceSheetRow(r.account_code, r.account_label, -r.balance, _negate_subrows(r))
            )
        else:
            kept_liab.append(r)
    assets = kept_assets + moved_to_asset
    liab = kept_liab + moved_to_liab

    # ── Rule 2: label the result carried forward by its sign ──
    for i, r in enumerate(liab):
        if r.account_code in ("140", "141"):
            if r.balance >= 0:
                liab[i] = BalanceSheetRow("140", "Bénéfice reporté", r.balance, r.subrows)
            else:
                liab[i] = BalanceSheetRow("141", "Perte reportée", r.balance, r.subrows)
            break

    # ── Rule 1 (build): one netted "Compte courant associé" rubric ──
    cc_rubric: BalanceSheetRow | None = None
    cc_sort_key = ""
    if cc_members:
        # Net in the liability convention: a credit balance is owed to the
        # associate (+), a debit balance is receivable from them (−).
        net_credit = Decimal("0")
        sub: list[BalanceSheetRow] = []
        for from_liability, r in cc_members:
            signed = r.balance if from_liability else -r.balance
            net_credit += signed
            sub.append(BalanceSheetRow(r.account_code, r.account_label, signed))
        sub.sort(key=lambda s: s.account_code)
        cc_sort_key = min(s.account_code for s in sub)
        if net_credit >= 0:
            cc_rubric = BalanceSheetRow("", "Compte courant associé", net_credit, tuple(sub))
            liab.append(cc_rubric)
        else:  # net receivable → asset side; subrows flipped to debit-positive
            asub = tuple(BalanceSheetRow(s.account_code, s.account_label, -s.balance) for s in sub)
            cc_rubric = BalanceSheetRow("", "Compte courant associé", -net_credit, asub)
            assets.append(cc_rubric)

    def _key(row: BalanceSheetRow) -> tuple[bool, str]:
        code = cc_sort_key if row is cc_rubric else row.account_code
        return (code == "", code)

    assets.sort(key=_key)
    liab.sort(key=_key)

    return BalanceSheet(
        assets=assets,
        total_assets=sum((r.balance for r in assets), Decimal("0")),
        liabilities_equity=liab,
        total_liabilities_equity=sum((r.balance for r in liab), Decimal("0")),
    )


def filed_balance_sheet(conn: Connection, as_of_date: str) -> BalanceSheet:
    """The balance sheet as it is filed with the BNB — the one every surface shows.

    :func:`balance_sheet` is the sign-faithful computation; it nets a
    wrong-side balance inside its own side (a receivable account in credit
    reduces the assets). Belgian non-compensation forbids that in the filed
    accounts, and :func:`present_balance_sheet` applies exactly the moves the
    BNB aggregation applies (``bnb.compute_annual_accounts`` — pinned equal by
    test). A receivable account in credit, for example, makes the filed total
    exceed the raw one by that balance.

    Anything that SHOWS or HANDS OUT a balance sheet — dashboard, Excel, CLI,
    JSON API, Sanity page, BizTax fill sheet, the year-close snapshot — uses
    this. Only computations that consume the raw signs on purpose (the BNB
    rubric aggregation, audit checks of the books) call ``balance_sheet``.
    """
    return present_balance_sheet(conn, balance_sheet(conn, as_of_date), as_of_date)


def compte_courant_by_currency(
    conn: Connection,
    as_of_date: str,
) -> list[CompteCourantCurrencyRow]:
    """Compute compte courant (shareholder current account) balances by currency.

    Groups journal entry lines for accounts starting with 416 and returns
    the balance per original currency, plus the EUR equivalent at year-end rate.
    """
    rate_date = _fx_rate_date(as_of_date)
    rows = conn.execute(
        "SELECT COALESCE(jel.original_currency, 'EUR') AS currency, "
        "SUM(CAST(jel.debit AS REAL)) AS total_debit, "
        "SUM(CAST(jel.credit AS REAL)) AS total_credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code LIKE ? "
        "AND je.entry_date <= ? "
        "GROUP BY COALESCE(jel.original_currency, 'EUR') "
        "ORDER BY COALESCE(jel.original_currency, 'EUR')",
        ("416%", as_of_date),
    ).fetchall()

    # EUR-equivalent reference column at the year-end rate (looked up in
    # Python, not via a SQL FX join).
    from komptine.positions import _load_rates

    rates = _load_rates(conn, {r["currency"] for r in rows}, rate_date)

    result: list[CompteCourantCurrencyRow] = []
    for row in rows:
        currency = row["currency"]
        balance = Decimal(str(row["total_debit"])) - Decimal(str(row["total_credit"]))
        if balance == Decimal("0"):
            continue
        eur_eq = (balance * rates.get(currency, Decimal("1"))).quantize(Decimal("0.01"))
        result.append(
            CompteCourantCurrencyRow(
                currency=currency,
                balance=balance,
                eur_equivalent=eur_eq,
            )
        )
    return result


def detect_account_currency(conn: Connection, account_code: str) -> str | None:
    """Return the single non-EUR currency for an account, or None.

    Returns the currency code (e.g. "USD", "BTC") when every journal entry
    line on this account has the same ``original_currency``.  Returns None
    when the account has only EUR entries, mixed currencies, or no entries.
    """
    rows = conn.execute(
        "SELECT DISTINCT original_currency FROM journal_entry_lines WHERE account_code = ?",
        (account_code,),
    ).fetchall()
    currencies = {r["original_currency"] for r in rows}
    if len(currencies) == 1 and None not in currencies:
        return currencies.pop()
    return None


def _position_ledger_details(
    conn: Connection,
    from_date: str | None,
    to_date: str | None,
) -> list:
    """Position-register P&L atoms for the full calendar years inside a range.

    Mirrors ``_pretax_pnl``'s year-granular injection: the position P&L of a
    year is included only when the whole calendar year lies inside
    ``[from_date, to_date]``.  Returns ``[]`` when the ledger has no positions,
    so every consumer is a strict no-op on a position-free database.
    """
    from komptine.positions import position_pnl_details, position_tracked_accounts

    if not position_tracked_accounts(conn):
        return []

    if from_date:
        start_year = int(from_date[:4])
    else:
        first = conn.execute(
            "SELECT MIN(d) AS d FROM ("
            "  SELECT MIN(entry_date) AS d FROM journal_entries "
            "  UNION ALL "
            "  SELECT MIN(open_date) AS d FROM positions WHERE is_void = 0"
            ") WHERE d IS NOT NULL"
        ).fetchone()
        if first is None or first["d"] is None:
            return []
        start_year = int(first["d"][:4])
    end_year = int(to_date[:4]) if to_date else datetime.date.today().year

    details: list = []
    for yr in range(start_year, end_year + 1):
        ys, ye = f"{yr}-01-01", f"{yr}-12-31"
        if (from_date and ys < from_date) or (to_date and ye > to_date):
            continue  # partial year — position P&L is year-granular
        details.extend(position_pnl_details(conn, ys, ye))
    return details


@dataclass(frozen=True)
class LedgerPositionReconciliation:
    """EUR carrying of a non-EUR balance-sheet account, per position lot.

    The bridge between an account's native ledger (BTC quantities, USD
    nominals) and its EUR balance-sheet line: ``signed_eur`` equals the
    balance the balance sheet carries for the account (debit +, credit −),
    sourced solely from the position register.
    """

    account_code: str
    as_of_date: str
    signed_eur: Decimal
    details: tuple  # of positions.PositionCarrying


def ledger_position_reconciliation(
    conn: Connection,
    account_code: str,
    as_of_date: str,
) -> LedgerPositionReconciliation | None:
    """EUR position-carrying reconciliation for one account, or None.

    None when the account carries no position value at ``as_of_date`` — every
    EUR account and every position-free database short-circuits here.
    """
    from komptine.positions import all_position_carrying, position_tracked_accounts

    if account_code not in position_tracked_accounts(conn):
        return None
    totals, details = all_position_carrying(conn, as_of_date)
    if account_code not in totals and account_code not in details:
        return None
    signed = _signed_position_carrying(
        conn, {account_code: totals.get(account_code, Decimal("0"))}, as_of_date
    )
    return LedgerPositionReconciliation(
        account_code=account_code,
        as_of_date=as_of_date,
        signed_eur=signed[account_code],
        details=tuple(details.get(account_code, ())),
    )


def position_ledger_overlay(
    conn: Connection,
    from_date: str | None,
    to_date: str | None,
) -> dict[str, dict]:
    """Per-account read-time position overlay for GL-shaped views.

    Shared by ``trial_balance``, the dashboard ledger index and the general
    ledger export so all three replace the same native amounts with the same
    EUR values.  Empty dict when the ledger has no positions — every consumer
    is then a strict no-op.  Per account:

    - ``excl_ouv`` / ``excl_period``: native non-EUR ``(debit, credit)`` sums
      the view must drop — class 6/7 legs (anchor-valued instead) and
      position-carried B/S accounts (carrying-valued instead);
    - ``derived_debit`` / ``derived_credit``: EUR P&L atoms (anchor flows,
      realisations, impairments, residual écart de conversion);
    - ``n_synthetic``: synthetic (non-anchor) ledger rows for the account;
    - ``carry_open_signed`` / ``carry_close_signed``: signed EUR carrying at
      the period boundaries — ``None`` on pure P&L accounts.
    """
    from komptine.positions import all_position_carrying, position_tracked_accounts

    tracked = position_tracked_accounts(conn)
    if not tracked:
        return {}

    zero = Decimal("0")
    overlay: dict[str, dict] = {}

    def _acct(code: str) -> dict:
        return overlay.setdefault(
            code,
            {
                "excl_ouv": (zero, zero),
                "excl_period": (zero, zero),
                "derived_debit": zero,
                "derived_credit": zero,
                "n_synthetic": 0,
                "carry_open_signed": None,
                "carry_close_signed": None,
            },
        )

    for d in _position_ledger_details(conn, from_date, to_date):
        a = _acct(d.account_code)
        a["derived_debit"] += d.debit
        a["derived_credit"] += d.credit
        if d.source != "anchor":
            a["n_synthetic"] += 1

    # Native non-EUR sums to drop: class 6/7 legs are anchor-valued, tracked
    # B/S accounts are carrying-valued.  An *untracked* non-EUR B/S balance is
    # a coverage error the balance sheet raises on — left native here.
    bs_noneur: set[str] = set()
    for ouv in (True, False):
        query = (
            "SELECT jel.account_code AS code, a.account_type AS atype, "
            f"COALESCE({sql_money_sum('jel.debit')}, 0) AS d, "
            f"COALESCE({sql_money_sum('jel.credit')}, 0) AS c "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON jel.entry_id = je.id "
            "JOIN accounts a ON a.code = jel.account_code "
            "WHERE jel.original_currency IS NOT NULL "
            "AND jel.original_currency != 'EUR' "
        )
        query += "AND je.journal_code = 'OUV' " if ouv else "AND je.journal_code != 'OUV' "
        params: list = []
        if not ouv and from_date:
            query += "AND je.entry_date >= ? "
            params.append(from_date)
        # The window end binds OUV too: an opening entry dated after to_date
        # is not part of this window (trial_balance applies the same rule).
        if to_date:
            query += "AND je.entry_date <= ? "
            params.append(to_date)
        query += "GROUP BY jel.account_code"
        for r in conn.execute(query, params).fetchall():
            is_pnl = r["atype"] in ("income", "expense")
            if not is_pnl and r["code"] not in tracked:
                continue
            if not is_pnl:
                bs_noneur.add(r["code"])
            a = _acct(r["code"])
            key = "excl_ouv" if ouv else "excl_period"
            pd, pc = a[key]
            a[key] = (pd + Decimal(str(r["d"])), pc + Decimal(str(r["c"])))

    # Signed EUR carrying at the period boundaries for B/S accounts.
    close_boundary = to_date or datetime.date.today().isoformat()
    totals_close, _ = all_position_carrying(conn, close_boundary)
    signed_close = _signed_position_carrying(conn, totals_close, close_boundary)
    signed_open: dict[str, Decimal] = {}
    if from_date:
        open_boundary = (
            datetime.date.fromisoformat(from_date[:10]) - datetime.timedelta(days=1)
        ).isoformat()
        totals_open, _ = all_position_carrying(conn, open_boundary)
        signed_open = _signed_position_carrying(conn, totals_open, open_boundary)

    for code in set(signed_open) | set(signed_close) | bs_noneur:
        a = _acct(code)
        a["carry_open_signed"] = signed_open.get(code, zero)
        a["carry_close_signed"] = signed_close.get(code, zero)

    return overlay


def ledger_index_accounts(conn: Connection, year: int | str) -> list[dict]:
    """Account rows for the general-ledger index page.

    Every row equals the sum of its drill-down: an account's ``debit``/
    ``credit`` are the sums over its :func:`account_ledger` rows for the year
    and ``n_lines`` is their count.  Three layers on top of the raw journal
    sums make that hold:

    - the **position overlay**: EUR anchor/synthetic atoms for
      class 6/7, Δcarrying for position-carried B/S accounts;
    - **VAT netting**: every VAT atom recognised in the year
      reduces its gross side — exactly what the drill-down nets out of its
      lines (in-window entries) or shows as standalone ``TVA`` rows (accrual
      skew, which also count into ``n_lines``); an account whose only
      activity is a skew atom is materialised;
    - **FA depreciation shortfall** (``AMO`` atoms): 63x debit / 2x9 credit
      top-ups matching the drill-down and the P&L injection;
    - **one unified 411 row**: derived VAT atoms plus the real 411 *and* 451
      postings — the same unified ledger both the 411 and 451 drill-downs
      render — so 451 does not appear as a separate row (its lines are
      inside; the trial balance keeps both codes).

    Sole exception: a position-carried B/S account (BTC/USD) shows its EUR
    Δcarrying while its drill-down rows stay native — bridged by
    :func:`ledger_position_reconciliation` on the drill-down page.
    """
    from komptine.journal import vat_expansion_atoms

    ys, ye = f"{year}-01-01", f"{year}-12-31"
    zero = Decimal("0")
    cent = Decimal("0.01")

    accounts: list[dict] = []
    by_code: dict[str, dict] = {}
    for r in conn.execute(
        "SELECT a.code, a.label, a.account_type, "
        f"COALESCE({sql_money_sum('jel.debit')}, 0) AS td, "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) AS tc, "
        "COUNT(jel.id) AS n_lines "
        "FROM accounts a "
        "JOIN journal_entry_lines jel ON jel.account_code = a.code "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.entry_date >= ? AND je.entry_date <= ? "
        "GROUP BY a.code "
        "ORDER BY a.code",
        (ys, ye),
    ).fetchall():
        entry = {
            "code": r["code"],
            "label": r["label"],
            "type": r["account_type"],
            "debit": Decimal(str(r["td"])),
            "credit": Decimal(str(r["tc"])),
            "balance": zero,
            "n_lines": r["n_lines"],
        }
        entry["balance"] = entry["debit"] - entry["credit"]
        accounts.append(entry)
        by_code[entry["code"]] = entry

    def _materialise(codes: list[str]) -> None:
        missing = sorted(set(codes) - set(by_code))
        if not missing:
            return
        ph = ",".join("?" for _ in missing)
        for ar in conn.execute(
            f"SELECT code, label, account_type FROM accounts WHERE code IN ({ph})",
            missing,
        ).fetchall():
            entry = {
                "code": ar["code"],
                "label": ar["label"],
                "type": ar["account_type"],
                "debit": zero,
                "credit": zero,
                "balance": zero,
                "n_lines": 0,
            }
            accounts.append(entry)
            by_code[entry["code"]] = entry

    touched: set[str] = set()

    # --- position overlay ---
    overlay = position_ledger_overlay(conn, ys, ye)
    if overlay:
        _materialise(list(overlay))
        # Native non-EUR sums inside the year window (the index sums all
        # journals incl. an in-year OUV, so it needs its own exclusion rather
        # than the overlay's TB-shaped OUV/non-OUV split).
        ph = ",".join("?" for _ in overlay)
        for nr in conn.execute(
            "SELECT jel.account_code AS code, "
            f"COALESCE({sql_money_sum('jel.debit')}, 0) AS d, "
            f"COALESCE({sql_money_sum('jel.credit')}, 0) AS c "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "WHERE jel.original_currency IS NOT NULL "
            "AND jel.original_currency != 'EUR' "
            f"AND je.entry_date >= ? AND je.entry_date <= ? "
            f"AND jel.account_code IN ({ph}) "
            "GROUP BY jel.account_code",
            [ys, ye, *overlay],
        ).fetchall():
            a = by_code[nr["code"]]
            a["debit"] -= Decimal(str(nr["d"]))
            a["credit"] -= Decimal(str(nr["c"]))
        for code, ov in overlay.items():
            a = by_code[code]
            a["debit"] += ov["derived_debit"]
            a["credit"] += ov["derived_credit"]
            if ov["carry_close_signed"] is not None:
                delta = ov["carry_close_signed"] - ov["carry_open_signed"]
                if delta >= zero:
                    a["debit"] += delta
                else:
                    a["credit"] += -delta
            a["n_lines"] += ov["n_synthetic"]
            touched.add(code)

    # --- FA depreciation shortfall (AMO atoms) ---
    dep_atoms = _depreciation_atoms_cached(conn, ys, ye, None)
    if dep_atoms:
        _materialise([a.account_code for a in dep_atoms])
        for atom in dep_atoms:
            a = by_code[atom.account_code]
            a["debit"] += atom.debit
            a["credit"] += atom.credit
            a["n_lines"] += 1
            touched.add(atom.account_code)

    # --- VAT netting + the unified 411 row ---
    atoms = vat_expansion_atoms(conn, ys, ye)
    if atoms:
        _materialise([a.account_code for a in atoms])
    vat_411_debit = zero
    vat_411_credit = zero
    for atom in atoms:
        a = by_code[atom.account_code]
        # Same arithmetic as the drill-down: an in-window atom nets into its
        # gross line; a skew atom shows as a negative row on the same side —
        # either way the side's sum drops by the deductible VAT.
        if atom.is_debit:
            a["debit"] -= atom.deductible_vat
            vat_411_debit += atom.deductible_vat
        else:
            a["credit"] -= atom.deductible_vat
            vat_411_credit += atom.deductible_vat
        if not (ys <= atom.entry_date <= ye):
            a["n_lines"] += 1  # rendered as a standalone TVA row
        touched.add(atom.account_code)

    real_vat_rows = [
        by_code.pop(c) for c in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT) if c in by_code
    ]
    accounts = [a for a in accounts if a["code"] not in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT)]
    if atoms or real_vat_rows:
        meta = conn.execute(
            "SELECT label, account_type FROM accounts WHERE code = ?",
            (VAT_INPUT_ACCOUNT,),
        ).fetchone()
        unified = {
            "code": VAT_INPUT_ACCOUNT,
            "label": meta["label"] if meta else VAT_INPUT_ACCOUNT,
            "type": meta["account_type"] if meta else "asset",
            "debit": vat_411_debit + sum((r["debit"] for r in real_vat_rows), zero),
            "credit": vat_411_credit + sum((r["credit"] for r in real_vat_rows), zero),
            "balance": zero,
            "n_lines": len(atoms) + sum(r["n_lines"] for r in real_vat_rows),
        }
        accounts.append(unified)
        by_code[VAT_INPUT_ACCOUNT] = unified
        touched.add(VAT_INPUT_ACCOUNT)

    for code in touched:
        a = by_code[code]
        a["debit"] = a["debit"].quantize(cent)
        a["credit"] = a["credit"].quantize(cent)
    for a in accounts:
        a["balance"] = a["debit"] - a["credit"]

    accounts.sort(key=lambda a: a["code"])
    return accounts


def _vat_atoms_cached(conn: Connection, from_date: str | None, to_date: str | None, _cache):
    """Window-keyed memo of ``journal.vat_expansion_atoms`` (no-op without a cache)."""
    from komptine.journal import vat_expansion_atoms

    if _cache is None:
        return vat_expansion_atoms(conn, from_date, to_date)
    key = ("vat_atoms", from_date, to_date)
    if key not in _cache:
        _cache[key] = vat_expansion_atoms(conn, from_date, to_date)
    return _cache[key]


def _position_details_cached(conn: Connection, from_date: str | None, to_date: str | None, _cache):
    """Window-keyed memo of ``_position_ledger_details`` (no-op without a cache)."""
    if _cache is None:
        return _position_ledger_details(conn, from_date, to_date)
    key = ("pos_details", from_date, to_date)
    if key not in _cache:
        _cache[key] = _position_ledger_details(conn, from_date, to_date)
    return _cache[key]


def _depreciation_atoms_cached(
    conn: Connection, from_date: str | None, to_date: str | None, _cache
):
    """Window-keyed memo of ``derived_depreciation_atoms`` (no-op without a cache)."""
    from komptine.fixed_assets import derived_depreciation_atoms

    if _cache is None:
        return derived_depreciation_atoms(conn, from_date, to_date)
    key = ("dep_atoms", from_date, to_date)
    if key not in _cache:
        _cache[key] = derived_depreciation_atoms(conn, from_date, to_date)
    return _cache[key]


def account_ledger(
    conn: Connection,
    account_code: str,
    from_date: str | None = None,
    to_date: str | None = None,
    fx_convert: bool = True,
    *,
    _cache: dict | None = None,
) -> list[LedgerRow]:
    """Get the full ledger for an account with running balance.

    Amounts on posted lines are returned in the account's **native** (stored)
    currency — there is no year-end FX conversion — EXCEPT non-EUR class 6/7
    lines when the ledger has positions: those show their settlement-anchor
    EUR value (``source = "position_anchor"``, the exact atom the P&L uses;
    the native amount stays in ``original_currency``/``original_amount``).
    Position-register realisations, held impairments and the residual écart de
    conversion appear as synthetic rows (``source = "position"``), so the
    ledger of every income/expense account foots to its P&L line.  Fixed-asset depreciation
    shortfall appears as synthetic ``AMO`` rows (``source = "depreciation"``) so the ledger
    foots to the P&L 63x charge and the B/S 2x9 stock the same way the webapp shows — never a
    webapp-only side panel the export omits.  The EUR view of a non-EUR *balance-sheet* account
    still lives in the position register — see :func:`ledger_position_reconciliation`.
    ``fx_convert`` is retained for call-site compatibility but ignored.

    For accounts that carry VAT-expanded amounts (expense/income accounts
    with linked documents), the amounts are adjusted to show base amounts
    instead of gross.

    For 411 or 451, returns the unified VAT ledger (all expansion-derived
    rows plus real postings to either account).

    ``_cache`` follows the report-function convention (see
    ``design/core-principles.md``): callers iterating many accounts over the
    same window (general-ledger export, the ledger-vs-TB audit check) pass a
    shared dict so the window's VAT atoms, position details and depreciation
    atoms are resolved once instead of once per account.
    """
    if account_code in (VAT_INPUT_ACCOUNT, VAT_OUTPUT_ACCOUNT):
        return _vat_account_ledger(conn, VAT_INPUT_ACCOUNT, from_date, to_date, _cache=_cache)

    # One row per posting line.  The supporting documents are resolved separately
    # (journal.line_documents) rather than joined in: joining allocations here
    # repeated the line once per document and the running balance counted the
    # amount once per copy.
    query = (
        "SELECT je.entry_date, je.journal_code, je.id as entry_id, jel.id AS line_id, "
        "je.description, "
        "CAST(jel.debit AS REAL) AS debit, CAST(jel.credit AS REAL) AS credit, "
        "jel.original_currency, jel.original_amount "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code = ?"
    )
    params: list = []
    params.append(account_code)
    if from_date:
        query += " AND je.entry_date >= ?"
        params.append(from_date)
    if to_date:
        query += " AND je.entry_date <= ?"
        params.append(to_date)
    query += " ORDER BY je.entry_date, je.id, jel.id"

    db_rows = conn.execute(query, params).fetchall()

    # Per-line VAT adjustments from the SAME atoms the aggregate reports use
    # : allocation proportion, split-entry weights,
    # deductibility caps, payroll/OUV exclusions and the accrual recognition
    # window all match vat_expansion_adjustments by construction.  Keyed by
    # LINE, not by entry: an entry may post to this account twice.  An atom
    # recognised in the window while its gross line is posted outside it
    # (accrual skew) becomes a standalone adjustment row below.
    from komptine.journal import line_documents

    vat_by_line: dict[int, Decimal] = {}
    vat_skew: list = []
    for a in _vat_atoms_cached(conn, from_date, to_date, _cache):
        if a.account_code != account_code:
            continue
        in_window = (from_date is None or a.entry_date >= from_date) and (
            to_date is None or a.entry_date <= to_date
        )
        if in_window:
            vat_by_line[a.line_id] = vat_by_line.get(a.line_id, Decimal("0")) + a.deductible_vat
        else:
            vat_skew.append(a)

    docs_by_line = line_documents(conn, [row["entry_id"] for row in db_rows])

    # Position-register atoms for this account: anchor atoms
    # replace the native amounts of non-EUR class 6/7 lines in place; the
    # realisation / impairment / residual atoms become synthetic rows.  Both
    # are empty on a position-free database, so this whole block is a no-op.
    pos_details = _position_details_cached(conn, from_date, to_date, _cache)
    anchor_by_line = {
        d.line_id: d for d in pos_details if d.source == "anchor" and d.account_code == account_code
    }
    synth = [
        d
        for d in pos_details
        if d.account_code == account_code and d.source != "anchor" and (d.debit or d.credit)
    ]

    prelim: list[dict] = []
    for row in db_rows:
        debit = Decimal(str(row["debit"]))
        credit = Decimal(str(row["credit"]))
        source = None
        atom = anchor_by_line.get(row["line_id"])
        if atom is not None:
            debit, credit = atom.debit, atom.credit
            source = "position_anchor"
        line_adj = vat_by_line.get(row["line_id"], Decimal("0"))
        if line_adj:
            if debit > Decimal("0"):
                debit -= line_adj
            elif credit > Decimal("0"):
                credit -= line_adj
        orig_ccy = row["original_currency"]
        orig_amt = (
            Decimal(str(row["original_amount"])) if row["original_amount"] is not None else None
        )
        amount_ccy = orig_ccy if (orig_ccy and orig_ccy != "EUR" and source is None) else None
        doc_ids = docs_by_line.get(row["line_id"], ())
        prelim.append(
            {
                "entry_date": row["entry_date"],
                "journal_code": row["journal_code"],
                "entry_id": row["entry_id"],
                "description": row["description"],
                "document_id": doc_ids[0] if len(doc_ids) == 1 else None,
                "document_ids": doc_ids,
                "debit": debit,
                "credit": credit,
                "original_currency": orig_ccy,
                "original_amount": orig_amt,
                "source": source,
                "amount_currency": amount_ccy,
                "position_id": None,
                "synthetic": 0,
            }
        )
    for d in synth:
        prelim.append(
            {
                "entry_date": d.date,
                "journal_code": "POS",
                "entry_id": d.entry_id,
                "description": d.description,
                "document_id": None,
                "document_ids": (),
                "debit": d.debit,
                "credit": d.credit,
                "original_currency": d.currency,
                "original_amount": d.native_amount,
                "source": "position",
                "amount_currency": None,
                "position_id": d.position_id,
                "synthetic": 1,
            }
        )
    for a in vat_skew:
        # The VAT slice of a document recognised in this window while its
        # gross line is posted in another: shown as a reduction
        # of the gross side (negative debit/credit), mirroring how the trial
        # balance subtracts it from the account's period sums.
        desc = M_(
            "VAT share to 411 — entry #{entry_id} of {date}",
            fr="Part TVA vers 411 — écriture #{entry_id} du {date}",
            entry_id=a.entry_id,
            date=a.entry_date,
        )
        prelim.append(
            {
                "entry_date": a.recognition_date,
                "journal_code": "TVA",
                "entry_id": a.entry_id,
                "description": desc,
                "document_id": a.document_id,
                "document_ids": (a.document_id,),
                "debit": -a.deductible_vat if a.is_debit else Decimal("0"),
                "credit": Decimal("0") if a.is_debit else -a.deductible_vat,
                "original_currency": None,
                "original_amount": None,
                "source": "vat_expansion",
                "amount_currency": None,
                "position_id": None,
                "synthetic": 1,
            }
        )

    # Fixed-asset depreciation shortfall (register top-up): same atoms the
    # P&L injects and the trial balance carries, so the ledger export matches
    # the webapp and foots to the P&L 63x / B/S 2x9 figures.
    for atom in _depreciation_atoms_cached(conn, from_date, to_date, _cache):
        if atom.account_code != account_code:
            continue
        prelim.append(
            {
                "entry_date": atom.entry_date,
                "journal_code": atom.journal_code,
                "entry_id": None,
                "description": atom.description,
                "document_id": None,
                "document_ids": (),
                "debit": atom.debit,
                "credit": atom.credit,
                "original_currency": None,
                "original_amount": None,
                "source": atom.source,
                "amount_currency": None,
                "position_id": None,
                "synthetic": 1,
            }
        )

    # Stable sort: posted rows keep their (entry_date, entry_id) order;
    # synthetic rows land after posted rows of the same date.
    prelim.sort(key=lambda r: (r["entry_date"], r["synthetic"]))

    rows: list[LedgerRow] = []
    running_balance = Decimal("0")
    for m in prelim:
        running_balance += m["debit"] - m["credit"]
        rows.append(
            LedgerRow(
                entry_date=m["entry_date"],
                journal_code=m["journal_code"],
                entry_id=m["entry_id"],
                description=m["description"],
                document_id=m["document_id"],
                debit=m["debit"],
                credit=m["credit"],
                balance=running_balance,
                original_currency=m["original_currency"],
                original_amount=m["original_amount"],
                source=m["source"],
                amount_currency=m["amount_currency"],
                position_id=m["position_id"],
                document_ids=m["document_ids"],
            )
        )

    return rows


def _vat_account_ledger(
    conn: Connection,
    account_code: str,
    from_date: str | None = None,
    to_date: str | None = None,
    *,
    _cache: dict | None = None,
) -> list[LedgerRow]:
    """Generate ledger for the unified VAT account (411).

    All expansion-derived VAT (purchases and sales) is consolidated into 411.
    Real journal postings to both 411 and 451 are included (VAT payments hit
    either account).  Requesting the 451 ledger redirects here since the
    presentation-time flip means the underlying data is all on 411.

    The synthetic rows are :func:`journal.vat_expansion_atoms` — the exact
    deductible atoms the trial balance's 411 totals aggregate, recognised on
    their accrual date (document date / entry date / link ``vat_date``) — so
    the ledger closes on the trial-balance 411+451 balance by construction
    (the previous query took the raw document VAT with no
    deductibility cap, no apportionment weight, no payroll/OUV exclusion and
    only the direct-allocation branch).
    """
    atoms = _vat_atoms_cached(conn, from_date, to_date, _cache)

    # Entry header text for the synthetic rows, one query.
    entry_ids = {a.entry_id for a in atoms}
    headers: dict[int, tuple] = {}
    if entry_ids:
        ph = ",".join("?" for _ in entry_ids)
        for r in conn.execute(
            f"SELECT id, journal_code, description FROM journal_entries WHERE id IN ({ph})",
            list(entry_ids),
        ).fetchall():
            headers[r["id"]] = (r["journal_code"], r["description"])

    merged: list[dict] = []
    for a in atoms:
        journal_code, description = headers[a.entry_id]
        merged.append(
            {
                "entry_date": a.recognition_date,
                "journal_code": journal_code,
                "entry_id": a.entry_id,
                "description": description,
                "document_id": a.document_id,
                "debit": a.deductible_vat if a.is_debit else Decimal("0"),
                "credit": Decimal("0") if a.is_debit else a.deductible_vat,
                "source": "vat_expansion",
            }
        )

    # Real journal postings to 411 or 451 (VAT payments/refunds)
    raw_date_where = ""
    raw_params: list = []
    if from_date:
        raw_date_where += " AND je.entry_date >= ?"
        raw_params.append(from_date)
    if to_date:
        raw_date_where += " AND je.entry_date <= ?"
        raw_params.append(to_date)

    raw_rows = conn.execute(
        "SELECT je.entry_date, je.journal_code, je.id AS entry_id, "
        "je.description, NULL AS document_id, "
        "CAST(jel.debit AS REAL) AS debit, CAST(jel.credit AS REAL) AS credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        f"WHERE jel.account_code IN ('411', '451') {raw_date_where} "
        "ORDER BY je.entry_date, je.id",
        raw_params,
    ).fetchall()

    for r in raw_rows:
        merged.append(
            {
                "entry_date": r["entry_date"],
                "journal_code": r["journal_code"],
                "entry_id": r["entry_id"],
                "description": r["description"],
                "document_id": r["document_id"],
                "debit": Decimal(str(r["debit"])),
                "credit": Decimal(str(r["credit"])),
                "source": None,
            }
        )

    merged.sort(key=lambda r: (r["entry_date"], r["entry_id"]))

    rows: list[LedgerRow] = []
    running_balance = Decimal("0")
    for m in merged:
        running_balance += m["debit"] - m["credit"]
        rows.append(
            LedgerRow(
                entry_date=m["entry_date"],
                journal_code=m["journal_code"],
                entry_id=m["entry_id"],
                description=m["description"],
                document_id=m["document_id"],
                debit=m["debit"],
                credit=m["credit"],
                balance=running_balance,
                source=m["source"],
                # Unlike the account ledger, a row here IS a document's VAT line
                # — the one-row-per-document shape is the point, not a fan-out.
                document_ids=(m["document_id"],) if m["document_id"] else (),
            )
        )

    return rows


def unmatched_report(conn: Connection) -> UnmatchedReport:
    """The bank transactions without a journal entry, and the documents in no allocation.

    Every year. Not the booked payments still waiting for their document: the coverage
    (``dashboard._coverage_data``, doctor's step 05) holds those. A document linked to a
    journal entry alone (``entry_document_links``) is listed.
    """
    bank_rows = conn.execute(
        "SELECT id, tx_date, amount, counterparty_name "
        "FROM bank_transactions "
        "WHERE id NOT IN ("
        "  SELECT bank_transaction_id FROM journal_entries"
        "  WHERE bank_transaction_id IS NOT NULL) "
        "ORDER BY tx_date"
    ).fetchall()
    unmatched_bank = [
        {
            "id": r["id"],
            "tx_date": r["tx_date"],
            "amount": Decimal(str(r["amount"])),
            "counterparty_name": r["counterparty_name"],
        }
        for r in bank_rows
    ]

    doc_rows = conn.execute(
        "SELECT id, document_date, supplier_or_customer, amount_incl_vat "
        "FROM documents "
        "WHERE is_void = 0 AND id NOT IN (SELECT document_id FROM allocations) "
        "ORDER BY document_date"
    ).fetchall()
    unmatched_docs = [
        {
            "id": r["id"],
            "document_date": r["document_date"],
            "supplier_or_customer": r["supplier_or_customer"],
            "amount_incl_vat": Decimal(str(r["amount_incl_vat"])),
        }
        for r in doc_rows
    ]

    return UnmatchedReport(
        unmatched_bank_txns=unmatched_bank,
        unmatched_documents=unmatched_docs,
    )


# ---------------------------------------------------------------------------
# DNA (Dépenses Non Admises) report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DnaReportRow:
    """One DNA account's income deductibility breakdown."""

    account_code: str
    account_label: str
    expense_amount: Decimal
    vat_deductibility_pct: Decimal
    income_deductibility_pct: Decimal
    deductible_amount: Decimal
    non_deductible_amount: Decimal
    #: Set on the row that limits a car's own depreciation (a vehicle-linked
    #: fixed asset, BizTax 1205): the dotation account is shared, so the row is
    #: identified by its vehicle and asset rather than by its account alone.
    vehicle_id: str | None = None
    asset_id: int | None = None
    #: The official 275.1.A code when the row is not one account's rate but a
    #: rule of its own (1217, the write-downs and losses on shares), so the
    #: fill sheet never guesses it from a prefix.
    biztax_code: str | None = None


@dataclass(frozen=True)
class DnaReport:
    """Full DNA report for a fiscal year."""

    year: int
    rows: list[DnaReportRow]
    total_expense: Decimal
    total_deductible: Decimal
    total_non_deductible: Decimal
    #: The share write-downs, realised losses and reversals of the window
    #: (``komptine.write_downs.ShareItem``): the 1217 row adds back the first two,
    #: the fill sheet turns a reversal into the 1052 blocker. Empty when the
    #: year belongs to an exercise whose return was filed before the rule.
    share_items: tuple = ()


def dna_report(
    conn: Connection,
    year: int,
    *,
    to_date: str | None = None,
    include_tax_provision: bool = True,
    _cache: dict | None = None,
) -> DnaReport:
    """Compute the DNA (Dépenses Non Admises) report for a fiscal year.

    For each DNA account, shows the P&L expense amount (after VAT expansion
    adjustments) and the income-deductible vs non-deductible split.

    Account 670 (income tax) is synthetic — the fiscal provision injected by
    profit_and_loss(), not stored in journal entries.  The fiscal engine
    itself calls this report with ``include_tax_provision=False`` to obtain
    the NON-TAX DNA its taxable base needs — that variant never touches the
    P&L, which is what breaks the provision→DNA→provision cycle (the
    provision is DNA in full, so the base is invariant to its size).

    ``to_date`` truncates the window inside ``year`` (mid-year balance
    sheets). Vehicle-mapped accounts use CO2-based deductibility from the
    vehicle register instead of the flat DNA_INCOME_DEDUCTIBILITY rates.
    """
    from komptine.vat import (
        DNA_INCOME_DEDUCTIBILITY,
        DNA_VAT_DEDUCTIBILITY,
        load_income_deductibility_overrides,
        load_vat_deductibility_overrides,
        resolve_income_deductibility,
        resolve_vat_deductibility,
    )
    from komptine.vehicles import vehicle_income_deductibility_overrides

    from_date = f"{year}-01-01"
    year_end = f"{year}-12-31"
    to_date = year_end if to_date is None or to_date > year_end else to_date

    if _cache is None:
        _cache = {}
    cache_key = ("dna", year, to_date, include_tax_provision)
    if cache_key in _cache:
        return _cache[cache_key]

    vehicle_overrides = vehicle_income_deductibility_overrides(conn, year)
    vat_overrides = load_vat_deductibility_overrides(conn)
    income_overrides = load_income_deductibility_overrides(conn)

    all_prefixes = sorted(set(DNA_INCOME_DEDUCTIBILITY) | set(DNA_VAT_DEDUCTIBILITY))
    like_clauses = " OR ".join(f"jel.account_code LIKE '{p}%'" for p in all_prefixes)

    # Accounts outside the DNA prefixes that carry a cap of their own: a vehicle's
    # mapping, or an income override below 1 (the fines a book kept on 663 under the
    # earlier chart, migration 501).
    capped_by_override = [code for code, rate in income_overrides.items() if rate < 1]
    extra_accts = sorted(
        a
        for a in {*vehicle_overrides, *capped_by_override}
        if not any(a.startswith(p) for p in all_prefixes)
    )
    if extra_accts:
        extra_ph = " OR ".join("jel.account_code = ?" for _ in extra_accts)
        where_clause = f"({like_clauses}) OR ({extra_ph})"
    else:
        where_clause = f"({like_clauses})"
        extra_accts = []

    # EUR / untagged lines are summed as they stand. A non-EUR line's native
    # amount is NOT euros: like the P&L, it takes its EUR value from the
    # position register's settlement anchor — a foreign-currency bill summed
    # natively would misstate the add-back by the exchange rate.
    raw_balances: dict[str, Decimal] = {}
    has_foreign_lines = False
    for row in conn.execute(
        "SELECT jel.account_code, "
        "(jel.original_currency IS NULL OR jel.original_currency = 'EUR') AS is_eur, "
        f"COALESCE({sql_money_sum('jel.debit')}, 0) - "
        f"COALESCE({sql_money_sum('jel.credit')}, 0) AS balance "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        f"WHERE je.journal_code != 'OUV' AND ({where_clause}) "
        "AND je.entry_date >= ? AND je.entry_date <= ? "
        "GROUP BY jel.account_code, is_eur",
        tuple(extra_accts) + (from_date, to_date),
    ).fetchall():
        if not row["is_eur"]:
            has_foreign_lines = True
            continue
        raw_balances[row["account_code"]] = Decimal(str(row["balance"])).quantize(Decimal("0.01"))
    # The anchors exist only for a full calendar year — exactly the windows in
    # which the P&L carries non-EUR lines at all (``_pretax_pnl``).
    if has_foreign_lines and from_date == f"{year}-01-01" and to_date == year_end:
        anchors = _position_pnl_breakdown_cached(conn, from_date, to_date, _cache)
        for acct, amount in anchors.items():
            if any(acct.startswith(p) for p in all_prefixes) or acct in extra_accts:
                raw_balances[acct] = (raw_balances.get(acct, Decimal("0")) + amount).quantize(
                    Decimal("0.01")
                )

    # Inject synthetic 670 (fiscal provision) from the P&L — not in journal
    # entries. Skipped for the fiscal engine's own non-tax-DNA pass, which
    # must never trigger a P&L (see docstring). Additive: a year can also
    # carry BOOKED 670 lines (historical tax charges booked by hand), and the
    # Cadre III add-back must cover booked + synthetic — the P&L's merged 670
    # charge. The .get default is legitimate: no booked 670 is
    # the normal case, not a missing required value.
    if include_tax_provision:
        pnl = profit_and_loss(conn, from_date, to_date, _cache=_cache)
        if pnl.tax_provision > Decimal("0"):
            raw_balances[TAX_EXPENSE_ACCOUNT] = (
                raw_balances.get(TAX_EXPENSE_ACCOUNT, Decimal("0")) + pnl.tax_provision
            )

    adj, *_ = _vat_expansion_adjustments_cached(conn, from_date, to_date, _cache)

    labels: dict[str, str] = {}
    if raw_balances:
        ph = ",".join("?" for _ in raw_balances)
        for row in conn.execute(
            f"SELECT code, label FROM accounts WHERE code IN ({ph})",
            list(raw_balances),
        ).fetchall():
            labels[row["code"]] = row["label"]

    rows: list[DnaReportRow] = []
    total_expense = Decimal("0")
    total_deductible = Decimal("0")
    total_non_deductible = Decimal("0")

    for acct in sorted(raw_balances):
        raw = raw_balances[acct]

        # 670 is synthetic — skip VAT expansion adjustments (none exist)
        if acct == TAX_EXPENSE_ACCOUNT:
            expense = raw
        else:
            dr_adj, cr_adj = adj.get(acct, (Decimal("0"), Decimal("0")))
            expense = (raw - dr_adj + cr_adj).quantize(Decimal("0.01"))
        if expense == Decimal("0"):
            continue

        # Vehicle-mapped accounts use CO2-based deductibility; otherwise a
        # per-account override wins over the greedy DNA prefix (a chart may
        # hang honoraires under the réception prefix — see
        # resolve_income_deductibility).
        if acct in vehicle_overrides:
            income_pct = vehicle_overrides[acct]
        else:
            income_pct = resolve_income_deductibility(acct, income_overrides)
        vat_pct = resolve_vat_deductibility(acct, vat_overrides)
        deductible = (expense * income_pct).quantize(Decimal("0.01"))
        non_deductible = expense - deductible

        rows.append(
            DnaReportRow(
                account_code=acct,
                account_label=labels.get(acct, acct),
                expense_amount=expense,
                vat_deductibility_pct=vat_pct,
                income_deductibility_pct=income_pct,
                deductible_amount=deductible,
                non_deductible_amount=non_deductible,
            )
        )
        total_expense += expense
        total_deductible += deductible
        total_non_deductible += non_deductible

    # A car's own depreciation (art. 66 CIR92, BizTax 1205).  It lands on the
    # shared dotation account, which no vehicle mapping can claim, so each
    # vehicle-linked asset contributes its own row at its vehicle's rate.  Only
    # a full calendar year carries it: the P&L injects register depreciation
    # for whole years only (``depreciation_for_period``), and a mid-year window
    # must not limit a charge its P&L does not contain.
    if from_date == f"{year}-01-01" and to_date == year_end:
        from komptine.vehicles import vehicle_depreciation_charges

        for charge in vehicle_depreciation_charges(conn, year):
            acct = charge.depreciation_account
            label_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?", (acct,)
            ).fetchone()
            base_label = label_row["label"] if label_row else acct
            rows.append(
                DnaReportRow(
                    account_code=acct,
                    account_label=f"{base_label} — {charge.asset_label}",
                    expense_amount=charge.amount,
                    vat_deductibility_pct=Decimal("1"),
                    income_deductibility_pct=charge.deductibility_pct,
                    deductible_amount=charge.deductible_amount,
                    non_deductible_amount=charge.non_deductible_amount,
                    vehicle_id=charge.vehicle.id,
                    asset_id=charge.asset_id,
                )
            )
            total_expense += charge.amount
            total_deductible += charge.deductible_amount
            total_non_deductible += charge.non_deductible_amount

        # Art. 66 §3 3°: the benefit in kind taxed on the car's user leaves the
        # limited base, so the 1205 add-back shrinks by its non-deductible
        # share — the 1206 share (17 % / 40 % of the gross benefit) is what the
        # company adds back for it instead. The car must be named on the record.
        from komptine.biztax import load_car_benefit
        from komptine.vehicles import (
            BENEFIT_REDUCTION_LABEL,
            benefit_base_reduction,
            get_vehicle,
            inactive_car_rule_applies,
            is_fuel_account,
            vehicle_account_mappings,
            year_account_vehicles,
        )

        benefit = load_car_benefit(conn, year)
        if benefit is not None and benefit.vehicle_id:
            vid = benefit.vehicle_id
            if inactive_car_rule_applies(conn, year):
                # A shared account is split among the cars taking its costs that
                # year, the cars whose rates the override averages.
                mappings = {
                    acct: [v.id for v in cars]
                    for acct, cars in year_account_vehicles(conn, year).items()
                }
            else:  # filed before the rule: every active car mapped to the account
                mappings = vehicle_account_mappings(conn)
            fuel_costs = other_costs = Decimal("0")
            for r in rows:
                if r.vehicle_id == vid:
                    other_costs += r.expense_amount
                elif r.vehicle_id is None and r.account_code in vehicle_overrides:
                    vids = mappings.get(r.account_code, [])
                    if vid in vids:
                        share = r.expense_amount / len(vids)
                        if is_fuel_account(r.account_code):
                            fuel_costs += share
                        else:
                            other_costs += share
            red = benefit_base_reduction(
                get_vehicle(conn, vid),
                year,
                benefit.atn_amount,
                fuel_costs=fuel_costs,
                other_costs=other_costs,
            )
            if red.base != Decimal("0"):
                rows.append(
                    DnaReportRow(
                        account_code="",
                        account_label=BENEFIT_REDUCTION_LABEL,
                        expense_amount=-red.base,
                        vat_deductibility_pct=Decimal("1"),
                        income_deductibility_pct=Decimal("0"),
                        deductible_amount=-(red.base - red.non_deductible),
                        non_deductible_amount=-red.non_deductible,
                        vehicle_id=vid,
                    )
                )
                total_expense -= red.base
                total_deductible -= red.base - red.non_deductible
                total_non_deductible -= red.non_deductible

        # Art. 66 §1: a car's disposal loss is deductible only in the ratio of
        # accepted to booked depreciation over the years held. After the
        # benefit reduction on purpose — a capital loss is not a running cost
        # the user's benefit displaces. A gain has no DNA row: its untaxed
        # share, and a disposal with no recorded price, are fill-sheet blockers.
        from komptine.vehicles import DISPOSAL_LOSS_LABEL, vehicle_disposals

        for disposal in vehicle_disposals(conn, year).computed:
            if disposal.result >= Decimal("0"):
                continue
            loss = -disposal.result
            refused = disposal.non_deductible_loss
            rows.append(
                DnaReportRow(
                    account_code="",
                    account_label=join_messages(" — ", (DISPOSAL_LOSS_LABEL, disposal.asset_label)),
                    expense_amount=loss,
                    vat_deductibility_pct=Decimal("1"),
                    income_deductibility_pct=disposal.accepted_pct,
                    deductible_amount=loss - refused,
                    non_deductible_amount=refused,
                    vehicle_id=disposal.vehicle.id,
                    asset_id=disposal.asset_id,
                )
            )
            total_expense += loss
            total_deductible += loss - refused
            total_non_deductible += refused

    # Write-downs and realised losses on shares (art. 198 §1 7° CIR92, BizTax
    # 1217): not one account's rate — a contra, a disposal entry, a position —
    # so one row of its own. A year whose return was filed before the rule
    # keeps its old form (``write_downs.rule_applies``).
    from komptine.write_downs import SHARE_DNA_LABEL, rule_applies, share_losses

    share_items: tuple = ()
    if rule_applies(conn, year, _cache=_cache):
        shares = share_losses(conn, from_date, to_date, _cache=_cache)
        share_items = shares.items
        if shares.dna != Decimal("0"):
            rows.append(
                DnaReportRow(
                    account_code="",
                    account_label=SHARE_DNA_LABEL,
                    expense_amount=shares.dna,
                    vat_deductibility_pct=Decimal("1"),
                    income_deductibility_pct=Decimal("0"),
                    deductible_amount=Decimal("0"),
                    non_deductible_amount=shares.dna,
                    biztax_code="1217",
                )
            )
            total_expense += shares.dna
            total_non_deductible += shares.dna

    report = DnaReport(
        year=year,
        rows=rows,
        total_expense=total_expense,
        total_deductible=total_deductible,
        total_non_deductible=total_non_deductible,
        share_items=share_items,
    )
    _cache[cache_key] = report
    return report
