"""Belgian corporate tax return (ISoc/VenB) computation.

Derives auto-computable cadres from existing report functions.
Takes income year (not assessment year) — consistent with all other
functions in the codebase.

There is no XBRL export: the return is typed on the BizTax website from
:mod:`komptine.biztax_fillsheet`, which maps these cadres onto the official
275.1.A / 275U codes (see ``design/biztax.md``).
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from typing import TYPE_CHECKING

from komptine.branding import display_name
from komptine.company import require_corporate
from komptine.db import Connection, OperationalError, sql_money_sum
from komptine.exercise import Closing, exercise_of, load_closing
from komptine.i18n import M_
from komptine.locked_years import FILED_PROVISION_WAY_OUT, holds

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger("komptine.biztax")

ZERO = Decimal("0")
_Q = Decimal("0.01")


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CadreILine:
    """One line in Cadre I — Situation de début.

    ``code`` is komptine's own line number, NOT an official 275.1.A code (the
    form's 1301 is *dividendes ordinaires*, its 1801 a yes/no box): the
    official codes live in :mod:`komptine.biztax_fillsheet`, which is what gets
    typed into BizTax.
    """

    code: int
    description: str
    amount: Decimal


@dataclass(frozen=True)
class CadreI:
    """Cadre I — Starting position derived from reserve and retained-earnings movements."""

    reserves_end: Decimal
    reserves_start: Decimal
    reserves_movement: Decimal
    carried_forward_end: Decimal
    carried_forward_start: Decimal
    carried_forward_movement: Decimal
    result_of_period: Decimal

    @property
    def lines(self) -> list[CadreILine]:
        """Return Cadre I as a list of biztax code lines."""
        return [
            CadreILine(
                1001,
                M_("Reserves — end of period", fr="Réserves — fin de période"),
                self.reserves_end,
            ),
            CadreILine(
                1011,
                M_("Reserves — start of period", fr="Réserves — début de période"),
                self.reserves_start,
            ),
            CadreILine(
                1021,
                M_("Movement in reserves", fr="Mouvement des réserves"),
                self.reserves_movement,
            ),
            CadreILine(
                1030,
                M_(
                    "Profit (loss) carried forward — end of period",
                    fr="Bénéfice (perte) reporté(e) — fin de période",
                ),
                self.carried_forward_end,
            ),
            CadreILine(
                1040,
                M_(
                    "Profit (loss) carried forward — start of period",
                    fr="Bénéfice (perte) reporté(e) — début de période",
                ),
                self.carried_forward_start,
            ),
            CadreILine(
                1050,
                M_("Movement in the carried-forward result", fr="Mouvement du résultat reporté"),
                self.carried_forward_movement,
            ),
            CadreILine(
                1060,
                M_("Result of the period", fr="Résultat de la période"),
                self.result_of_period,
            ),
        ]


@dataclass(frozen=True)
class CadreIIIRow:
    """One line in Cadre III — a single DNA account breakdown."""

    account_code: str
    account_label: str
    expense_amount: Decimal
    non_deductible_amount: Decimal
    #: The vehicle whose own depreciation this row limits (art. 66, BizTax 1205)
    #: — the dotation account is shared, so the account alone does not say it.
    vehicle_id: str | None = None
    #: The official 275.1.A code when the row is not an account at all (the
    #: 1206 car-benefit share, the 1217 write-downs and losses on shares), so
    #: the fill sheet never guesses it from a prefix.
    biztax_code: str | None = None


@dataclass(frozen=True)
class CadreIII:
    """Cadre III — Dépenses non admises."""

    total_dna: Decimal
    tax_provision_dna: Decimal
    rows: list[CadreIIIRow] = field(default_factory=list)
    #: Of ``total_dna``: the art. 198 §1 9° share of car benefits in kind
    #: (code 1206) — a DNA no deduction may reach (art. 206/3 §1), so it is
    #: taxed even in a loss year. Zero unless a ``car_benefit`` record exists.
    car_benefit_dna: Decimal = ZERO
    #: The share write-downs, realised losses and reversals of the exercise
    #: (``komptine.write_downs.ShareItem``, every member year): the first two are
    #: the 1217 row, a reversal is the fill sheet's 1052 blocker.
    share_items: tuple = ()

    @property
    def share_losses_dna(self) -> Decimal:
        """Of ``total_dna``: the write-downs and losses on shares (code 1217)."""
        return sum((r.non_deductible_amount for r in self.rows if r.biztax_code == "1217"), ZERO)


@dataclass(frozen=True)
class CadreVIAsset:
    """One qualifying asset in Cadre VI — investment deduction."""

    asset_id: int
    label: str
    acquisition_date: str
    net_acquisition_cost: Decimal
    deduction_category: str | None
    deduction_rate: Decimal
    deduction_amount: Decimal
    #: Column of the 275U the asset is declared in ("ordinaire", "energy",
    #: "patent", "digital"), or "" when it claims nothing. It can differ from
    #: ``deduction_category``: the category says what the asset IS, the column
    #: says where the rate came from — an energy asset with no attestation is
    #: declared, correctly, in the ordinary column.
    column: str = ""
    #: Share of the investment value that still opens the deduction after the
    #: art. 75, 3° cession-of-use test. 1 when the company keeps
    #: the use or the asset was never assessed; a fraction for a mixed asset.
    kept_fraction: Decimal = Decimal("1")
    #: "ok" / "partiel" / "exclu" / "a_verifier", or "" when never assessed.
    art75_verdict: str = ""
    #: Undiscounted deduction, before the kept fraction — what would be claimed
    #: if the whole asset qualified. Equals ``deduction_amount`` when it does.
    gross_deduction_amount: Decimal = ZERO


@dataclass(frozen=True)
class CadreVI:
    """Cadre VI — Déduction pour investissement."""

    assets: list[CadreVIAsset] = field(default_factory=list)
    # Acquisitions of the year whose deduction_category is "none" (excluded
    # from the investment deduction, e.g. passenger cars or buildings let to
    # third parties). Kept visible so nothing is silently dropped.
    excluded_assets: list[CadreVIAsset] = field(default_factory=list)
    current_year_deduction: Decimal = ZERO
    carryforward_in: Decimal = ZERO
    total_available: Decimal = ZERO
    deduction_used: Decimal = ZERO
    carryforward_out: Decimal = ZERO
    #: The art. 1:24 CSA decision behind the ordinary column: True/False when
    #: recorded, None when never assessed. None changes no figure but tells the
    #: 275U writer it is standing on an assumption.
    small_company: bool | None = None
    #: The pool lot by lot — what carried in, what this exercise
    #: absorbed, what EXPIRED here, what carries out.  ``expired`` is reported
    #: rather than silently subtracted: a lot running out of periods is a fact
    #: the exercise must state, not a stock that quietly got smaller.
    stock: CarryforwardStock | None = None

    @property
    def unresolved_assets(self) -> list[CadreVIAsset]:
        """Acquisitions whose art. 75, 3° verdict is still 'a_verifier'.

        They compute as claimed — nothing is silently dropped — but they are
        unfinished work: the Cadre VI page flags them and the 275U writer
        refuses to emit a return over them.
        """
        return [a for a in (*self.assets, *self.excluded_assets) if a.art75_verdict == "a_verifier"]

    def exclusion_reason(self, asset: CadreVIAsset) -> str:
        """Why this acquisition claims nothing — THREE different mechanisms.

        Each has its own caption: an exclusion the reader cannot attribute is an
        exclusion they cannot check.
        """
        if (asset.deduction_category or "") == "none":
            return M_(
                'category "none" — excluded from the scheme (art. 75 CIR92)',
                fr="catégorie « none » — exclue du régime (art. 75 CIR92)",
            )
        if asset.kept_fraction == ZERO:
            return M_(
                "art. 75, 3° — right of use ceded to a third party",
                fr="art. 75, 3° — droit d'usage cédé à un tiers",
            )
        if self.small_company is False:
            return M_(
                "ordinary column closed — not a small company (art. 201 §1 2°)",
                fr="colonne ordinaire fermée — société non petite (art. 201 §1 2°)",
            )
        return M_("no deduction", fr="aucune déduction")

    @property
    def art75_excluded_amount(self) -> Decimal:
        """Deduction given up to art. 75, 3°, across retained and excluded assets."""
        total = ZERO
        for a in (*self.assets, *self.excluded_assets):
            total += a.gross_deduction_amount - a.deduction_amount
        return total.quantize(_Q)


@dataclass(frozen=True)
class CadreVII:
    """Cadre VII — Pertes antérieures (prior losses)."""

    opening_losses: Decimal
    losses_consumed: Decimal
    remaining_losses: Decimal


@dataclass(frozen=True)
class CadreVIII:
    """Cadre VIII — Base imposable."""

    profit_of_period: Decimal
    dna_addback: Decimal
    investment_deduction: Decimal
    prior_losses_deducted: Decimal
    taxable_base: Decimal
    is_sme: bool
    tax_amount: Decimal
    # Art. 199–200 CIR92 déduction des libéralités (élément non imposable,
    # applied before the investment deduction and the loss carryforward).
    # Default zero keeps hand-built instances and no-record years unchanged.
    liberalites_deduction: Decimal = ZERO
    # Art. 198 §1 9° car-benefit share (1206): part of ``dna_addback``, carved
    # out before every deduction and added back to the base (1420 → 1460).
    car_benefit_dna: Decimal = ZERO
    # The change of the taxed reserve 1020 (write-downs on bonds, 529) over
    # the period: part of the taxable reserved profit (1080), so it joins the
    # result before every deduction. Zero without a 529 balance.
    taxed_write_downs_change: Decimal = ZERO


# Art. 159 CIR92 — the quarterly credit multipliers applied to the reference
# base rate, in VA1…VA4 order.  Their average is 2.25, which is exactly the
# multiplier the majoration itself carries: four equal, timely payments
# neutralise it to the cent, which is the whole design of the mechanism.
_VA_QUARTER_MULTIPLIERS = (Decimal("3.00"), Decimal("2.50"), Decimal("2.00"), Decimal("1.50"))
_VA_MAJORATION_MULTIPLIER = Decimal("2.25")

# Calendar-year deadlines, for display only — a non-calendar exercise shifts
# them (art. 218 §1 → art. 157: the 10th day of the 4th/7th/10th month and the
# 20th of the last month of the taxable period).
VA_QUARTER_DEADLINES = (
    M_("10 April", fr="10 avril"),
    M_("10 July", fr="10 juillet"),
    M_("10 October", fr="10 octobre"),
    M_("20 December", fr="20 décembre"),
)


@dataclass(frozen=True)
class AdvancePayments:
    """Cadre X — versements anticipés declared for one fiscal exercise.

    ``quarters`` holds VA1…VA4 in order.  ``unallocated`` is an amount
    declared as a bare total with no quarterly split: art. 159 CIR92 credits
    each quarter at a *different* rate, so an undated payment cannot be
    credited without inventing a date.  It is therefore carried separately,
    reported as a warning and credited at nothing — the conservative side.
    """

    quarters: tuple[Decimal, Decimal, Decimal, Decimal] = (ZERO, ZERO, ZERO, ZERO)
    unallocated: Decimal = ZERO

    @property
    def allocated_total(self) -> Decimal:
        """Sum of the four quarterly payments (the creditable part)."""
        return sum(self.quarters, ZERO).quantize(_Q)

    @property
    def total(self) -> Decimal:
        """Everything declared, creditable or not."""
        return (self.allocated_total + self.unallocated).quantize(_Q)


@dataclass(frozen=True)
class VaMajoration:
    """Art. 218 CIR92 — majoration for absent or insufficient advance payments.

    **A supplement to the tax, not a sanction.**  Unlike the art. 444
    accroissement komptine deliberately does not model (see :class:`FiscalTax`),
    this one sits in the tax-calculation title of the code, its rate is fixed
    and published *before* the income year, and it is computed by the filer
    from the filer's own figures.  It is as much komptine's to compute as the
    art. 215 reduced rate is.

    It is nonetheless **not part of** :attr:`FiscalTax.computed_total`, which
    is the art. 215–217 tax that Cadre VIII *declares*: the majoration is not
    a declared figure, carries no code on the 275.1, so
    folding it in there would misstate the declaration and the taxable base.

    The **accounts** are the other question, and they answer it the other way:
    the synthetic 670/450 carries
    :attr:`FiscalTax.total_with_majoration` — at the balance-sheet date every
    VA deadline has passed, so the charge is certain and determinable rather
    than contingent, and it is enrolled together with the tax.  That addition
    happens in ``reports.profit_and_loss``, where the accounts are formed,
    never here (see ``design/biztax.md``).

    ``base`` is the art. 215–217 tax the majoration bears on.  komptine's base
    deliberately excludes the Cadre IX cotisation distincte and ignores the
    Cadre XI imputable withholdings: both are manual, and guessing their
    interaction would be worse than declaring the perimeter.
    """

    year: int
    base: Decimal
    rate: Decimal | None
    exempt: bool
    exempt_basis: str
    gross: Decimal
    advance_payments: AdvancePayments
    va_credit: Decimal
    amount: Decimal
    warnings: tuple[str, ...] = ()

    @property
    def rate_pct(self) -> Decimal | None:
        """The rate as published (6.75, 9.00), rather than as a fraction."""
        return None if self.rate is None else (self.rate * 100).quantize(_Q)

    @property
    def quarter_rates(self) -> tuple[Decimal, ...]:
        """Per-quarter VA credit rates derived from the majoration rate.

        The reference base rate is ``rate / 2.25``; art. 159 credits VA1…VA4
        at 3 / 2.5 / 2 / 1.5 times it (9 / 7.5 / 6 / 4.5 % for a 6.75 %
        majoration, 12 / 10 / 8 / 6 % for a 9 % one).
        """
        if self.rate is None:
            return ()
        base_rate = self.rate / _VA_MAJORATION_MULTIPLIER
        return tuple(base_rate * mult for mult in _VA_QUARTER_MULTIPLIERS)

    @property
    def quarter_breakdown(self) -> tuple[tuple[int, str, Decimal, Decimal | None], ...]:
        """Per quarter: ``(1-4, deadline label, amount paid, credit rate %)``.

        Assembled here rather than zipped in a template so the presentation
        cannot drift from the rates the computation actually used.
        """
        rates = self.quarter_rates
        return tuple(
            (
                position,
                VA_QUARTER_DEADLINES[position - 1],
                self.quarters_paid[position - 1],
                (rates[position - 1] * 100).quantize(_Q) if rates else None,
            )
            for position in (1, 2, 3, 4)
        )

    @property
    def quarters_paid(self) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        return self.advance_payments.quarters

    def payment_to_neutralise(self, quarter: int) -> Decimal | None:
        """Payment in ``quarter`` (1–4) that would cancel the majoration.

        Rounded **up** to the cent, so the stated amount actually neutralises
        rather than leaving a rounding tail.  None when there is nothing to
        neutralise or no rate on file.  This is the planning question — "how
        much must go out before 10 October" — and it is why the model carries
        the per-quarter rates instead of the single headline rate.
        """
        if not 1 <= quarter <= 4:
            raise ValueError(f"quarter must be 1..4, got {quarter}")
        rates = self.quarter_rates
        if not rates or self.amount <= ZERO:
            return None
        return (self.amount / rates[quarter - 1]).quantize(_Q, rounding=ROUND_UP)


@dataclass(frozen=True)
class FiscalTax:
    """Read-time fiscal tax estimate for one fiscal exercise.

    This is the single source of the estimated income tax injected as the
    synthetic 670 P&L charge and the derived 450 liability: taxable base per
    the BizTax computation (pre-tax result + non-tax DNA + change of the taxed
    reserve 1020 − investment deduction − fiscal loss carryforward) at the
    SME/standard rates.

    **It is the tax, never a sanction.** An accroissement d'impôt (art. 444
    CIR92) is not modelled here at all: it is a penalty the administration
    applies when it enrols an assessment, there is no line for it in the
    declaration, and neither its existence nor its rate is the filer's to choose
    (AR/CIR92 art. 225–228 escalate 10/20/30 % by rank of infraction).
    Forecasting one into the provision would be an AER-shaped input by another
    name.  Its one effect that legitimately reaches the declaration is the
    art. 206/3 §1 deduction block, which is
    modelled explicitly (see ``loss_deduction_blocked``); the money side lives
    in the ``enrolled_tax`` register and reaches the accounts, if at all, as a
    write-off overlay.

    **It is computed from the company's books alone.** An avertissement-extrait de
    rôle never enters here, in either direction: an assessment
    established on a forfait base (art. 342 §4 CIR92) is evidence about the
    administration's *claim*, not about the obligation arising from the
    exercise's actual result.  Where a réclamation window has lapsed and the
    excess is definitively borne, that is recognised as a **booked write-off
    overlay** on top of this figure — never by rewriting it.  The AER data
    itself lives in the ``enrolled_tax`` register (see
    :func:`load_enrolled_tax`), which no report consumes.

    ``year`` is the calendar year the fiscal exercise ends in (assessment
    year = year + 1); ``exercise_years`` spans more than one calendar year
    for a long first exercise (``pnl_year_groups``).
    """

    year: int
    exercise_years: tuple[int, ...]
    pretax_result: Decimal
    non_tax_dna: Decimal
    investment_deduction: Decimal
    opening_fiscal_losses: Decimal
    losses_consumed: Decimal
    remaining_fiscal_losses: Decimal
    taxable_base: Decimal
    is_sme: bool
    computed_total: Decimal
    # Art. 206/3 §1 CIR92 (ex art. 207 al. 7) — deduction block, per-year
    # explicit flag (section "loss_deduction").  When set, the
    # exercise's own loss deduction is barred: ``taxable_base`` equals the
    # fiscal result, ``losses_consumed`` is ZERO and the opening pool carries
    # forward untouched.  Defaults false, so a company with no flagged year
    # computes exactly as before.
    loss_deduction_blocked: bool = False
    loss_block_basis: str | None = None
    loss_block_reference: str | None = None
    # Art. 207 al. 5-6 CIR92 — the limit on the deduction of prior losses above
    # EUR 1,000,000 of profit: the period's share (70 %, 40 % for a period started
    # in 2023), whether al. 6 lifted it (a small company's first four periods, read
    # only when the limit would bite), and the losses it kept for later years.
    loss_limit_rate: Decimal = Decimal("0.70")
    loss_limit_lifted: bool = False
    losses_held_back: Decimal = ZERO
    # Art. 218 CIR92 majoration for absent/insufficient versements anticipés
    # .  Deliberately OUTSIDE ``computed_total``: that field is
    # the art. 215–217 tax Cadre VIII DECLARES, and the majoration is declared
    # nowhere.  The ACCOUNTS do carry it —
    # ``reports.profit_and_loss`` provisions ``total_with_majoration`` into the
    # 670/450 — but that addition belongs to the accounts, not to the
    # declaration, so it happens there and not here.  None only when a caller
    # builds a ``FiscalTax`` by hand; ``compute_fiscal_tax`` always sets it.
    va_majoration: VaMajoration | None = None
    # Art. 199–200 CIR92 — déduction des libéralités (certified 281.71 gifts).
    # A gift booked to 6490/6491 is DNA at 0 % as a charge; the *deduction* is
    # a separate operation on the return, capped at 5 % of the fiscal result
    # and €500,000, and it exists only when the company holds the attest —
    # so it is a recorded per-exercise decision (section "liberalites") with a
    # mandatory basis naming the attest, never derived from the 6491 balance.
    # ``liberalites_amount`` is the certified total recorded;
    # ``liberalites_deduction`` is the slice the caps let through.  Defaults
    # zero, so a database with no record computes exactly as before.
    liberalites_amount: Decimal = ZERO
    liberalites_deduction: Decimal = ZERO
    liberalites_basis: str | None = None
    # Art. 198 §1 9° CIR92 — 17 % (40 % when the employer pays private fuel)
    # of the benefits in kind for private use of company cars: a DNA (BizTax
    # 1206) that art. 206/3 §1 places among the items on which NO deduction
    # may be made.  It is therefore NOT in ``non_tax_dna`` (the deductible
    # side of the result, 1427) but carried here, carved out before the
    # libéralités, the investment deduction and the losses, and added back to
    # ``taxable_base`` (1460 = 1450 + 1206) — taxed even in a loss year.  From
    # the recorded ``car_benefit`` sections of the exercise's member years;
    # zero when none, so a database with no record computes as before.
    car_benefit_dna: Decimal = ZERO
    # BizTax 1020 « Réductions de valeur imposables » at the start and the end
    # of the period: the write-downs on bonds and fixed-income securities
    # (contra 529), never exempt (art. 22 §1 1° AR/CIR92), so a TAXED
    # reserve.  Its change is part of the taxable reserved profit (1080) and
    # joins ``pretax_result + non_tax_dna`` before every deduction
    # (``komptine.write_downs.exercise_taxed_write_downs``).  Zero for an
    # exercise whose return was filed before the rule
    # (``write_downs.RULE_SINCE``) and without a 529 balance, so such a
    # database computes as before.
    taxed_write_downs_start: Decimal = ZERO
    taxed_write_downs_end: Decimal = ZERO

    @property
    def taxed_write_downs_change(self) -> Decimal:
        """The change of the taxed reserve 1020 over the period (end − start)."""
        return (self.taxed_write_downs_end - self.taxed_write_downs_start).quantize(_Q)

    @property
    def va_majoration_amount(self) -> Decimal:
        """The majoration due, or zero when none is computed."""
        return self.va_majoration.amount if self.va_majoration else ZERO

    @property
    def total_with_majoration(self) -> Decimal:
        """ISoc + art. 218 majoration — the cash the exercise actually owes.

        This IS what the 670/450 provision carries (``reports.profit_and_loss``
        sums it); ``computed_total`` alone is what the declaration states.  See
        :class:`VaMajoration` for why the two differ.
        """
        return (self.computed_total + self.va_majoration_amount).quantize(_Q)


@dataclass(frozen=True)
class SmeRemunerationCheck:
    """Result of the SME minimum director remuneration check (Art. 215 §3 CIR/92)."""

    director_remuneration: Decimal
    threshold: Decimal
    condition_met: bool
    shortfall: Decimal
    #: The art. 215 al. 3, 4° amount of the assessment year, before the taxable-result cap.
    minimum: Decimal
    #: False when the year's indexed amount is not known yet and an earlier year's stands in.
    minimum_confirmed: bool
    #: False in the first four taxable periods since the constitution: the 4° applies
    #: « à partir de la cinquième période imposable ». The figures above are still given.
    applies: bool = True
    #: The taxable period counted from the constitution, when the date is recorded and
    #: falls in the books; None otherwise, and the test then applies.
    period_index: int | None = None


@dataclass(frozen=True)
class TaxReturn:
    """Full computed tax return for a fiscal year."""

    year: int
    assessment_year: int
    cadre_i: CadreI
    cadre_iii: CadreIII
    cadre_vi: CadreVI
    cadre_vii: CadreVII
    cadre_viii: CadreVIII
    pnl_net_result: Decimal
    cross_check_ok: bool
    cross_check_detail: str
    sme_remuneration: SmeRemunerationCheck | None = None
    warnings: list[str] = field(default_factory=list)
    # The full fiscal detail behind Cadres VII/VIII — the same object the P&L
    # injects as the 670 provision.  The tax due IS ``cadre_viii.tax_amount``:
    # an accroissement d'impôt is a sanction the administration enrols, not a
    # figure the declaration carries, so the return has no "total incl.
    # accroissement" line to add on top of it.  The art. 218 majoration DOES
    # belong to the return's own arithmetic and hangs off ``fiscal_tax``
    # (``va_majoration`` / ``total_with_majoration``) as Cadre X's computed
    # consequence — it is a tax supplement, not a sanction.
    fiscal_tax: FiscalTax | None = None


# ---------------------------------------------------------------------------
# Cadre I — Situation de début
# ---------------------------------------------------------------------------


def _ouv_balance(conn: Connection, prefix: str) -> Decimal:
    """OUV (opening) balance for accounts matching prefix (equity convention)."""
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.credit', minus='jel.debit')}, 0) AS bal "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code LIKE ? AND je.journal_code = 'OUV'",
        (f"{prefix}%",),
    ).fetchone()
    return Decimal(str(row["bal"])).quantize(_Q)


def _first_fiscal_year(conn: Connection) -> int | None:
    """Earliest year with any journal entry (the OUV year), or None if empty."""
    row = conn.execute("SELECT MIN(entry_date) AS d FROM journal_entries").fetchone()
    return exercise_of(conn, row["d"]) if row["d"] is not None else None


def _results_equity_flow(pnl) -> Decimal:
    """What one income statement leaves in the results equity (13 + 14).

    Its result, less what its appropriation (classes 69/79, booked outside the
    result) sends out of 13/14 — to the apport (691) or to a debt (694–697) —
    plus what it brings in from the apport (791) or the partners (794). The
    allocations inside 13/14 (690, 692x, 693, 790, 792, 793) move nothing out:
    their counterpart is booked on 13x/14x, which Cadre I reads directly.
    """
    from komptine.accounts import APPROPRIATION_INFLOW_PREFIXES, APPROPRIATION_OUTFLOW_PREFIXES

    flow = pnl.net_result.quantize(_Q)
    for row in pnl.appropriation_rows:
        if row.account_code.startswith(APPROPRIATION_INFLOW_PREFIXES):
            flow += row.amount.quantize(_Q)
        elif row.account_code.startswith(APPROPRIATION_OUTFLOW_PREFIXES):
            flow -= row.amount.quantize(_Q)
    return flow


def _accumulated_pnl(
    conn: Connection,
    first_year: int | None,
    through_year: int,
    *,
    _cache: dict | None = None,
) -> Decimal:
    """Sum of each fiscal year's standalone after-tax result, from the first
    fiscal year through ``through_year`` inclusive — with what its booked
    appropriation took out of (or brought into) 13/14 (:func:`_results_equity_flow`).

    Retained earnings accumulate one year at a time, so this sums the *per-year*
    P&L rather than running a single multi-year ``profit_and_loss`` call. The
    latter is non-additive because the injected corporate-tax provision (670) is
    computed on the cumulative result, which would wrongly grant multi-year loss
    carryback. Returns ZERO when there is no prior history.
    """
    from komptine.reports import profit_and_loss

    if first_year is None:
        return ZERO
    total = ZERO
    closing = load_closing(conn)
    for y in range(first_year, through_year + 1):
        # Quantize each year's result (the books are kept to the cent), so the
        # year-over-year increment equals ``result_of_period`` exactly and the
        # Cadre I lines reconcile to the penny.
        total += _results_equity_flow(profit_and_loss(conn, *closing.bounds(y), _cache=_cache))
    return total


def _booked_balance(conn: Connection, prefix: str, through_date: str) -> Decimal:
    """Equity-convention booked balance for accounts matching prefix as of
    ``through_date``: the OUV opening (always) plus non-OUV movements dated on
    or before ``through_date``.

    The OUV entry is dated on the first day of the opening year, but it
    represents the *opening* position — so it belongs to the opening balance of
    that first year rather than counting as a movement within it.
    """
    movement_row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.credit', minus='jel.debit')}, 0) AS bal "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code LIKE ? AND je.journal_code != 'OUV' "
        "AND je.entry_date <= ?",
        (f"{prefix}%", through_date),
    ).fetchone()
    movement = Decimal(str(movement_row["bal"])).quantize(_Q)
    return (_ouv_balance(conn, prefix) + movement).quantize(_Q)


def compute_cadre_i(conn: Connection, year: int, *, _cache: dict | None = None) -> CadreI:
    """Compute Cadre I — Situation de début.

    Reserves (13xx) are read straight from booked balances. The result of the
    period and the carried-forward result (14) are derived **at read time** from
    the P&L: komptine keeps class 6/7 open perpetually and never books an
    "affectation du résultat", so accounts 13xx/14 would otherwise never reflect
    the year's result and Cadre I could never tie to the income statement.

    The accumulated P&L is conserved across the 13/14 results-equity accounts
    (a euro of profit either stays in 14 or is moved to a reserve), so:

        total results-equity = OUV opening (13+14) + accumulated P&L
        carried-forward      = total results-equity − booked reserves (13)

    When the appropriation IS booked on classes 69/79, it is outside the result
    (``accounts.APPROPRIATION_PREFIXES``): a dotation to the reserves reaches
    13 through its booked counterpart, and only what leaves or enters 13/14 —
    the apport (691/791), a dividend or tantième (694–697), a partners'
    intervention (794) — is added to the accumulated P&L
    (:func:`_results_equity_flow`).

    **Exercise-aware**: when ``year`` ends a long first exercise
    (``pnl_year_groups`` — e.g. 2018–2019), the cadre spans the whole exercise.
    The result of the period is the exercise net (the sum of the member years'
    standalone P&Ls) and the start boundary sits before the exercise's FIRST
    year, so the cadre ties to the exercise income statement rather than the
    end calendar year's alone. For a normal year the exercise is ``(year,)``
    and this reduces to the single-year computation exactly.

    See ``design/biztax.md`` ("Cadre I is derived from the P&L, not posted"
    and "Cadre views span the whole merged exercise").
    """
    from komptine.reports import profit_and_loss

    exercise = exercise_for_year(conn, year)
    exercise_start, exercise_end = exercise[0], exercise[-1]

    closing = load_closing(conn)
    to_date = closing.end(exercise_end)
    prior_end = closing.end(exercise_start - 1)

    # OUV-only opening of the results-equity accounts.
    ouv_results = (_ouv_balance(conn, "13") + _ouv_balance(conn, "14")).quantize(_Q)

    # Reserves are read directly from the books (booked through each date).
    reserves_start = _booked_balance(conn, "13", prior_end)
    reserves_end = _booked_balance(conn, "13", to_date)
    reserves_movement = (reserves_end - reserves_start).quantize(_Q)

    # Result of the period = the exercise net result: the sum of each member
    # year's standalone P&L (a single term for a normal year). Summing per year
    # — rather than one multi-year ``profit_and_loss`` call — matches the
    # ``_accumulated_pnl`` replay the carried-forward chain relies on: the 670
    # provision lands on the exercise END year, so the member-year sum counts it
    # exactly once and the year-over-year carried-forward increment still ties.
    result_of_period = ZERO
    period_flow = ZERO  # the result, with what its appropriation moved out of 13/14
    for y in exercise:
        pnl_y = profit_and_loss(conn, *closing.bounds(y), _cache=_cache)
        result_of_period += pnl_y.net_result.quantize(_Q)
        period_flow += _results_equity_flow(pnl_y)
    result_of_period = result_of_period.quantize(_Q)

    # Accumulated after-tax result through each boundary (class 6/7 stay open
    # perpetually; retained earnings accumulate one year at a time). The start
    # boundary is BEFORE the exercise's first year, so the merged exercise's
    # stub-year result belongs to the period movement, not the opening. The
    # closing accumulation is the opening plus the exercise result (and what
    # its booked appropriation moved out of 13/14) — so with no 69/79 posting
    # the increment equals ``result_of_period`` exactly and the lines tie.
    first_year = _first_fiscal_year(conn)
    pnl_through_start = _accumulated_pnl(conn, first_year, exercise_start - 1, _cache=_cache)
    pnl_through_end = (pnl_through_start + period_flow).quantize(_Q)

    carried_forward_start = (ouv_results + pnl_through_start - reserves_start).quantize(_Q)
    carried_forward_end = (ouv_results + pnl_through_end - reserves_end).quantize(_Q)
    carried_forward_movement = (carried_forward_end - carried_forward_start).quantize(_Q)

    return CadreI(
        reserves_end=reserves_end,
        reserves_start=reserves_start,
        reserves_movement=reserves_movement,
        carried_forward_end=carried_forward_end,
        carried_forward_start=carried_forward_start,
        carried_forward_movement=carried_forward_movement,
        result_of_period=result_of_period,
    )


# ---------------------------------------------------------------------------
# Cadre III — DNA
# ---------------------------------------------------------------------------


def compute_cadre_iii(conn: Connection, year: int, *, _cache: dict | None = None) -> CadreIII:
    """Compute Cadre III — Dépenses non admises.

    dna_report() includes the synthetic 670 (ISoc provision), so
    total_dna is simply the total non-deductible amount from the DNA report.

    **Exercise-aware**: when ``year`` ends a long first exercise
    (``pnl_year_groups``), the DNA is aggregated over every member year — the
    stub year's own non-deductible spending would otherwise be dropped. The 670
    provision lands on the exercise END year only, so summing the member years
    counts it exactly once. For a normal year the exercise is ``(year,)`` and
    the result is byte-identical to the single-year DNA report.
    """
    from komptine.reports import dna_report

    # Aggregate DNA per account across the exercise's member years, preserving
    # first-seen row order (identical to ``dna_report`` order for a single year).
    # A car's depreciation row shares its dotation account with every other
    # asset, so rows are keyed by (account, vehicle, asset), not account alone;
    # a row with a code of its own (1217) by that code too.
    aggregated: dict[tuple[str, str | None, int | None, str | None], CadreIIIRow] = {}
    total_dna = ZERO
    tax_provision_dna = ZERO
    share_items: list = []
    exercise = exercise_for_year(conn, year)
    for y in exercise:
        dna = dna_report(conn, y, _cache=_cache)
        total_dna += dna.total_non_deductible
        share_items.extend(dna.share_items)
        for r in dna.rows:
            key = (r.account_code, r.vehicle_id, r.asset_id, r.biztax_code)
            existing = aggregated.get(key)
            if existing is None:
                aggregated[key] = CadreIIIRow(
                    account_code=r.account_code,
                    account_label=r.account_label,
                    expense_amount=r.expense_amount,
                    non_deductible_amount=r.non_deductible_amount,
                    vehicle_id=r.vehicle_id,
                    biztax_code=r.biztax_code,
                )
            else:
                aggregated[key] = CadreIIIRow(
                    account_code=existing.account_code,
                    account_label=existing.account_label,
                    expense_amount=existing.expense_amount + r.expense_amount,
                    non_deductible_amount=existing.non_deductible_amount + r.non_deductible_amount,
                    vehicle_id=existing.vehicle_id,
                    biztax_code=existing.biztax_code,
                )
            if r.account_code == "670":
                tax_provision_dna += r.non_deductible_amount

    rows = [r for r in aggregated.values() if r.non_deductible_amount != ZERO]

    # The art. 198 §1 9° car-benefit share (1206) is a return-level DNA, not
    # an account: it joins the add-back total and gets a row of its own.
    car_benefit_dna = exercise_car_benefit_dna(conn, exercise, load_closing(conn).end(year))
    if car_benefit_dna != ZERO:
        atn = sum(
            (rec.atn_amount for y in exercise if (rec := load_car_benefit(conn, y)) is not None),
            ZERO,
        )
        rows.append(
            CadreIIIRow(
                account_code="",
                account_label=M_(
                    "Share of the company-car benefit in kind (art. 198 §1 9° CIR92)"
                    " — non-deductible, taxed even in a loss year",
                    fr="Quotité de l'avantage de toute nature voiture "
                    "(art. 198 §1 9° CIR92) — non déductible, taxée même en perte",
                ),
                expense_amount=atn,
                non_deductible_amount=car_benefit_dna,
                biztax_code="1206",
            )
        )
        total_dna += car_benefit_dna

    return CadreIII(
        total_dna=total_dna,
        tax_provision_dna=tax_provision_dna,
        rows=rows,
        car_benefit_dna=car_benefit_dna,
        share_items=tuple(share_items),
    )


# ---------------------------------------------------------------------------
# Cadre VI — Déduction pour investissement
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Investment-deduction rates — art. 69 / 201 CIR92, keyed by INCOME year
# ---------------------------------------------------------------------------
#
# The 275U declares two distinct tracks, in different columns:
#
# * the ORDINARY deduction on new assets of a *petite société* (art. 1:24 CSA):
#   a flat 8 %, temporarily raised to 25 % for assets acquired between
#   12.03.2020 and 31.12.2022 (the "Corona" boost — small companies and natural
#   persons only, never the enhanced categories), and replaced by a 10 % base
#   deduction for assets acquired from 01.01.2025 (loi du 12.05.2024);
# * the ENHANCED deductions (économiseurs d'énergie, brevets, actifs
#   numériques), whose percentages are **indexed per assessment year** — which
#   is why they move 13,5 → 20,5 → 15,5 over the 2022/2023/2024 income years
#   while the flat 8 % does not move at all.
#
# The two are alternatives, not a hierarchy: an energy-saving asset that also
# qualifies as an ordinary investment may be declared in either column. So the
# resolver takes the **more favourable rate actually available** — which is why
# the energy attestation changes nothing in 2021-2022 (25 % ordinary already
# beat 13,5 % energy) and everything from 2023 on.
#
# Sources: the official relevé 275 U prints the percentage of each column for
# its assessment year; loi du 15.07.2020 and loi du 02.04.2021 for the 25 %
# window; loi du 12.05.2024 for the regime from 01.01.2025. The definitive
# per-exercise check costs nothing — the 275U tab of Biztax prints the rate.
#
# An income year absent from these tables **raises**: the previous
# ``_DEFAULT_RATES`` fallback silently attached a plausible-looking percentage
# to a year nobody had checked, and that percentage goes on a filed form.

#: The day the following rules took effect here: the investment-deduction rates of a
#: company that is not small (from the 2025 regime), the share of the loss limit by
#: period and its exception for a small company's first four periods (art. 207 al. 5-6).
#: An exercise whose ISoc return was filed before it (``annual_filings.biztax_filed_at``)
#: was filed without them and keeps its figures; one filed from that day, or not filed,
#: gets them.
FISCAL_RULES_SINCE = "2026-12-24"


def fiscal_rules_apply(conn: Connection, year: int) -> bool:
    """Whether the rules of :data:`FISCAL_RULES_SINCE` reach the exercise of ``year``."""
    from komptine.year_close import biztax_filed_calendar_years

    return year not in biztax_filed_calendar_years(conn, filed_before=FISCAL_RULES_SINCE)


#: Acquisition-date window of the temporary boost of the ordinary deduction.
CORONA_BOOST_FROM = "2020-03-12"
CORONA_BOOST_UNTIL = "2022-12-31"
CORONA_BOOST_RATE = Decimal("25")

#: Ordinary deduction (275U column "immobilisations neuves ... directement
#: liées à l'activité économique réellement exercée"), by income year, BEFORE
#: the Corona override.
ORDINARY_DEDUCTION_RATES: dict[int, Decimal] = {
    2020: Decimal("8"),
    2021: Decimal("8"),
    2022: Decimal("8"),
    2023: Decimal("8"),
    2024: Decimal("8"),
    # Régime from 01.01.2025: "déduction de base" for small companies.
    2025: Decimal("10"),
    2026: Decimal("10"),
}

#: Enhanced deductions, by income year and category. Indexed annually.
ENHANCED_DEDUCTION_RATES: dict[int, dict[str, Decimal]] = {
    2020: {"energy": Decimal("13.5"), "patent": Decimal("13.5"), "digital": Decimal("13.5")},
    2021: {"energy": Decimal("13.5"), "patent": Decimal("13.5"), "digital": Decimal("13.5")},
    2022: {"energy": Decimal("13.5"), "patent": Decimal("13.5"), "digital": Decimal("13.5")},
    2023: {"energy": Decimal("20.5"), "patent": Decimal("20.5"), "digital": Decimal("20.5")},
    2024: {"energy": Decimal("15.5"), "patent": Decimal("15.5"), "digital": Decimal("15.5")},
    # Régime from 01.01.2025: the enhanced tracks become the déduction
    # thématique (40 % for a small company, on an asset appearing on the royal
    # decree's list, against an attestation: gated below) and the déduction
    # technologique (13,5 %; a patent needs no attestation). The 20 % of a
    # digital asset is the small company's basic deduction, raised.
    2025: {"energy": Decimal("40"), "patent": Decimal("13.5"), "digital": Decimal("20")},
    2026: {"energy": Decimal("40"), "patent": Decimal("13.5"), "digital": Decimal("20")},
}

#: The same, for a company that is NOT small (art. 201 CIR92), from the regime of
#: 01.01.2025. No basic deduction, so no digital rate either (loi du 18.12.2025, art. 32:
#: the 20 % is for a small company's digital assets). Thematic deduction 30 % up to
#: assessment year 2026 and 40 % from 2027, when the same law repeals the 30 % rule.
#: Technology deduction as for everyone. A year absent here keeps the table above.
ENHANCED_DEDUCTION_RATES_NOT_SMALL: dict[int, dict[str, Decimal]] = {
    2025: {"energy": Decimal("30"), "patent": Decimal("13.5")},
    2026: {"energy": Decimal("40"), "patent": Decimal("13.5")},
}

#: Categories whose enhanced rate is available only against a REGIONAL
#: attestation, to be requested within three months of the close of the
#: exercise of acquisition (art. 69 CIR92; for assets acquired 01.01.2025 →
#: 30.06.2026 a derogatory delay ran, capped at 30.06.2026). Without it the
#: asset is **not excluded** — it falls back to the ordinary column.
#: ``patent`` and ``digital`` require no such attestation (a patent's contract and the
#: proof that it was never used in Belgium are kept, art. 47bis AR/CIR92). The
#: environment-friendly R&D of the technology deduction would need one, and has no
#: category here.
ATTESTATION_REQUIRED = frozenset({"energy"})


def _rates_for_year(table: dict, year: int, what: str) -> object:
    try:
        return table[year]
    except KeyError:
        raise ValueError(
            f"no {what} investment-deduction rate recorded for income year {year} — "
            f"add it to biztax with its source (the 275U of the assessment year prints it) "
            f"rather than deducting at a guessed percentage"
        ) from None


def _ordinary_rate(year: int, acquisition_date: str) -> Decimal:
    """Rate of the ordinary 275U column for an asset acquired on that date."""
    base = _rates_for_year(ORDINARY_DEDUCTION_RATES, year, "ordinary")
    if CORONA_BOOST_FROM <= acquisition_date <= CORONA_BOOST_UNTIL:
        return CORONA_BOOST_RATE
    return base


def _enhanced_rate(year: int, category: str, small_company: bool | None = None) -> Decimal | None:
    """Rate of the enhanced column for ``category``, or None when there is none.

    A company recorded as not small reads its own table from the 2025 regime on.
    """
    year_rates = _rates_for_year(ENHANCED_DEDUCTION_RATES, year, "enhanced")
    if small_company is False and year in ENHANCED_DEDUCTION_RATES_NOT_SMALL:
        year_rates = ENHANCED_DEDUCTION_RATES_NOT_SMALL[year]
    return year_rates.get(category)


def deduction_rate_year(closing: Closing, year: int, acquisition_date: str) -> int:
    """The income year whose rates an asset of the exercise closing in ``year`` takes.

    The tables are keyed by the income year of a calendar exercise, one before its
    assessment year. An exercise closing on another date reads the row of ITS assessment
    year; the regime of 01.01.2025 goes by acquisition date (:func:`acquired_under_reform`),
    so in the exercise straddling that day the later acquisitions take the 2025 row.
    """
    income_year = closing.assessment_year(year) - 1
    if acquired_under_reform(acquisition_date):
        return max(income_year, int(DPI_REFORM_FROM[:4]))
    return income_year


def resolve_deduction_rate(
    year: int,
    category: str,
    *,
    acquisition_date: str,
    attestation: str | None = None,
    small_company: bool | None = None,
    size_rates: bool = True,
) -> tuple[Decimal, str]:
    """``(rate, 275U column)`` for one asset.

    Takes the better of the ordinary column and the asset's enhanced column,
    counting each only when it is actually available:

    * the **ordinary** column is reserved to a *petite société* at art. 1:24
      CSA (art. 201 §1 1°; § 1 2° sets 0 % for any other company), so an
      explicit ``small_company=False`` closes it — and with it, from 2025, the
      digital rate, which is that column raised; the thematic rate of such a
      company is its own (:data:`ENHANCED_DEDUCTION_RATES_NOT_SMALL`);
    * an **enhanced** column gated on a regional attestation is closed when the
      register holds none.

    ``small_company=None`` means never assessed and keeps the column open —
    no figure moves — while the 275U writer refuses to emit over the
    assumption.

    ``size_rates=False`` reads the enhanced column as it was read before the rates of
    a company that is not small were told apart: a return filed before
    :data:`FISCAL_RULES_SINCE` keeps the figures it was filed with.

    Returns the column so the 275U can declare the asset where the rate came
    from; ``deduction_category`` keeps describing what the asset *is*.
    """
    ordinary = ZERO if small_company is False else _ordinary_rate(year, acquisition_date)
    enhanced = _enhanced_rate(year, category, small_company if size_rates else None)
    if enhanced is None:
        return ordinary, "ordinaire"
    if category in ATTESTATION_REQUIRED and not (attestation or "").strip():
        return ordinary, "ordinaire"
    if enhanced > ordinary:
        return enhanced, category
    return ordinary, "ordinaire"


#: Regimes an investment-deduction lot can be generated under.  Expiry is a
#: property of the pair (regime, acquisition date) — the same pair komptine
#: already uses to resolve the RATE (``CORONA_BOOST_FROM``/``UNTIL`` key on the
#: acquisition date precisely because a long first exercise can straddle it),
#: so one rule serves both rather than two that can drift apart.
#:
#: * ``ordinary`` acquired **before 01.01.2025** — the small company's
#:   ordinary column carries the **former art. 201 §1 al. 3** restriction:
#:   report to the following period only.  The EI 2026 explanations to the 275U
#:   say it in terms (« ne peut faire l'objet que d'un report à la période
#:   imposable suivante », and of code 8324: « la partie de ce montant non
#:   utilisée lors de la présente période imposable ne peut plus être
#:   reportée »).  Al. 3 was abrogated by art. 32, 5° of the loi du 18.12.2025,
#:   so an ordinary lot acquired from 01.01.2025 (the 10 % *déduction de base*)
#:   is unlimited.  (art. 72's « suivantes », with no term, applies to the
#:   enhanced column only.)
#: * ``enhanced`` — **art. 72 CIR92**: « reportée successivement sur les
#:   bénéfices ou profits des périodes imposables *suivantes* » — plural, no
#:   term.  Unlimited in time.  Al. 2 caps the amount deductible per period
#:   (see ``ART72_PERIOD_CAP_NOTE``) for immobilisations acquired before
#:   01.01.2025, never the number of periods.
#: * ``corona`` — the 25 % boost carries the **art. 201 §1 al. 5** restriction:
#:   report to the following period only, extended to the TWO following periods
#:   for immobilisations acquired 01.01.2019 → 31.12.2021.
#: * ``digital20`` — the old 20 % numérique rate carried the same al. 5
#:   restriction.  ⚠️ **Al. 5 is ABROGATED for immobilisations acquired from
#:   01.01.2025** (art. 13 + 21 al. 2, L 12.05.2024, M.B. 29.05.2024), and the
#:   20 % of the new regime is the 10 % base « majoré de 10 points … en ce qui
#:   concerne les immobilisations numériques » — a different thing wearing the
#:   same percentage.  A 2025 lot at 20 % must NOT expire; a 2018 one must.
AL5_ABROGATED_FROM = "2025-01-01"
#: First acquisition date of the reformed regime (loi du 12.05.2024): from here
#: the 275U declares on its own codes (8315, 8350-8352, 8381-8382) and the
#: former art. 201 §1 al. 3 one-period limit does not apply.
DPI_REFORM_FROM = "2025-01-01"


def acquired_under_reform(acquisition_date: str) -> bool:
    """True for an immobilisation acquired under the regime of 01.01.2025."""
    return acquisition_date >= DPI_REFORM_FROM


AL5_EXTENSION_FROM = "2019-01-01"
AL5_EXTENSION_UNTIL = "2021-12-31"

#: Art. 72 al. 2 caps the *amount* of carried deduction usable per period
#: (1.245.950 EUR indexed for ex. imp. 2026, or 25 % of the stock once it
#: exceeds 4.983.810 EUR).  Deliberately **not modelled**: the indexed figure
#: differs per assessment year.  ``carryforward_stock`` raises rather than silently
#: over-deducting if a stock ever approaches it — an unmodelled cap must fail
#: loud, not be absent.
ART72_PERIOD_CAP_FLOOR = Decimal("1000000")
ART72_PERIOD_CAP_NOTE = (
    "art. 72 al. 2 CIR92 caps the carried deduction per period "
    "(1.245.950 EUR indexed, or 25 % of a stock above 4.983.810 EUR); "
    "{name} does not model the cap — add it before deducting at this scale"
)


@dataclass(frozen=True)
class StockLot:
    """One tranche of unused investment deduction, as it was generated.

    A lot carries the figure it was created with and is never reverse-derived
    from a rounded total: an amount recomputed from a rounded carry drifts a
    cent at a time and nothing complains (a ``kept_fraction`` recomputed from a
    rounded figure drifts the same way).
    """

    origin_year: int
    #: 275U column the deduction was generated in — ``CadreVIAsset.column``
    #: vocabulary ("ordinaire", "digital", "patent", "energy").  This is the
    #: declaration axis; it does NOT decide expiry.
    column: str
    #: Which statutory regime generated it: ordinary | enhanced | corona |
    #: digital20.  With the acquisition date, this decides expiry.
    regime: str
    amount: Decimal
    #: Last exercise the lot may still be deducted in; None = no time limit.
    expires_after: int | None
    #: Acquired from 01.01.2025 (:func:`acquired_under_reform`): the 275U
    #: declares these lots on their own codes, apart from the older ones.
    reformed: bool = False


@dataclass(frozen=True)
class CarryforwardStock:
    """The investment-deduction pool of one exercise, lot by lot."""

    year: int
    #: Opening stock, AFTER expiry has been applied.
    lots_in: tuple[StockLot, ...] = ()
    #: What this exercise actually absorbed.
    consumed: tuple[StockLot, ...] = ()
    #: What ran out of periods HERE.  Reported, never silently subtracted —
    #: an expiry is a fact that belongs on the page and in the audit trail.
    expired: tuple[StockLot, ...] = ()
    #: Closing stock carried into the next exercise.
    lots_out: tuple[StockLot, ...] = ()

    @property
    def opening_total(self) -> Decimal:
        return sum((lot.amount for lot in self.lots_in), ZERO).quantize(_Q)

    @property
    def expired_total(self) -> Decimal:
        return sum((lot.amount for lot in self.expired), ZERO).quantize(_Q)


def lot_regime(rate: Decimal, column: str, acquisition_date: str) -> str:
    """Which statutory regime produced this deduction.

    Derived from the rate and the acquisition date rather than stored, so it
    cannot disagree with the rate resolver that produced them.
    """
    if column == "ordinaire":
        if (
            CORONA_BOOST_FROM <= acquisition_date <= CORONA_BOOST_UNTIL
            and rate == CORONA_BOOST_RATE
        ):
            return "corona"
        return "ordinary"
    if column == "digital" and rate == Decimal("20"):
        return "digital20"
    return "enhanced"


def lot_expiry(regime: str, origin_year: int, acquisition_date: str) -> int | None:
    """Last exercise a lot may be deducted in, or None when unlimited.

    See the regime notes above: expiry is a property of (regime, acquisition
    date), never of the 275U column.
    """
    if regime == "corona":
        if AL5_EXTENSION_FROM <= acquisition_date <= AL5_EXTENSION_UNTIL:
            return origin_year + 2
        return origin_year + 1
    if regime == "ordinary":
        # Former art. 201 §1 al. 3, abrogated for acquisitions from 01.01.2025.
        if acquired_under_reform(acquisition_date):
            return None
        return origin_year + 1
    if regime == "digital20":
        # Art. 201 §1 al. 5 abrogated for acquisitions from 01.01.2025.
        if acquisition_date >= AL5_ABROGATED_FROM:
            return None
        return origin_year + 1
    return None


def cadre_vi_budget(
    conn: Connection,
    year: int,
    *,
    _cache: dict | None = None,
) -> Decimal:
    """Profit the investment deduction of ``year`` may be operated against.

    **This function may consume only PRE-TAX inputs** — ``_pretax_pnl`` never
    ``profit_and_loss``, ``dna_report(include_tax_provision=False)`` never the
    provision, and the recorded decisions, all of which are independent of
    Cadre VI.  That is what lets :func:`carryforward_stock` recurse over prior
    exercises without ever re-entering :func:`compute_fiscal_tax`, so the two
    cannot deadlock or replay each other exponentially.  It is the same
    chicken-and-egg discipline of the provision, applied to
    the carryforward chain (see ``design/biztax.md``).

    Shared with :func:`compute_fiscal_tax` rather than duplicated: if the two
    computed the budget separately they would drift, and the chain would carry
    stock the engine had already deducted.
    """
    from komptine.reports import _pretax_pnl, dna_report
    from komptine.write_downs import exercise_taxed_write_downs

    if _cache is None:
        _cache = {}
    key = ("cvi_budget", year)
    if key in _cache:
        return _cache[key]

    exercises = _exercises_ending(conn, year)
    exercise_years = exercises[-1]
    closing = load_closing(conn)
    end_date = closing.end(year)

    # Art. 206/3 §1: on a sterilised portion NO deduction of
    # art. 199 to 206 may be operated — the investment deduction included.
    # A blocked exercise therefore has a budget of zero, and the lots roll
    # forward until their own clock runs out.
    block = load_loss_deduction_block(conn, year)
    if block is not None and block.blocked:
        _cache[key] = ZERO
        return ZERO

    pretax = ZERO
    non_tax_dna = ZERO
    for y in exercise_years:
        y_start = closing.start(y)
        if y_start > end_date:
            continue
        y_end = min(closing.end(y), end_date)
        pretax += _pretax_pnl(conn, y_start, y_end, _cache=_cache).result_before_tax
        non_tax_dna += dna_report(
            conn, y, to_date=y_end, include_tax_provision=False, _cache=_cache
        ).total_non_deductible
    # The change of the taxed reserve 1020 belongs to the result the
    # deductions work on, exactly as in ``compute_fiscal_tax``.
    taxed_start, taxed_end = exercise_taxed_write_downs(
        conn, year, exercise_years, end_date, _cache=_cache
    )
    profit_plus_dna = (pretax + non_tax_dna + taxed_end - taxed_start).quantize(_Q)

    liberalites = load_liberalites(conn, year)
    liberalites_deduction = ZERO
    if liberalites is not None and profit_plus_dna > ZERO:
        liberalites_deduction = min(
            liberalites.amount,
            (profit_plus_dna * LIBERALITES_RATE_CAP).quantize(_Q),
            LIBERALITES_ABS_CAP,
        )
    budget = max(ZERO, (profit_plus_dna - liberalites_deduction).quantize(_Q))
    _cache[key] = budget
    return budget


def _new_lots(assets: list, year: int) -> tuple[StockLot, ...]:
    """This exercise's own deduction, grouped into lots.

    One lot per (column, regime, expiry, reform side): assets sharing all four
    are indistinguishable for both the 275U and the expiry clock, and the
    amounts are the ones the assets actually generated — never a share of a
    rounded total.  The reform side is part of the key because a long or
    non-calendar exercise can straddle 01.01.2025, and the 275U declares the
    two sides on different codes.
    """
    buckets: dict[tuple[str, str, int | None, bool], Decimal] = {}
    for a in assets:
        if a.deduction_amount <= ZERO:
            continue
        regime = lot_regime(a.deduction_rate, a.column, a.acquisition_date)
        key = (
            a.column,
            regime,
            lot_expiry(regime, year, a.acquisition_date),
            acquired_under_reform(a.acquisition_date),
        )
        buckets[key] = buckets.get(key, ZERO) + a.deduction_amount
    return tuple(
        StockLot(
            origin_year=year,
            column=col,
            regime=reg,
            amount=amt.quantize(_Q),
            expires_after=exp,
            reformed=reformed,
        )
        for (col, reg, exp, reformed), amt in sorted(
            buckets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][3])
        )
    )


def _consume_lots(
    lots: tuple[StockLot, ...], budget: Decimal
) -> tuple[tuple[StockLot, ...], tuple[StockLot, ...]]:
    """Absorb ``budget`` from ``lots``, EXPIRING-FIRST.

    Which lot an exercise ate decides next year's 8324 vs 8322, so the order is
    not cosmetic.  Expiring-first is both the taxpayer-favourable order and the
    only one that does not destroy value silently.  Returns (consumed, left).
    """
    order = sorted(
        lots,
        key=lambda lot: (
            lot.expires_after if lot.expires_after is not None else 9999,
            lot.origin_year,
        ),
    )
    consumed: list[StockLot] = []
    left: list[StockLot] = []
    remaining = budget
    for lot in order:
        if remaining <= ZERO:
            left.append(lot)
            continue
        take = min(lot.amount, remaining)
        if take > ZERO:
            consumed.append(replace(lot, amount=take.quantize(_Q)))
            remaining = (remaining - take).quantize(_Q)
        rest = (lot.amount - take).quantize(_Q)
        if rest > ZERO:
            left.append(replace(lot, amount=rest))
    return tuple(consumed), tuple(left)


def _assert_stock_conserved(
    year: int, available: tuple, carried: tuple, consumed_total: Decimal | None = None
) -> None:
    """Nothing appears or vanishes between available and (consumed + carried).

    The chain carries figures forward; it never reverse-derives them from a
    rounded total.  An amount recomputed from a rounded carry drifts a cent at
    a time and nothing complains — so assert the identity instead of trusting
    it (a ``kept_fraction`` recomputed from a rounded figure drifts the same way).
    """
    avail = sum((lot.amount for lot in available), ZERO).quantize(_Q)
    left = sum((lot.amount for lot in carried), ZERO).quantize(_Q)
    used = consumed_total if consumed_total is not None else (avail - left).quantize(_Q)
    if (used + left).quantize(_Q) != avail:
        raise AssertionError(
            f"carryforward stock {year}: consumed {used} + carried {left} != available {avail}"
        )
    if avail > ART72_PERIOD_CAP_FLOOR:
        raise ValueError(
            f"investment-deduction stock of {avail} in {year} approaches the "
            f"unmodelled per-period cap — {ART72_PERIOD_CAP_NOTE.format(name=display_name())}"
        )


def carryforward_stock(
    conn: Connection,
    year: int,
    *,
    _cache: dict | None = None,
) -> CarryforwardStock:
    """The investment-deduction pool of ``year``, derived lot by lot.

    A hand-entered ``VI_carryforward`` row would never be recomputed, so any
    change to how the deduction is formed would leave the chain stale and
    silently lose (or invent) stock: the
    art. 206/3 §1 barring orphans a carried stock, and a change of sourced rates
    moves several exercises' own deduction under rows derived from the old ones.

    The stored row survives as the **opening anchor of the first exercise**
    only (the ``opening_losses`` pattern — a recursion needs a starting
    point); every later year is derived from the prior exercise's
    ``lots_out``.
    """
    if _cache is None:
        _cache = {}
    key = ("cf_stock", year)
    if key in _cache:
        return _cache[key]

    # A ledger with no booked exercise yet (a bare test schema, a fresh
    # instance) has no chain to derive from: fall back to the anchor.
    try:
        exercise = exercise_for_year(conn, year)
        first_year = _first_exercise_end_year(conn)
    except Exception:
        exercise, first_year = (year,), None

    if first_year is None or year <= first_year:
        # Anchor: the stored row, carried as a single undated ordinary lot.
        # It predates the register, so its origin and regime are unknown — it
        # is treated as unlimited rather than expired, which cannot destroy
        # value it may not have had.
        cf_data = load_biztax_filing_data(conn, year, "VI_carryforward")
        anchor = ZERO
        if cf_data and cf_data.get("carryforward_amount"):
            anchor = Decimal(str(cf_data["carryforward_amount"])).quantize(_Q)
        lots_in = (
            (
                StockLot(
                    origin_year=year - 1,
                    column="ordinaire",
                    regime="ordinary",
                    amount=anchor,
                    expires_after=None,
                    reformed=False,
                ),
            )
            if anchor > ZERO
            else ()
        )
        expired: tuple[StockLot, ...] = ()
    else:
        prior_year = exercise_for_year(conn, exercise[0] - 1)[-1]
        prior = carryforward_stock(conn, prior_year, _cache=_cache)
        # Close the prior exercise: its own acquisitions join its opening
        # stock, and it absorbs what its profit allowed.  The budget comes
        # from ``cadre_vi_budget`` — pre-tax only — so this recursion never
        # re-enters ``compute_fiscal_tax``.
        prior_available = prior.lots_in + _new_lots(
            _cadre_vi_assets(conn, prior_year)[0], prior_year
        )
        _, prior_out = _consume_lots(
            prior_available, cadre_vi_budget(conn, prior_year, _cache=_cache)
        )
        _assert_stock_conserved(prior_year, prior_available, prior_out)
        # Expiry is applied on ARRIVAL, so the year a lot dies is the year that
        # reports it — not the year it was last usable.
        alive, dead = [], []
        for lot in prior_out:
            (dead if lot.expires_after is not None and lot.expires_after < year else alive).append(
                lot
            )
        lots_in, expired = tuple(alive), tuple(dead)

    result = CarryforwardStock(year=year, lots_in=lots_in, expired=expired)
    _cache[key] = result
    return result


def _cadre_vi_assets(
    conn: Connection,
    year: int,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
) -> tuple[list[CadreVIAsset], list[CadreVIAsset], Decimal, bool | None]:
    """The exercise's OWN qualifying acquisitions, independent of the pool.

    Split out of :func:`compute_cadre_vi` so the carryforward chain can read a
    year's own deduction without pulling in the pool (and, through it, the
    prior years).  Returns (kept, excluded, total kept deduction).
    """
    from komptine.fixed_assets import list_assets, load_deduction_verdicts

    closing = load_closing(conn)
    from_date = from_date or closing.start(year)
    to_date = to_date or closing.end(year)
    assets = list_assets(conn)
    # Art. 75, 3° verdicts. An empty map means every asset retains in full.
    verdicts = load_deduction_verdicts(conn)
    # Art. 1:24 CSA gates the ordinary column (art. 201 §1 1°/2°). None = never
    # assessed = column open, exactly as before the decision existed.
    small_company = load_small_company(conn, year)
    size_rates = fiscal_rules_apply(conn, year)
    vi_assets: list[CadreVIAsset] = []
    excluded_assets: list[CadreVIAsset] = []

    for asset in assets:
        if asset.acquisition_date < from_date or asset.acquisition_date > to_date:
            continue
        if asset.is_void:
            continue

        category = asset.deduction_category
        verdict = verdicts.get(asset.id)
        kept = verdict.kept_fraction if verdict else Decimal("1")
        verdict_name = verdict.verdict if verdict else ""
        if category == "none":
            # Excluded from the investment deduction (art. 75 CIR92 cases) —
            # listed in the return detail with a zero deduction, never claimed.
            excluded_assets.append(
                CadreVIAsset(
                    asset_id=asset.id,
                    label=asset.label,
                    acquisition_date=asset.acquisition_date,
                    net_acquisition_cost=asset.net_acquisition_cost,
                    deduction_category=category,
                    deduction_rate=ZERO,
                    deduction_amount=ZERO,
                    kept_fraction=kept,
                    art75_verdict=verdict_name,
                )
            )
            continue
        rate, column = resolve_deduction_rate(
            deduction_rate_year(closing, year, asset.acquisition_date),
            category or "standard",
            acquisition_date=asset.acquisition_date,
            attestation=asset.deduction_attestation,
            small_company=small_company,
            size_rates=size_rates,
        )
        gross = (asset.net_acquisition_cost * rate / Decimal("100")).quantize(_Q)
        # Art. 75, 3°: only the share whose use is NOT ceded opens the deduction.
        deduction = (gross * kept).quantize(_Q)

        row = CadreVIAsset(
            asset_id=asset.id,
            label=asset.label,
            acquisition_date=asset.acquisition_date,
            net_acquisition_cost=asset.net_acquisition_cost,
            deduction_category=category,
            deduction_rate=rate,
            deduction_amount=deduction,
            column=column,
            kept_fraction=kept,
            art75_verdict=verdict_name,
            gross_deduction_amount=gross,
        )
        if deduction == ZERO:
            # Wholly ceded: reported like a 'none' asset — visible in the return
            # detail with a zero, never silently dropped.
            excluded_assets.append(row)
            continue
        vi_assets.append(row)

    vi_assets = _settle_column_rounding(vi_assets)
    current_year_deduction = sum((a.deduction_amount for a in vi_assets), ZERO).quantize(_Q)
    return vi_assets, excluded_assets, current_year_deduction, small_company


def _settle_column_rounding(assets: list[CadreVIAsset]) -> list[CadreVIAsset]:
    """Make each 275U column grant exactly what the form computes.

    The relevé computes « En une fois » itself: the column's typed investment
    value × its rate, rounded ONCE per column. Amounts rounded asset by asset
    can sum a cent or more away from it (e.g. Σ assets 1.234,56 against
    12.345,67 × 10 % = 1.234,57), and the return grants the form's figure, so
    the difference goes to the column's largest deduction (the residual rule
    of ``expand_entry_vat``). The lots are then created with the declared
    figure and carry it; nothing is reverse-derived from a total later.

    The column key and its value are ``form275u.compute_275u``'s own: (reform
    side, column, rate), Σ cost × kept fraction to the cent. Rounded half up,
    the figure the site displays.
    """
    groups: dict[tuple[bool, str, Decimal], list[int]] = {}
    for i, a in enumerate(assets):
        key = (acquired_under_reform(a.acquisition_date), a.column, a.deduction_rate)
        groups.setdefault(key, []).append(i)
    settled = list(assets)
    for (_reformed, _column, rate), members in groups.items():
        value = sum(
            (assets[i].net_acquisition_cost * assets[i].kept_fraction for i in members), ZERO
        ).quantize(_Q)
        declared = (value * rate / Decimal("100")).quantize(_Q, rounding=ROUND_HALF_UP)
        claimed = sum((assets[i].deduction_amount for i in members), ZERO)
        residual = (declared - claimed).quantize(_Q)
        if residual != ZERO:
            largest = max(members, key=lambda i: (assets[i].deduction_amount, -i))
            row = settled[largest]
            settled[largest] = replace(
                row, deduction_amount=(row.deduction_amount + residual).quantize(_Q)
            )
    return settled


def compute_cadre_vi(
    conn: Connection,
    year: int,
    profit_plus_dna: Decimal,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
) -> CadreVI:
    """Compute Cadre VI — Investment deduction.

    Qualifying acquisitions of the exercise open a deduction; what the profit
    cannot absorb carries forward.  The carried stock is **derived** from the
    prior exercises (:func:`carryforward_stock`) rather than read from a
    hand-entered ``VI_carryforward`` row — that row survives only as the first
    exercise's opening anchor.  ``from_date`` / ``to_date`` override the
    default calendar-year window for a long first exercise.
    """
    vi_assets, excluded_assets, current_year_deduction, small_company = _cadre_vi_assets(
        conn, year, from_date=from_date, to_date=to_date
    )
    stock = carryforward_stock(conn, year)
    carryforward_in = stock.opening_total

    total_available = (current_year_deduction + carryforward_in).quantize(_Q)

    # Investment deduction cannot exceed the profit available (cannot create a loss)
    available_profit = max(ZERO, profit_plus_dna)
    deduction_used = min(total_available, available_profit).quantize(_Q)
    carryforward_out = (total_available - deduction_used).quantize(_Q)

    # Art. 206/3 §1 CIR92: a blocked exercise has its result
    # carved out BEFORE the art. 207 deduction cascade, so the art. 201
    # investment deduction cannot be operated on it — the current-year grant
    # as much as the carryforward, the range 199-206 drawing no such
    # distinction.  Applied here rather than in ``compute_fiscal_tax`` alone
    # so that the engine, the Cadre VI display and the fill sheet can never
    # disagree (``compute_tax_return`` cross-checks them).
    #
    # Barred, never destroyed: the whole pool rolls forward untouched, exactly
    # as ``remaining_fiscal_losses`` already does under the block.
    block = load_loss_deduction_block(conn, year)
    if block is not None and block.blocked:
        deduction_used = ZERO
        carryforward_out = total_available

    # Complete this exercise's stock with the consumption the caller's budget
    # actually allowed, so the lots agree with the totals by construction.
    own_lots = _new_lots(vi_assets, year)
    available_lots = stock.lots_in + own_lots
    consumed_lots, out_lots = _consume_lots(available_lots, deduction_used)
    _assert_stock_conserved(year, available_lots, out_lots, deduction_used)
    stock = CarryforwardStock(
        year=year,
        lots_in=stock.lots_in,
        consumed=consumed_lots,
        expired=stock.expired,
        lots_out=out_lots,
    )

    return CadreVI(
        small_company=small_company,
        assets=vi_assets,
        excluded_assets=excluded_assets,
        current_year_deduction=current_year_deduction,
        carryforward_in=carryforward_in,
        total_available=total_available,
        deduction_used=deduction_used,
        carryforward_out=carryforward_out,
        stock=stock,
    )


# ---------------------------------------------------------------------------
# Fiscal tax estimate — the engine behind the synthetic 670/450
# ---------------------------------------------------------------------------
#
# Chicken-and-egg discipline: the provision the P&L injects depends on the
# fiscal computation, which consumes the P&L.  The taxable base is invariant
# to the provision size (the provision is itself DNA — Cadre III adds it
# back), so everything below runs on the PRE-TAX path only:
# ``reports._pretax_pnl`` (never ``profit_and_loss``) and
# ``dna_report(include_tax_provision=False)`` (never triggers a P&L).  Prior
# exercises are reached through strictly earlier end years, so the recursion
# is structurally terminating.


def _pnl_year_group_map(conn: Connection) -> dict[int, tuple[int, ...]]:
    """Map each calendar year to its fiscal-exercise year tuple.

    Reads ``company_info.pnl_year_groups`` (JSON list of year lists — a long
    first exercise spanning several calendar years). Years not in any group
    form single-year exercises and are absent from the map.
    """
    row = conn.execute("SELECT value FROM company_info WHERE key = 'pnl_year_groups'").fetchone()
    grouped: dict[int, tuple[int, ...]] = {}
    if row and row["value"]:
        for group in json.loads(row["value"]):
            members = tuple(sorted(int(y) for y in group))
            for y in members:
                grouped[y] = members
    return grouped


def exercise_for_year(conn: Connection, year: int) -> tuple[int, ...]:
    """The fiscal exercise (tuple of calendar years) that ``year`` belongs to.

    A single-year exercise ``(year,)`` for a normal year; the merged member
    years of a long first exercise per ``pnl_year_groups`` (e.g. ``(2018,
    2019)``). ``year`` is the exercise's END year iff it equals the last
    element — the only year for which a corporate tax return is filed (the tax
    lands on the exercise end, see :func:`compute_fiscal_tax`). Purely a lookup
    against ``company_info.pnl_year_groups``; it does not require ``year`` to
    have journal entries.
    """
    return _pnl_year_group_map(conn).get(year, (year,))


def _exercises_ending(conn: Connection, year: int) -> list[tuple[int, ...]]:
    """:func:`fiscal_exercises_through` ``year``, whose last exercise must end in ``year``.

    Raises ValueError with the reason: the books hold no journal entry up to ``year``
    (a new company's books, before the first booking), or ``year`` is a stub year of a
    merged long exercise. Neither reads « not the final year of a fiscal
    exercise », which would send a new company looking for an exercise problem it does not have.
    """
    exercises = fiscal_exercises_through(conn, year)
    if not exercises:
        raise ValueError(_no_entries_up_to(year))
    if exercises[-1][-1] != year:
        raise ValueError(f"{year} is not the final year of a fiscal exercise")
    return exercises


def _no_entries_up_to(year: int) -> str:
    return f"the books hold no journal entry up to {year}: nothing to compute yet"


def nothing_to_compute(conn: Connection, year: int) -> str | None:
    """Why ``year`` has no corporate tax return to compute yet, or None when it has one.

    A new company's books hold no journal entry up to ``year`` before their first booking:
    the BizTax page says so, in its own language, instead of failing on it.
    """
    return None if fiscal_exercises_through(conn, year) else _no_entries_up_to(year)


def fiscal_exercises_through(conn: Connection, year: int) -> list[tuple[int, ...]]:
    """Ascending fiscal exercises from the first fiscal year through ``year``.

    Each exercise is a tuple of calendar years (a single year, or the merged
    years of a long first exercise per ``pnl_year_groups``). Empty when the
    books hold no journal entries yet.
    """
    first = _first_fiscal_year(conn)
    if first is None:
        return []
    grouped = _pnl_year_group_map(conn)
    exercises: list[tuple[int, ...]] = []
    y = first
    while y <= year:
        exercise = grouped.get(y, (y,))
        exercises.append(exercise)
        y = exercise[-1] + 1
    return exercises


# ---------------------------------------------------------------------------
# Art. 218 CIR92 — majoration for absent/insufficient advance payments
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Art218Window:
    """Whether an exercise falls inside art. 218 §2's three-period window.

    Art. 218 §2 exempts the **three first accounting periods from the
    company's constitution**, for a company that is *petite* under art. 1:24
    §§1–6 CSA.  Only the first half of that test is mechanical, and this is
    it: the period index, derived from ``company_info.constitution_date``.
    The size condition is a judgement recorded by hand on the exemption
    itself.

    It is emphatically **not** the art. 215 al. 3 SME test (``is_sme`` /
    section ``sme_rate``): that one adds a remuneration floor, a
    participation test and a dividend cap.  A company that flunks art. 215
    is still exempt from the majoration in its first three periods, so the
    two must never share a flag.
    """

    within: bool
    period_index: int | None
    detail: str
    #: The constitution predates the first booked exercise, so every booked
    #: exercise lies past any first-periods window (art. 218 §2's three, the
    #: 275.1.A code 1496's four).
    predates_books: bool = False


def load_constitution_date(conn: Connection) -> str | None:
    """``company_info.constitution_date`` (ISO ``YYYY-MM-DD``), or None.

    A first-class company key rather than a reading of the BNB
    identification: that section's ``deposit_date`` is "the deposit of the
    constitutive act **or of the most recent act amending the statutes**",
    so it is the constitution date only for a company that never amended
    them (for one that did, it is the date of the latest amendment).
    """
    row = conn.execute(
        "SELECT value AS v FROM company_info WHERE key = 'constitution_date'"
    ).fetchone()
    if row is None or not str(row["v"] or "").strip():
        return None
    raw = str(row["v"]).strip()
    try:
        datetime.date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"company_info.constitution_date is not an ISO date: {raw!r}") from exc
    return raw


CONSTITUTED_BEFORE_KEY = "constituted_before"


def load_constituted_before(conn: Connection) -> str | None:
    """``company_info.constituted_before`` — an upper bound on the constitution date.

    For a company whose exact constitution date is not to hand but is known
    to lie long before the books, the bound answers
    every first-periods question the exact date would, without inventing a
    date. The exact ``constitution_date`` wins when both are set.
    """
    row = conn.execute(
        "SELECT value AS v FROM company_info WHERE key = ?", (CONSTITUTED_BEFORE_KEY,)
    ).fetchone()
    if row is None or not str(row["v"] or "").strip():
        return None
    raw = str(row["v"]).strip()
    try:
        datetime.date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"company_info.constituted_before is not an ISO date: {raw!r}") from exc
    return raw


def _stored_as_written(conn: Connection, key: str) -> str | None:
    """A start-date key as stored, read or not: what its writer replaces.

    ``PUT /company-info`` stored these keys as given before it went through their writers
    (« 19/08/2025 »). Their loaders refuse such a value, and the writers that correct it read
    the previous value for the audit only: they read it as it is written, and check the
    replacement on its own.
    """
    row = conn.execute("SELECT value AS v FROM company_info WHERE key = ?", (key,)).fetchone()
    if row is None or not str(row["v"] or "").strip():
        return None
    return str(row["v"]).strip()


def _a_day(value: str, key: str) -> datetime.date:
    """``value`` as a date, written 2025-08-19 and nothing else.

    ``date.fromisoformat`` also reads « 20240101 » (Python 3.11): stored as given and compared
    as text, « 20240101 » >= « 2024-12-31 » held, and a bound was taken as contradicted.
    """
    text = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"{key} {value!r} is not a date written like 2025-08-19")
    return datetime.date.fromisoformat(text)


def _reads_as_a_day(value: str | None) -> bool:
    try:
        return value is not None and bool(_a_day(value, "date"))
    except ValueError:
        return False


def _refuse_over_an_unreadable_filed_return(conn: Connection) -> None:
    """Refuse a start date while a stored one does not read and an ISoc return is filed.

    The hold judges a filed return by its codes before and after the write, and leaves out
    one it cannot compute before: with « 2000 » stored as the bound, no return reads, and
    repairing it turned a filed code 1496 « Non » into nothing, unseen. Nothing records the
    answers a return was filed with, so such a repair waits for the return's withdrawal.
    """
    from komptine.exceptions import KomptineError, ValidationError
    from komptine.locked_years import RETURN_WAY_OUT, _filed_returns, _return_figures

    unreadable = []
    for key in ("constitution_date", CONSTITUTED_BEFORE_KEY):
        value = _stored_as_written(conn, key)
        if value is not None and not _reads_as_a_day(value):
            unreadable.append(f"{key} « {value} »")
    if not unreadable:
        return
    for year in sorted(_filed_returns(conn)):
        try:
            _return_figures(conn, year)
        except (ValueError, KomptineError) as exc:
            raise ValidationError(
                f"company_info.{', '.join(unreadable)} does not read, so the filed ISoc return"
                f" of {year} cannot be read either ({exc}): nothing shows the answers it was"
                f" filed with, and this change could move them unseen. {RETURN_WAY_OUT}"
            ) from exc


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_constituted_before(conn: Connection, before: str, *, basis: str, username: str) -> None:
    """Record that the company was constituted strictly before ``before``, audited.

    ``basis`` (where the bound comes from — KBO, statutes) and ``username``
    are mandatory; the basis lives in the audit log, the key holds the date.
    It replaces a stored value its loader refuses (:func:`_stored_as_written`). A bound is
    the answer when the exact date is not to hand: refused beside an exact date that reads
    (the company would carry two answers), and it removes one that does not read
    (« 19/08/2025 », which no loader reads) in the same audited write.
    """
    from komptine.audit import log_audit

    who, ground = str(username).strip(), str(basis).strip()
    if not who or not ground:
        raise ValueError("constituted_before requires a username and a basis")
    day = _a_day(before, CONSTITUTED_BEFORE_KEY).isoformat()
    _refuse_over_an_unreadable_filed_return(conn)
    exact = _stored_as_written(conn, "constitution_date")
    if _reads_as_a_day(exact):
        raise ValueError(
            f"the exact constitution date {exact} is recorded: it answers what a bound would."
            " Correct the date itself (komptine biztax set-constitution-date) instead"
        )
    previous = _stored_as_written(conn, CONSTITUTED_BEFORE_KEY)
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)",
        (CONSTITUTED_BEFORE_KEY, day),
    )
    changes = {"value": {"old": previous, "new": day}, "basis": {"old": None, "new": ground}}
    if exact is not None:
        conn.execute("DELETE FROM company_info WHERE key = 'constitution_date'")
        changes["constitution_date"] = {"old": exact, "new": None}
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "company_info",
        CONSTITUTED_BEFORE_KEY,
        changes,
    )


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_constitution_date(conn: Connection, date: str, *, basis: str, username: str) -> None:
    """Record the exact constitution date (``company_info.constitution_date``), audited.

    ``basis`` (the deed, the KBO extract) and ``username`` are mandatory. An
    exact date supersedes any ``constituted_before`` bound, which is removed
    in the same audited write so the company carries one answer, not two.
    It replaces a stored value its loader refuses, and a stored bound that is no
    date bounds nothing (:func:`_stored_as_written`).
    """
    from komptine.audit import log_audit

    who, ground = str(username).strip(), str(basis).strip()
    if not who or not ground:
        raise ValueError("constitution_date requires a username and a basis")
    day = _a_day(date, "constitution_date")
    date = day.isoformat()  # stored as written like 2025-08-19, whatever the caller wrote
    _refuse_over_an_unreadable_filed_return(conn)
    previous = _stored_as_written(conn, "constitution_date")
    bound = _stored_as_written(conn, CONSTITUTED_BEFORE_KEY)
    if _reads_as_a_day(bound) and day >= _a_day(bound, CONSTITUTED_BEFORE_KEY):
        raise ValueError(
            f"constitution date {date} contradicts the recorded bound « before {bound} »"
        )
    from komptine.fixed_assets import list_assets, starting_year_limits_first_annuity

    whole = [
        str(asset.id)
        for asset in list_assets(conn)
        if asset.full_first_year
        and starting_year_limits_first_annuity(date, asset.acquisition_date, asset.closing)
    ]
    if whole:
        raise ValueError(
            f"An activity started on {date} limits that year's first annuities to the "
            "months of activity (Com.IR 92, n° 61/88 and 61/89), and fixed asset(s) "
            f"{', '.join(whole)} acquired that year take a whole one. Set them back to "
            "pro rata first: komptine fa set-first-year <asset_id> pro-rata --username <who>."
        )
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('constitution_date', ?)",
        (date,),
    )
    changes = {"value": {"old": previous, "new": date}, "basis": {"old": None, "new": ground}}
    if bound is not None:
        conn.execute("DELETE FROM company_info WHERE key = ?", (CONSTITUTED_BEFORE_KEY,))
        changes[CONSTITUTED_BEFORE_KEY] = {"old": bound, "new": None}
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "company_info",
        "constitution_date",
        changes,
    )


def _loss_limit_lifted(conn: Connection, year: int) -> bool:
    """Art. 207 al. 6 CIR92: a small company in one of its first four taxable periods.

    Both facts are recorded ones: the year's art. 1:24 CSA decision and the constitution
    date. Either missing, the limit stands, and the return says what to record.
    """
    if load_small_company(conn, year) is not True:
        return False
    window = art218_exemption_window(conn, year)
    return window.period_index is not None and window.period_index <= 4


def art218_exemption_window(conn: Connection, year: int) -> Art218Window:
    """Is the exercise ending in ``year`` one of the first three accounting periods?

    Counted over komptine's own fiscal exercises (``pnl_year_groups`` merges a
    long first exercise into ONE period, which is what art. 218 §2 counts),
    starting at the exercise that contains the constitution date.  Returns
    ``within=False`` — never a guess — when the constitution date is unknown
    or predates the first booked exercise, with the reason in ``detail``.
    """
    exercises = _exercises_ending(conn, year)
    constituted = load_constitution_date(conn)
    if constituted is None:
        bound = load_constituted_before(conn)
        if bound is not None and bound <= load_closing(conn).start(exercises[0][0]):
            return Art218Window(
                False,
                None,
                M_(
                    "constituted before {bound}, before the first booked exercise ({first})"
                    " — the three-period window closed outside the books",
                    bound=bound,
                    first=exercises[0][0],
                ),
                predates_books=True,
            )
        return Art218Window(
            False,
            None,
            M_("company_info.constitution_date is not set — art. 218 §2 cannot be assessed"),
        )
    constitution_year = exercise_of(conn, constituted)
    if constitution_year < exercises[0][0]:
        return Art218Window(
            False,
            None,
            M_(
                "constituted {date}, before the first booked exercise ({first})"
                " — the three-period window closed outside the books",
                date=constituted,
                first=exercises[0][0],
            ),
            predates_books=True,
        )
    for index, exercise in enumerate(exercises):
        if constitution_year in exercise:
            period = len(exercises) - index
            return Art218Window(
                period <= 3,
                period,
                M_(
                    "accounting period {period} counted from the constitution ({date})",
                    period=period,
                    date=constituted,
                ),
            )
    return Art218Window(
        False,
        None,
        M_(
            "constitution year {constitution_year} falls in no booked exercise through {year}",
            constitution_year=constitution_year,
            year=year,
        ),
    )


ADVANCE_PAYMENTS_SECTION = "X"

# Cadre X has accumulated two spellings for the same figure: the dashboard
# form posts ``va1``…``va4`` while older rows (written for the retired XBRL
# export) name them ``advance_payments_qN``.  Read both rather than declare one wrong — a
# reader that silently missed a spelling would credit nothing and overstate
# the majoration.
_VA_QUARTER_KEYS = (
    ("va1", "advance_payments_q1"),
    ("va2", "advance_payments_q2"),
    ("va3", "advance_payments_q3"),
    ("va4", "advance_payments_q4"),
)
_VA_TOTAL_KEYS = ("advance_payments_total", "va_total")


def _va_decimal(raw: object, label: str) -> Decimal:
    """Parse a stored/posted advance-payment amount, refusing junk."""
    try:
        value = Decimal(str(raw).strip().replace(",", "."))
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"Cadre X {label} is not a number: {raw!r}") from exc
    if value < ZERO:
        raise ValueError(f"Cadre X {label} is negative: {value}")
    return value.quantize(_Q)


def _advance_payments_from_data(data: dict | None) -> AdvancePayments:
    """Build :class:`AdvancePayments` from a raw Cadre X section."""
    if not data:
        return AdvancePayments()
    quarters: list[Decimal] = []
    any_quarter = False
    for position, keys in enumerate(_VA_QUARTER_KEYS, start=1):
        raw = next((data[k] for k in keys if str(data.get(k) or "").strip()), None)
        if raw is None:
            quarters.append(ZERO)
        else:
            any_quarter = True
            quarters.append(_va_decimal(raw, f"VA{position}"))
    allocated = sum(quarters, ZERO)

    raw_total = next((data[k] for k in _VA_TOTAL_KEYS if str(data.get(k) or "").strip()), None)
    unallocated = ZERO
    if raw_total is not None:
        total = _va_decimal(raw_total, "total")
        # A declared total above the quarterly split is a payment whose date
        # is not known; below it, the split is the more precise figure and
        # the total is just a stale summary.
        unallocated = max(ZERO, total - allocated) if any_quarter else total
    return AdvancePayments(
        quarters=(quarters[0], quarters[1], quarters[2], quarters[3]),
        unallocated=unallocated,
    )


def load_advance_payments(conn: Connection, year: int) -> AdvancePayments:
    """Cadre X advance payments declared for the exercise ending in ``year``."""
    try:
        return _advance_payments_from_data(
            load_biztax_filing_data(conn, year, ADVANCE_PAYMENTS_SECTION)
        )
    except ValueError as exc:
        raise ValueError(f"stored Cadre X for {year}: {exc}") from exc


def _load_va_sections(conn: Connection, year: int) -> tuple[dict | None, dict | None]:
    """Both majoration inputs in ONE round trip: (majoration setting, Cadre X).

    ``compute_fiscal_tax`` runs once per exercise on every P&L; against the
    remote DB a second query here would cost ~85 ms per exercise for nothing.
    """
    rows = conn.execute(
        "SELECT section_key, data FROM biztax_filing_data WHERE year = ? AND section_key IN (?, ?)",
        (year, VA_MAJORATION_SECTION, ADVANCE_PAYMENTS_SECTION),
    ).fetchall()
    sections = {row["section_key"]: json.loads(row["data"]) for row in rows}
    return sections.get(VA_MAJORATION_SECTION), sections.get(ADVANCE_PAYMENTS_SECTION)


def compute_va_majoration(
    conn: Connection,
    year: int,
    *,
    tax: Decimal,
) -> VaMajoration:
    """Art. 218 majoration on ``tax`` for the exercise ending in ``year``.

    ``majoration = max(0, tax × rate − Σ VAᵢ × rateᵢ)``.  Art. 218 §1 al. 2
    disapplies art. 160 (the 90 % limit) and art. 165 (the 106 % uplift) to
    companies, so there is nothing else in the chain.

    The rate is **read, never inferred**: it is a national parameter of the
    accounting year, and a year with no recorded rate computes NO majoration
    and says so in ``warnings`` rather than quietly assuming one.  That is
    also what keeps a database with no row computing no majoration.
    """
    setting_data, cadre_x = _load_va_sections(conn, year)
    setting = _va_setting_from_data(year, setting_data)
    try:
        payments = _advance_payments_from_data(cadre_x)
    except ValueError as exc:
        # Junk can only be an unvalidated row: save_biztax_filing_data validates
        # section X.  Name the year so the row is findable.
        raise ValueError(f"stored Cadre X for {year}: {exc}") from exc
    rate = setting.rate if setting else None
    warnings: list[str] = []

    if setting is not None and setting.exempt:
        return VaMajoration(
            year=year,
            base=tax,
            rate=rate,
            exempt=True,
            exempt_basis=setting.exempt_basis,
            gross=ZERO,
            advance_payments=payments,
            va_credit=ZERO,
            amount=ZERO,
        )

    if tax <= ZERO or rate is None:
        if tax > ZERO and rate is None:
            warnings.append(
                M_(
                    "Majoration art. 218 not computed for {year}: no rate recorded"
                    " (biztax_filing_data section '{section}') while {tax} of corporate tax"
                    " is due",
                    year=year,
                    section=VA_MAJORATION_SECTION,
                    tax=tax,
                )
            )
        return VaMajoration(
            year=year,
            base=tax,
            rate=rate,
            exempt=False,
            exempt_basis="",
            gross=ZERO,
            advance_payments=payments,
            va_credit=ZERO,
            amount=ZERO,
            warnings=tuple(warnings),
        )

    gross = (tax * rate).quantize(_Q)
    base_rate = rate / _VA_MAJORATION_MULTIPLIER
    credit = sum(
        (
            paid * base_rate * mult
            for paid, mult in zip(payments.quarters, _VA_QUARTER_MULTIPLIERS, strict=True)
        ),
        ZERO,
    ).quantize(_Q)
    if payments.unallocated > ZERO:
        warnings.append(
            M_(
                "{amount} of advance payments declared for {year} without a quarterly split:"
                " art. 159 credits each quarter at its own rate, so it is not credited"
                " — record the payments as VA1…VA4",
                amount=payments.unallocated,
                year=year,
            )
        )
    amount = max(ZERO, (gross - credit).quantize(_Q))
    return VaMajoration(
        year=year,
        base=tax,
        rate=rate,
        exempt=False,
        exempt_basis="",
        gross=gross,
        advance_payments=payments,
        va_credit=credit,
        amount=amount,
        warnings=tuple(warnings),
    )


def _account_activity(conn: Connection, prefix: str, from_date: str, to_date: str) -> Decimal:
    """Net debit movement on accounts starting with ``prefix`` in the window."""
    rows = conn.execute(
        "SELECT jel.debit, jel.credit FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE jel.account_code LIKE ? AND je.entry_date >= ? AND je.entry_date <= ?",
        (prefix + "%", from_date, to_date),
    ).fetchall()
    total = ZERO
    for row in rows:
        total += Decimal(str(row[0] or "0")) - Decimal(str(row[1] or "0"))
    return total.quantize(_Q)


def compute_fiscal_tax(
    conn: Connection,
    year: int,
    *,
    through_date: str | None = None,
    _cache: dict | None = None,
) -> FiscalTax:
    """Fiscal tax estimate for the exercise ending in calendar year ``year``.

    Base = pre-tax result + non-tax DNA (the 1217 write-downs and losses on
    shares included) + the change of the taxed reserve 1020 (write-downs on
    bonds) − Cadre VI investment deduction − fiscal loss carryforward (art.
    206 basketing), then SME/standard rates.
    No accroissement d'impôt is added: art. 444 is the administration's
    sanction on enrolment, not a declaration figure (see :class:`FiscalTax`).

    A year flagged under section ``loss_deduction`` (art. 206/3 §1 CIR92,
    ex art. 207 al. 7) deducts NO prior loss: the base is the
    full fiscal result and the pool carries forward untouched.

    Computed from the company's books alone: this function does NOT read the
    ``enrolled_tax`` register and must never be made to.  See
    :class:`FiscalTax` for why an AER is not an input here.

    ``through_date`` truncates the final exercise's own window (open-year or
    historical mid-year balance sheets); prior exercises always replay in
    full.  Raises ``ValueError`` when ``year`` is not the final year of a
    fiscal exercise (a stub year inside a long first exercise carries no tax
    of its own).
    """
    if _cache is None:
        _cache = {}
    closing = load_closing(conn)
    end_date = closing.end(year)
    if through_date is not None and through_date < end_date:
        end_date = through_date
    cache_key = ("fiscal", year, end_date)
    if cache_key in _cache:
        return _cache[cache_key]
    require_corporate(conn)

    from komptine.reports import (
        _BASKET_RATE_ABOVE,
        _BASKET_THRESHOLD,
        _apply_loss_carryforward,
        _is_sme,
        _ouv_141_balance,
        _pretax_pnl,
        compute_tax_provision,
        dna_report,
        loss_limit_rate,
    )
    from komptine.write_downs import exercise_taxed_write_downs

    exercises = _exercises_ending(conn, year)
    exercise_years = exercises[-1]

    # Opening fiscal losses: the previous exercise's remaining carryforward
    # (memoized recursion over strictly earlier end years).  The FIRST
    # exercise anchors on the declared opening stock when one is recorded
    # (section "opening_losses" — the code 1730 of the last pre-komptine
    # return), else on the 141 accounting opening balance, an approximation
    # that ignores the pre-komptine years' DNA.
    if len(exercises) == 1:
        declared = load_opening_fiscal_losses(conn, year)
        if declared is not None:
            opening_losses = declared["amount"]
        else:
            opening_losses = max(ZERO, -_ouv_141_balance(conn))
    else:
        prior = compute_fiscal_tax(conn, exercises[-2][-1], _cache=_cache)
        opening_losses = prior.remaining_fiscal_losses

    pretax = ZERO
    non_tax_dna = ZERO
    for y in exercise_years:
        y_start = closing.start(y)
        if y_start > end_date:
            continue
        y_end = min(closing.end(y), end_date)
        pretax += _pretax_pnl(conn, y_start, y_end, _cache=_cache).result_before_tax
        dna = dna_report(conn, y, to_date=y_end, include_tax_provision=False, _cache=_cache)
        non_tax_dna += dna.total_non_deductible
    pretax = pretax.quantize(_Q)
    non_tax_dna = non_tax_dna.quantize(_Q)

    # The taxed reserve 1020 (write-downs on bonds, 529): its change over the
    # period is taxable reserved profit (1080), so it joins the result before
    # every deduction.  Zero for an exercise whose return was filed before the
    # rule (``write_downs.rule_applies``).
    taxed_start, taxed_end = exercise_taxed_write_downs(
        conn, year, exercise_years, end_date, _cache=_cache
    )

    # ``profit_plus_dna`` is the DEDUCTIBLE side of the result (275.1.A 1427):
    # the art. 198 §1 9° car-benefit share (1206) is carved out of it before
    # any deduction (art. 206/3 §1) and added back to the base below.
    profit_plus_dna = (pretax + non_tax_dna + taxed_end - taxed_start).quantize(_Q)
    car_benefit_dna = exercise_car_benefit_dna(conn, exercise_years, end_date)

    # Art. 206/3 §1 CIR92 deduction block.  Read FIRST,
    # before any deduction is applied: the statute carves the sterilised
    # portion out of the result (« sont déduits les éléments sur lesquels
    # aucune des déductions déterminées aux articles 199 à 206, 536 et 543 …
    # ne peuvent être opérées ») at art. 206/3, which sits ahead of the
    # art. 207 cascade — so NONE of those deductions reaches it: the
    # libéralités (art. 199-200) and the investment deduction (art. 201) as
    # much as the prior losses (art. 206).  ``compute_cadre_vi`` reads the
    # same flag for its own deduction.
    block = load_loss_deduction_block(conn, year)
    blocked = block is not None and block.blocked

    # Art. 199–200 CIR92 déduction des libéralités: an explicit per-exercise
    # record (certified attests 281.71), applied BEFORE the investment
    # deduction and the loss carryforward (art. 207 order of operations —
    # the éléments non imposables come first), capped at 5 % of the fiscal
    # result before the deduction and at €500,000.  No record = no deduction.
    # A libéralité barred by the block is simply lost: unlike the investment
    # deduction and the losses, art. 199-200 carries no carryforward.
    liberalites = load_liberalites(conn, year)
    liberalites_amount = liberalites.amount if liberalites else ZERO
    liberalites_deduction = ZERO
    if not blocked and liberalites is not None and profit_plus_dna > ZERO:
        liberalites_deduction = min(
            liberalites_amount,
            (profit_plus_dna * LIBERALITES_RATE_CAP).quantize(_Q),
            LIBERALITES_ABS_CAP,
        )

    base_after_liberalites = (profit_plus_dna - liberalites_deduction).quantize(_Q)
    cadre_vi = compute_cadre_vi(
        conn,
        year,
        base_after_liberalites,
        from_date=closing.start(exercise_years[0]),
        to_date=end_date,
    )
    investment_deduction = cadre_vi.deduction_used

    # With the block set, ``liberalites_deduction`` and ``investment_deduction``
    # are both zero above, so ``fiscal_result == profit_plus_dna``: the whole
    # sterilised result is taxed.  The block bars *deduction*, never loss
    # *creation* — a negative fiscal result still feeds the pool below.
    fiscal_result = (base_after_liberalites - investment_deduction).quantize(_Q)
    # Art. 207 al. 5-6: the period's share of the profit above EUR 1,000,000, and the
    # small company's first four periods, read only when the limit would bite.
    rules = fiscal_rules_apply(conn, year)
    start_year = int(closing.start(exercise_years[0])[:4])
    limit_rate = loss_limit_rate(start_year) if rules else _BASKET_RATE_ABOVE
    limit_lifted = (
        rules
        and not blocked
        and fiscal_result > _BASKET_THRESHOLD
        and opening_losses > ZERO
        and _loss_limit_lifted(conn, year)
    )
    losses_held_back = ZERO
    if fiscal_result > ZERO and not blocked:
        taxable_base, losses_consumed = _apply_loss_carryforward(
            fiscal_result, opening_losses, rate_above=limit_rate, limited=not limit_lifted
        )
        losses_held_back = (min(fiscal_result, opening_losses) - losses_consumed).quantize(_Q)
    elif fiscal_result > ZERO:
        taxable_base, losses_consumed = fiscal_result, ZERO
    else:
        taxable_base, losses_consumed = ZERO, ZERO
    # A negative fiscal result (min(..., ZERO) below) feeds the carryforward.
    remaining = (opening_losses - losses_consumed - min(fiscal_result, ZERO)).quantize(_Q)
    # The carved-out car-benefit share is taxed whatever the rest of the
    # result did: no loss, deduction or block reaches it (1460 includes 1206).
    taxable_base = (taxable_base + car_benefit_dna).quantize(_Q)

    # Per-year decision wins; None falls back to the company-wide flag, so a
    # database with no sme_rate rows is byte-identical (issue: SME per year).
    sme_decision = load_sme_rate(conn, year)
    is_sme = _is_sme(conn) if sme_decision is None else sme_decision
    computed_total = compute_tax_provision(taxable_base, is_sme, carried_losses=ZERO)

    result = FiscalTax(
        year=year,
        exercise_years=exercise_years,
        pretax_result=pretax,
        non_tax_dna=non_tax_dna,
        investment_deduction=investment_deduction,
        opening_fiscal_losses=opening_losses,
        losses_consumed=losses_consumed,
        remaining_fiscal_losses=remaining,
        taxable_base=taxable_base,
        is_sme=is_sme,
        computed_total=computed_total,
        loss_deduction_blocked=blocked,
        loss_block_basis=block.basis if blocked else None,
        loss_block_reference=(block.reference or None) if blocked else None,
        loss_limit_rate=limit_rate,
        loss_limit_lifted=limit_lifted,
        losses_held_back=losses_held_back,
        liberalites_amount=liberalites_amount,
        liberalites_deduction=liberalites_deduction,
        liberalites_basis=liberalites.basis if liberalites else None,
        car_benefit_dna=car_benefit_dna,
        taxed_write_downs_start=taxed_start,
        taxed_write_downs_end=taxed_end,
        # Computed here so the majoration follows the exercise (and its
        # merged member years) exactly like every cadre does — but kept out
        # of ``computed_total``, which the 670/450 provision reads.
        va_majoration=compute_va_majoration(conn, year, tax=computed_total),
    )
    _cache[cache_key] = result
    return result


def fiscal_details_for_range(
    conn: Connection,
    from_date: str,
    to_date: str,
    *,
    _cache: dict | None = None,
) -> tuple[FiscalTax, ...]:
    """FiscalTax details for every fiscal exercise ending inside the range.

    The P&L injects the sum of their ``provision`` amounts as the 670 charge:
    an exercise's tax lands on its END year, so a stub year inside a long
    first exercise shows no tax and a range covering the whole exercise shows
    it exactly once.  An exercise qualifies only when the range covers its
    final year from its first day — a mid-year slice (e.g. a Jul–Dec P&L of a calendar year)
    cannot meaningfully carry a slice of an annual tax and gets no 670 row.
    A ``to_date`` before the final year-end truncates that exercise's own
    window, the open-year running estimate (prior exercises always replay in
    full).
    """
    if _cache is None:
        _cache = {}
    first = _first_fiscal_year(conn)
    if first is None:
        return ()
    closing = load_closing(conn)
    y_to = closing.year_of(to_date)
    if y_to < first:
        return ()
    details: list[FiscalTax] = []
    for exercise in fiscal_exercises_through(conn, y_to):
        end = exercise[-1]
        if end > y_to or from_date > closing.start(end):
            continue
        through = to_date if end == y_to and to_date < closing.end(end) else None
        details.append(compute_fiscal_tax(conn, end, through_date=through, _cache=_cache))
    return tuple(details)


# ---------------------------------------------------------------------------
# SME remuneration check (Art. 215 §3 CIR/92)
# ---------------------------------------------------------------------------

#: The minimum director remuneration of art. 215 al. 3, 4° CIR92, by assessment year. Up to
#: 2026 a fixed €45,000. From 2027 (law of 15 July 2026, arts. 80 and 88) a base of €25,000
#: indexed with the coefficient of art. 178 §3 al. 1, 2° and rounded to the nearest €1,000:
#: €51,000 for 2027. A later year's figure is added here once the indexed amount is
#: published; until then the latest known figure is used and the check says so.
SME_REMUNERATION_MINIMUM = {2026: Decimal("45000"), 2027: Decimal("51000")}


def sme_remuneration_minimum(assessment_year: int) -> tuple[Decimal, bool]:
    """The art. 215 al. 3, 4° minimum for an assessment year, and whether it is the year's own.

    False: the year's indexed amount is not in :data:`SME_REMUNERATION_MINIMUM` yet, and the
    latest known one stands in for it.
    """
    latest = max(SME_REMUNERATION_MINIMUM)
    if assessment_year > latest:
        return SME_REMUNERATION_MINIMUM[latest], False
    year = max((y for y in SME_REMUNERATION_MINIMUM if y <= assessment_year), default=None)
    return SME_REMUNERATION_MINIMUM[min(SME_REMUNERATION_MINIMUM) if year is None else year], True


# Director remuneration for the Art. 215 §2 minimum-remuneration test lives in
# account 6185 ("Rémunérations des dirigeants d'entreprise") ONLY.  The wider
# 618x range in this chart of accounts also carries third-party professional
# fees — 6180 honoraires comptables, 6181 avocats, 6182 consultants, 6184
# secrétariat social — which are NOT director remuneration.  Counting them (a
# ``LIKE '618%'`` filter) would inflate the figure and could falsely qualify a
# company that pays its director nothing for the 20% reduced rate.  Matched as a
# prefix so any 6185x sub-account is included; 6186 "avantages sociaux"
# (collective, typically exempt) is deliberately excluded.
_DIRECTOR_REMUNERATION_ACCOUNT = "6185"


def check_sme_remuneration(
    conn: Connection,
    year: int,
    taxable_base: Decimal,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
) -> SmeRemunerationCheck:
    """Check the minimum director remuneration condition for SME reduced rate.

    For the 20% rate on the first 100k, at least one director must draw the
    minimum of the assessment year (:func:`sme_remuneration_minimum`: €45,000 up to
    2026, €51,000 for 2027), or the taxable result if lower. Remuneration is read
    from account 6185 ("Rémunérations des dirigeants d'entreprise") — NOT the
    surrounding 6180-6184 honoraires accounts, which are third-party fees.

    Two limits of the reading. The account adds every director's remuneration, while
    the law wants ONE director alone at the minimum: with several directors a total
    that passes proves nothing, and the page says so. And the 4° applies only from the
    fifth taxable period since the constitution: ``applies`` is False in the first
    four, counted like art. 218's window (:func:`art218_exemption_window`) from the
    recorded constitution date; unknown, the test applies.

    ``from_date`` / ``to_date`` override the default calendar-year window: art.
    215 §3 refers to the *taxable period*, so for a long first exercise
    (``pnl_year_groups``) the caller passes the whole exercise span and the
    6185 remuneration is summed over it. Defaults to ``year``'s
    calendar window, byte-identical to the single-year behaviour.
    """
    closing = load_closing(conn)
    from_date = from_date or closing.start(year)
    to_date = to_date or closing.end(year)

    # 6185 only — exclude 6180-6184 honoraires (see _DIRECTOR_REMUNERATION_ACCOUNT).
    row = conn.execute(
        f"SELECT COALESCE({sql_money_sum('jel.debit', minus='jel.credit')}, 0) AS total "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "WHERE jel.account_code LIKE ? "
        "AND je.journal_code != 'OUV' "
        "AND je.entry_date >= ? AND je.entry_date <= ?",
        (f"{_DIRECTOR_REMUNERATION_ACCOUNT}%", from_date, to_date),
    ).fetchone()
    director_remuneration = Decimal(str(row["total"])).quantize(_Q)

    minimum, minimum_confirmed = sme_remuneration_minimum(closing.assessment_year(year))
    threshold = min(minimum, taxable_base)
    if threshold < ZERO:
        threshold = ZERO
    condition_met = director_remuneration >= threshold
    shortfall = max(ZERO, (threshold - director_remuneration).quantize(_Q))

    try:
        period_index = art218_exemption_window(conn, year).period_index
    except ValueError:  # not the end year of an exercise, or books without an entry
        period_index = None

    return SmeRemunerationCheck(
        director_remuneration=director_remuneration,
        threshold=threshold,
        condition_met=condition_met,
        shortfall=shortfall,
        minimum=minimum,
        minimum_confirmed=minimum_confirmed,
        applies=period_index is None or period_index > 4,
        period_index=period_index,
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def compute_tax_return(conn: Connection, year: int) -> TaxReturn:
    """Compute the corporate tax return for a fiscal year.

    Derives auto-computable cadres (I, III, VI, VII, VIII) from existing
    report functions and fixed asset register. Manual cadres (IV, V, IX,
    X, XI) are loaded from biztax_filing_data if present.  The tax due is the
    Cadre VIII amount: an accroissement d'impôt (art. 444 CIR92) is a sanction
    the administration applies on enrolment, never a declaration figure, so
    the return carries no increase of its own (see :class:`FiscalTax`).  The
    art. 218 majoration for absent advance payments IS computed, as Cadre X's
    consequence, and read off ``fiscal_tax.va_majoration``.

    ``year`` must be the END year of a fiscal exercise. A stub year inside a
    long first exercise (``pnl_year_groups`` — e.g. 2018 of a 2018–2019
    exercise) carries no return of its own and raises ``ValueError`` pointing
    at the exercise end year; the whole return is filed there and
    its cadres span the merged exercise.
    """
    from komptine.reports import profit_and_loss

    require_corporate(conn)
    # A stub year inside a merged exercise ends no exercise: refuse it (the
    # dashboard/API redirect to the end year) rather than render a bogus
    # calendar-year return. Mirrors ``compute_fiscal_tax``'s own guard.
    exercise = exercise_for_year(conn, year)
    if exercise[-1] != year:
        raise ValueError(
            f"{year} is a stub year inside fiscal exercise "
            f"{exercise[0]}–{exercise[-1]}; compute the return for {exercise[-1]}"
        )

    # One shared P&L/fiscal cache across every cadre.  Each cadre (and the
    # fiscal loss replay) needs the same per-year pre-tax P&L, DNA and fiscal
    # results; without a shared cache ``compute_tax_return`` recomputed the
    # full multi-year recursion several times over (directly, in Cadre I, in
    # ``_accumulated_pnl``, in ``dna_report`` and in ``compute_fiscal_tax``),
    # which against the remote DB meant well over a thousand serial queries.
    # This mirrors the cache threading already used by ``balance_sheet`` and
    # the P&L-by-entity matrix, and keeps the API path (which has no render
    # cache) fast too.
    pnl_cache: dict = {}

    # The Cadre I ↔ P&L cross-check compares against the EXERCISE-range P&L: a
    # merged first exercise's income statement spans both calendar years, and
    # the exercise-range ``profit_and_loss`` injects the 670 provision exactly
    # once (it lands on the end year). For a normal year this is the single
    # calendar year — byte-identical to before.
    closing = load_closing(conn)
    exercise_start, exercise_end = closing.start(exercise[0]), closing.end(year)
    pnl = profit_and_loss(conn, exercise_start, exercise_end, _cache=pnl_cache)
    warnings: list[str] = []

    # The fiscal core — the same computation whose total the P&L injects as
    # the 670 provision, so the return and the published accounts cannot
    # diverge. Cadres VII/VIII are views over it.
    fiscal = compute_fiscal_tax(conn, year, _cache=pnl_cache)
    if fiscal.losses_held_back > ZERO:
        warnings.append(
            M_(
                "Prior losses are deductible up to EUR 1,000,000 plus {rate} % of the profit"
                " above it (art. 207 al. 5 CIR92): {amount} stays for later years. A small"
                " company has no such limit in its first four taxable periods (al. 6): record"
                " the constitution date and the year's small-company decision if that is the"
                " case.",
                rate=f"{fiscal.loss_limit_rate * 100:.0f}",
                amount=fiscal.losses_held_back,
            )
        )

    # The rate the tax was actually computed at — the engine resolves the
    # per-year ``sme_rate`` decision and only falls back to the company-wide
    # flag when no decision is on file.  Reading the flag again
    # here let the return display ``is_sme=False`` while ``tax_amount`` was
    # computed at 20 %, and silently skipped the art. 215 al. 3, 4°
    # remuneration check the reduced rate depends on.
    is_sme = fiscal.is_sme

    cadre_i = compute_cadre_i(conn, year, _cache=pnl_cache)
    cadre_iii = compute_cadre_iii(conn, year, _cache=pnl_cache)

    # Cadre VI recomputed with the exact inputs the fiscal engine used — the
    # engine keeps only the deduction amount, the return wants the asset list.
    # The libéralités deduction comes first (art. 207 order), so Cadre VI sees
    # the same reduced base the engine gave it — the change of the taxed
    # reserve 1020 included, as there.
    profit_plus_dna = (
        fiscal.pretax_result
        + fiscal.non_tax_dna
        + fiscal.taxed_write_downs_change
        - fiscal.liberalites_deduction
    ).quantize(_Q)
    cadre_vi = compute_cadre_vi(
        conn,
        year,
        profit_plus_dna,
        from_date=exercise_start,
        to_date=exercise_end,
    )
    if cadre_vi.deduction_used != fiscal.investment_deduction:
        warnings.append(
            M_(
                "Cadre VI deduction ({cadre}) differs from the fiscal-engine deduction ({engine})",
                cadre=cadre_vi.deduction_used,
                engine=fiscal.investment_deduction,
            )
        )

    cadre_vii = CadreVII(
        opening_losses=fiscal.opening_fiscal_losses,
        losses_consumed=fiscal.losses_consumed,
        remaining_losses=fiscal.remaining_fiscal_losses,
    )
    cadre_viii = CadreVIII(
        profit_of_period=cadre_i.result_of_period,
        dna_addback=cadre_iii.total_dna,
        investment_deduction=cadre_vi.deduction_used,
        prior_losses_deducted=fiscal.losses_consumed,
        taxable_base=fiscal.taxable_base,
        is_sme=is_sme,
        tax_amount=fiscal.computed_total,
        liberalites_deduction=fiscal.liberalites_deduction,
        car_benefit_dna=fiscal.car_benefit_dna,
        taxed_write_downs_change=fiscal.taxed_write_downs_change,
    )

    # A certified gift booked to 6491 with no liberalites record means the
    # deduction is silently unclaimed — surface it, never derive it (the
    # attest is what makes the amount deductible, not the booking).
    if fiscal.liberalites_amount == ZERO:
        gifts_6491 = _account_activity(conn, "6491", exercise_start, exercise_end)
        if gifts_6491 > ZERO:
            warnings.append(
                M_(
                    "{account} carry {amount} over the exercise but no 'liberalites' record"
                    " exists — the art. 200 deduction is not being claimed (save_liberalites"
                    " with the attest 281.71 reference)",
                    account="6491 dons certifiés",
                    amount=gifts_6491,
                )
            )

    # The provision cancels out of the cadre arithmetic (Cadre I is after-tax,
    # Cadre III adds the 670 back), so the cadre-derived base must equal the
    # fiscal engine's — a drift here means the DNA/Cadre plumbing broke.  The
    # 1206 car-benefit share is carved out before the deductions and added
    # back after them, exactly as the engine does (art. 206/3 §1); the change
    # of the taxed reserve 1020 joins the result before them.
    if cadre_iii.car_benefit_dna != fiscal.car_benefit_dna:
        warnings.append(
            M_(
                "Cadre III car-benefit share ({cadre}) differs from the fiscal engine's ({engine})",
                cadre=cadre_iii.car_benefit_dna,
                engine=fiscal.car_benefit_dna,
            )
        )
    base_from_cadres = (
        cadre_i.result_of_period
        + cadre_iii.total_dna
        + fiscal.taxed_write_downs_change
        - cadre_iii.car_benefit_dna
        - fiscal.liberalites_deduction
        - cadre_vi.deduction_used
        - fiscal.losses_consumed
    ).quantize(_Q)
    if base_from_cadres < ZERO:
        base_from_cadres = ZERO
    base_from_cadres += cadre_iii.car_benefit_dna
    if abs(base_from_cadres - fiscal.taxable_base) >= Decimal("0.05"):
        warnings.append(
            M_(
                "Taxable base from cadres ({cadres}) differs from the fiscal engine ({engine})",
                cadres=base_from_cadres,
                engine=fiscal.taxable_base,
            )
        )

    # SME remuneration check — over the whole exercise (art. 215 §3 refers to
    # the taxable period; for a merged first exercise 6185 sums both years).
    sme_check: SmeRemunerationCheck | None = None
    if is_sme:
        sme_check = check_sme_remuneration(
            conn,
            year,
            cadre_viii.taxable_base,
            from_date=exercise_start,
            to_date=exercise_end,
        )
        if sme_check.applies and not sme_check.condition_met:
            warnings.append(
                M_(
                    "SME reduced rate condition not met: director remuneration ({remuneration})"
                    " below threshold ({threshold}), short by {shortfall}. The 20% reduced rate"
                    " on the first 100k is lost (art. 215 al. 3, 4°). The test applies from the"
                    " fifth taxable period since the constitution: record the constitution date"
                    " if the company is younger.",
                    remuneration=sme_check.director_remuneration,
                    threshold=sme_check.threshold,
                    shortfall=sme_check.shortfall,
                )
            )

    # Art. 218 majoration: a supplement to the tax, computed by
    # the filer from Cadre X — so its own gaps (no rate on file, an undated
    # payment) belong in the return's warnings, not only in the engine.
    if fiscal.va_majoration:
        warnings.extend(fiscal.va_majoration.warnings)

    # Cross-check: Cadre I result should match P&L net result
    cross_check_diff = (cadre_i.result_of_period - pnl.net_result).quantize(_Q)
    cross_check_ok = abs(cross_check_diff) < Decimal("0.05")
    if cross_check_ok:
        cross_check_detail = M_("Cadre I result matches P&L net result")
    else:
        cross_check_detail = M_(
            "Cadre I result ({cadre}) differs from P&L net result ({pnl}) by {difference}",
            cadre=cadre_i.result_of_period,
            pnl=pnl.net_result,
            difference=cross_check_diff,
        )
        warnings.append(cross_check_detail)

    return TaxReturn(
        year=year,
        assessment_year=closing.assessment_year(year),
        cadre_i=cadre_i,
        cadre_iii=cadre_iii,
        cadre_vi=cadre_vi,
        cadre_vii=cadre_vii,
        cadre_viii=cadre_viii,
        pnl_net_result=pnl.net_result,
        cross_check_ok=cross_check_ok,
        cross_check_detail=cross_check_detail,
        sme_remuneration=sme_check,
        warnings=warnings,
        fiscal_tax=fiscal,
    )


# ---------------------------------------------------------------------------
# Filing data persistence (same pattern as bnb.py)
# ---------------------------------------------------------------------------


SMALL_COMPANY_SECTION = "small_company"


def load_small_company(conn: Connection, year: int) -> bool | None:
    """Per-year *petite société* decision (art. 1:24 CSA), or None if never assessed.

    ⛔ **This is NOT** :func:`load_sme_rate`, and must never be gated on it or on
    ``company_info.is_sme``. Three adjacent yes/no records answer three
    different questions, and they can diverge:

    * **art. 1:24 CSA** (here) — the size test: staff, turnover and
      balance-sheet total, more than one criterion exceeded, assessed on a
      consolidated basis for related companies. It gates the **ordinary column
      of the investment deduction** (art. 201 §1 1°; a company outside it
      deducts 0 %) and the 275U.
    * **art. 215 al. 3** (``sme_rate``) — the reduced-rate test: art. 1:24
      *plus* the exclusions of al. 3, the director-remuneration floor among
      them. A company without payroll separates the two: it can fail the floor
      and still be a petite société.
    * **art. 218 §2** — the majoration exemption, whose own docs already carry
      this warning.

    None means never assessed. It changes **no figure** — the ordinary column
    is computed exactly as before — but it is not silently "yes" either: the
    275U writer refuses to emit a return while the condition behind its only
    column is an assumption.
    """
    data = load_biztax_filing_data(conn, year, SMALL_COMPANY_SECTION)
    if not data:
        return None
    raw = data.get("applies")
    if raw in (None, ""):
        raise ValueError(f"small_company for year {year} has no 'applies' value")
    # Strict like sme_rate: an unrecognised value must not read as a silent
    # "no", because "no" means a 0 % ordinary deduction.
    return strict_flag(raw, f"small_company 'applies' for year {year}")


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_small_company(
    conn: Connection,
    year: int,
    *,
    applies: bool,
    basis: str,
    note: str = "",
) -> None:
    """Record the art. 1:24 CSA size decision for ``year``.

    A declaration input, so it is locked once the year's BizTax return is
    filed. ``basis`` is mandatory: the test turns on figures (staff, turnover,
    balance-sheet total, and the consolidation of related companies) that the
    books only partly answer, so the ground has to be written down.
    """
    from komptine.year_close import check_biztax_not_filed

    check_biztax_not_filed(conn, year)
    ground = str(basis).strip()
    if not ground:
        raise ValueError(
            "small_company requires a basis (which criteria were exceeded, on what figures)"
        )
    payload = {"applies": "1" if applies else "0", "basis": ground, "note": str(note or "")}
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, SMALL_COMPANY_SECTION, json.dumps(payload)),
    )


def record_small_company(
    conn: Connection,
    year: int,
    *,
    applies: bool,
    basis: str,
    username: str,
    note: str = "",
) -> None:
    """:func:`save_small_company`, audited — what the CLI and the API write through."""
    from komptine.audit import log_audit

    who = str(username).strip()
    if not who:
        raise ValueError("small_company requires a username")
    old = load_biztax_filing_data(conn, year, SMALL_COMPANY_SECTION)
    save_small_company(conn, year, applies=applies, basis=basis, note=note)
    new = load_biztax_filing_data(conn, year, SMALL_COMPANY_SECTION)
    log_audit(
        conn,
        who,
        "update",
        "biztax_filing",
        f"{year}:small_company",
        {"small_company": {"old": old or None, "new": new}},
    )


LINKED_COMPANIES_SECTION = "linked_companies"


def normalize_enterprise_number(raw: str) -> str:
    """``0123.456.789`` from any spelling (``BE0123456789``, ``123456789``…).

    Raises on anything that is not a 10-digit Belgian enterprise number (a
    9-digit legacy number gets its leading 0 back).
    """
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 9:
        digits = "0" + digits
    if len(digits) != 10:
        raise ValueError(f"not a Belgian enterprise number: {raw!r}")
    return f"{digits[:4]}.{digits[4:7]}.{digits[7:]}"


@dataclass(frozen=True)
class LinkedCompanies:
    """The recorded answer to code 1871: is the company linked (art. 1:20 CSA)?

    When it is, art. 1:24 §6 CSA assesses the size criteria on a consolidated
    basis, so the fill sheet declares 1872/1873/1874 summed over the linked
    companies named here (by enterprise number — the one identifier both
    databases carry).
    """

    linked: bool
    enterprise_numbers: tuple[str, ...]
    basis: str


def load_linked_companies(conn: Connection, year: int) -> LinkedCompanies | None:
    """The 1871 decision for ``year``, or None when never recorded.

    Like ``small_company``: komptine cannot derive it (art. 1:20 turns on
    control and consortium facts outside the ledger), so no row means the
    fill sheet leaves 1871 to be answered by hand.
    """
    data = load_biztax_filing_data(conn, year, LINKED_COMPANIES_SECTION)
    if not data:
        return None
    linked = strict_flag(data["linked"], f"linked_companies 'linked' for year {year}")
    numbers = tuple(normalize_enterprise_number(n) for n in data["enterprise_numbers"])
    if linked and not numbers:
        raise ValueError(f"linked_companies for year {year} is linked but names no company")
    return LinkedCompanies(linked=linked, enterprise_numbers=numbers, basis=data["basis"])


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_linked_companies(
    conn: Connection,
    year: int,
    *,
    linked: bool,
    enterprise_numbers: list[str],
    basis: str,
    username: str,
) -> LinkedCompanies:
    """Record the 1871 answer (art. 1:20 CSA) for ``year``, audited.

    ``basis`` is mandatory (which link — control, consortium — on what
    facts), and so is ``username``. A linked company must name the companies
    it is linked to; an unlinked one must name none. Locked once the year's
    BizTax return is filed, like every declaration input.
    """
    from komptine.audit import log_audit
    from komptine.year_close import check_biztax_not_filed

    who = str(username).strip()
    if not who:
        raise ValueError("linked_companies requires a username")
    ground = str(basis).strip()
    if not ground:
        raise ValueError(
            "linked_companies requires a basis (which link under art. 1:20 CSA, on what facts)"
        )
    numbers = tuple(dict.fromkeys(normalize_enterprise_number(n) for n in enterprise_numbers))
    if linked and not numbers:
        raise ValueError("a linked company must name the companies it is linked to")
    if not linked and numbers:
        raise ValueError("an unlinked company names no linked company")
    check_biztax_not_filed(conn, year)
    previous = load_biztax_filing_data(conn, year, LINKED_COMPANIES_SECTION)
    payload = {
        "linked": "1" if linked else "0",
        "enterprise_numbers": list(numbers),
        "basis": ground,
    }
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, LINKED_COMPANIES_SECTION, json.dumps(payload)),
    )
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "biztax_filing_data",
        f"{year}/{LINKED_COMPANIES_SECTION}",
        {"data": {"old": previous, "new": payload}},
    )
    return LinkedCompanies(linked=linked, enterprise_numbers=numbers, basis=ground)


def clear_linked_companies(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, LINKED_COMPANIES_SECTION, username=username, reason=reason)


SME_RATE_SECTION = "sme_rate"


def load_sme_rate(conn: Connection, year: int) -> bool | None:
    """Per-year SME reduced-rate decision, or None when never assessed.

    art. 215 CIR92 grants 20% on the first EUR 100,000 to a *petite société*
    that none of the exclusions of al. 3 reaches: participations exceeding 50% of
    the revalued paid-up capital and reserves (1°); half or more of the shares held
    by other companies (2°); no director paid the minimum of the assessment year —
    or, where the taxable result is lower, at least that result (4°, see
    :func:`check_sme_remuneration`); and from assessment year 2027, flat-rate
    benefits in kind above 20 % of the directors' total remuneration (5°, art. 2
    §1, 25°).  The remuneration test applies from the fifth taxable period since
    the company's constitution.

    Those conditions are assessed **per year** and most of their inputs are
    not derivable from the books (shareholding, group structure), which is
    why this is a recorded decision rather than a computation.  None falls
    back to the company-wide ``company_info.is_sme`` flag, so a database
    with no rows here behaves exactly as before.
    """
    data = load_biztax_filing_data(conn, year, SME_RATE_SECTION)
    if not data:
        return None
    raw = data.get("applies")
    if raw in (None, ""):
        raise ValueError(f"sme_rate for year {year} has no 'applies' value")
    # Strict, not ``truthy_flag``: an unrecognised value must not read as a
    # silent "no" — this decides the tax rate.
    return strict_flag(raw, f"sme_rate 'applies' for year {year}")


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_sme_rate(
    conn: Connection,
    year: int,
    *,
    applies: bool,
    basis: str,
    note: str = "",
) -> None:
    """Record the SME reduced-rate decision for ``year``.

    Unlike ``enrolled_tax``, this IS a declaration input, so it is locked
    once the year's BizTax return is filed.  ``basis`` is mandatory: the rate
    the tax is computed at rests on it, so its ground is written down.
    """
    from komptine.year_close import check_biztax_not_filed

    check_biztax_not_filed(conn, year)
    ground = str(basis).strip()
    if not ground:
        raise ValueError("sme_rate requires a basis (why the rate does or does not apply)")
    payload = {"applies": "1" if applies else "0", "basis": ground, "note": str(note or "")}
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, SME_RATE_SECTION, json.dumps(payload)),
    )


def clear_sme_rate(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, SME_RATE_SECTION, username=username, reason=reason)


VA_MAJORATION_SECTION = "va_majoration"


@dataclass(frozen=True)
class VaMajorationSetting:
    """Per-exercise parameters of the art. 218 majoration."""

    year: int
    rate: Decimal
    basis: str
    exempt: bool
    exempt_basis: str
    note: str

    @property
    def rate_pct(self) -> Decimal:
        return (self.rate * 100).quantize(_Q)


def _va_setting_from_data(year: int, data: dict | None) -> VaMajorationSetting | None:
    """Validate a stored ``va_majoration`` section. Fails loud, like the rate itself."""
    if not data:
        return None
    raw_rate = data.get("rate_pct")
    if raw_rate in (None, ""):
        raise ValueError(f"va_majoration for year {year} has no rate_pct")
    try:
        rate_pct = Decimal(str(raw_rate).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid va_majoration rate_pct {raw_rate!r} for year {year}") from exc
    if not ZERO <= rate_pct <= Decimal("100"):
        raise ValueError(f"va_majoration rate_pct {rate_pct} for year {year} is out of range")
    basis = str(data.get("basis") or "").strip()
    if not basis:
        raise ValueError(f"va_majoration for year {year} has no basis")
    exempt = truthy_flag(data.get("exempt"))
    exempt_basis = str(data.get("exempt_basis") or "").strip()
    if exempt and not exempt_basis:
        raise ValueError(f"va_majoration for year {year} is exempt without a basis")
    return VaMajorationSetting(
        year=year,
        rate=rate_pct / 100,
        basis=basis,
        exempt=exempt,
        exempt_basis=exempt_basis,
        note=str(data.get("note") or ""),
    )


def load_va_majoration_setting(conn: Connection, year: int) -> VaMajorationSetting | None:
    """Load the art. 218 majoration parameters for ``year``, or None.

    None = no row = **no majoration computed** (with a warning where tax is
    due).  The rate is a national parameter of the accounting year — 6,75 %
    for 2021–2023, 9 % for 2024, 6,75 % for 2025–2026 — but it is stored per
    company DB rather than hard-coded so that a long or shifted exercise, or
    a rate correction, is a data change and not a code change.
    """
    return _va_setting_from_data(year, load_biztax_filing_data(conn, year, VA_MAJORATION_SECTION))


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_va_majoration(
    conn: Connection,
    year: int,
    *,
    rate_pct: Decimal | str,
    basis: str,
    exempt: bool = False,
    exempt_basis: str = "",
    note: str = "",
) -> None:
    """Record ``year``'s majoration rate, and optionally its art. 218 §2 exemption.

    Filed-lock guarded like every other input to the exercise's tax.

    **The exemption is guarded by the derived window.**  Setting ``exempt``
    requires ``company_info.constitution_date`` AND that the exercise really
    is one of the first three accounting periods from it — so the flag
    cannot be copied forward into the fourth period, which is precisely the
    mistake that would silently drop a real liability.  The art. 1:24 CSA
    size condition is the human half of the test and must be stated in
    ``exempt_basis``: nothing in the books establishes it.
    """
    from komptine.year_close import check_biztax_not_filed

    check_biztax_not_filed(conn, year)
    ground = str(basis).strip()
    if not ground:
        raise ValueError("va_majoration requires a basis (where the rate comes from)")
    try:
        rate = Decimal(str(rate_pct).strip().replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid va_majoration rate_pct {rate_pct!r}") from exc
    if not ZERO <= rate <= Decimal("100"):
        raise ValueError(f"va_majoration rate_pct {rate} is out of range (expected a percentage)")
    exempt_ground = str(exempt_basis).strip()
    if exempt:
        if not exempt_ground:
            raise ValueError(
                "An art. 218 §2 exemption requires a basis — the art. 1:24 CSA size "
                "condition is not derivable from the books"
            )
        window = art218_exemption_window(conn, year)
        if not window.within:
            raise ValueError(
                f"Exercise {year} is outside the art. 218 §2 three-period window: {window.detail}"
            )
    payload = {
        "rate_pct": str(rate),
        "basis": ground,
        "exempt": "1" if exempt else "0",
        "exempt_basis": exempt_ground,
        "note": str(note or ""),
    }
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, VA_MAJORATION_SECTION, json.dumps(payload)),
    )


def clear_va_majoration(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, VA_MAJORATION_SECTION, username=username, reason=reason)


ENROLLED_TAX_SECTION = "enrolled_tax"

LOSS_DEDUCTION_SECTION = "loss_deduction"
# Declared opening fiscal-loss stock of the FIRST komptine exercise — the code
# 1730 of the last return filed outside komptine. No row = the OUV-141
# accounting anchor (byte-identical default). Dedicated writers
# save_opening_fiscal_losses / clear_opening_fiscal_losses.
OPENING_LOSSES_SECTION = "opening_losses"


@dataclass(frozen=True)
class LossDeductionBlock:
    """Per-year record of whether the prior-loss deduction may be applied.

    Art. 206/3 §1 CIR92 (ex art. 207, al. 7, renumbered by the loi du
    21.01.2022) carves out of the result « les éléments sur lesquels aucune
    des déductions déterminées aux articles 199 à 206, 536 et 543, ou
    compensation avec la perte de la période imposable ne peuvent être
    opérées », among them the portion that is the object of a rectification
    of the return or of an imposition d'office for which an accroissement of
    **10 % or more is effectively applied** (art. 444 CIR92).  For a full
    taxation d'office of a non-filed year, that portion IS the whole result,
    which is the case this flag models; komptine therefore bars the deduction on
    the entire fiscal result and does not attempt to isolate a "supplement".

    **The whole perimeter is barred, not just the losses.**
    ``compute_fiscal_tax`` reads this flag *first*, before any
    deduction: a blocked exercise takes no libéralités (art. 199–200) and no
    investment deduction (art. 201), so the taxable base is the full
    ``pretax_result + non_tax_dna``.  The art. 201 leg lives in
    :func:`compute_cadre_vi` so the engine, the Cadre VI display and the fill
    sheet cannot disagree.  Barred, never destroyed: each pool with a
    carryforward rolls forward intact, which *enlarges* later exercises; a
    libéralité has no carryforward and is simply lost.

    ⛔ Do NOT restate the barred perimeter as "prior-loss carryforward, DRD
    carryforward, investment-deduction carryforward, DCR" — that is the
    art. 207 §5 *corbeille*, a different rule.  See ``design/biztax.md``.

    Deliberately an **explicit per-year flag**.  komptine models no
    accroissement (art. 444 is the administration's sanction on enrolment, not
    a declaration figure), so
    there is nothing to derive the block from: whether one was *effectively
    applied*, and at ≥10 %, is a fact read off the assessment and recorded
    here by hand — together with the ``basis`` that justifies it.  It is not
    read from the AER register either: no assessment feeds the computation;
    setting this flag is the filer's own legal reading of the declaration for
    that exercise, and a réclamation or a
    good-faith waiver dropping the accroissement lifts it.

    ``blocked`` false records a deliberate "checked, not blocked" finding;
    no row at all means the same thing by default.
    """

    blocked: bool
    basis: str
    reference: str = ""
    note: str = ""


@dataclass(frozen=True)
class EnrolledTax:
    """An enrolled assessment (avertissement-extrait de rôle) for a year.

    Register data ONLY — no report consumes it.  ``amount`` is
    the enrolled figure; ``borne_amount`` overrides it when the sum actually
    borne differs (e.g. a partial restitution), because the write-off overlay
    must be sized on what was definitively borne, not on the AER's face
    value.  ``dispatch_date`` (date d'envoi / verzendingsdatum) is what the
    réclamation delay runs from; ``contested`` marks a réclamation as
    introduced, which suspends forclusion.
    """

    amount: Decimal
    reference: str
    note: str = ""
    dispatch_date: str | None = None
    contested: bool = False
    borne_amount: Decimal | None = None


# Réclamation delay: one year from the THIRD WORKING DAY following the date
# of dispatch of the avertissement-extrait de rôle (art. 371 CIR92, as
# amended by the law of 20.11.2022 — six months for assessments enrolled
# before 01.01.2023).  Belgian public holidays are deliberately NOT modelled:
# skipping them would push the deadline later, so ignoring them keeps the
# computed date conservative (never later than the real one).
_RECLAMATION_YEARS = 1


def reclamation_deadline(dispatch_date: str) -> datetime.date:
    """Deadline to introduce a réclamation against an AER dispatched that day.

    ``dispatch_date`` is an ISO date (the letter's date, e.g. "Ville, le 2
    mars 2000" → ``2000-03-02``).  Counts three working days (Mon–Fri), then
    adds one year.
    """
    day = datetime.date.fromisoformat(dispatch_date)
    counted = 0
    while counted < 3:
        day += datetime.timedelta(days=1)
        if day.weekday() < 5:
            counted += 1
    try:
        return day.replace(year=day.year + _RECLAMATION_YEARS)
    except ValueError:  # 29 February
        return day.replace(month=2, day=28, year=day.year + _RECLAMATION_YEARS)


def aer_status(aer: EnrolledTax | None, *, today: datetime.date) -> str:
    """Where an AER stands: ``none``/``unknown``/``contested``/``open``/``lapsed``.

    ``unknown`` = registered but with no dispatch date, so forclusion cannot
    be computed — deliberately not guessed from the exécutoire date, which
    is NOT what art. 371 runs from.  ``lapsed`` is the only state that calls
    for a write-off overlay.
    """
    if aer is None:
        return "none"
    if aer.contested:
        return "contested"
    if not aer.dispatch_date:
        return "unknown"
    return "open" if today <= reclamation_deadline(aer.dispatch_date) else "lapsed"


def write_off_due(
    recognized_total: Decimal,
    aer: EnrolledTax | None,
    *,
    today: datetime.date,
) -> Decimal | None:
    """Overlay a lapsed AER calls for, or None when none is due.

    = (amount definitively borne) − (the full recognized liability).  The
    liability to size against is :attr:`FiscalTax.total_with_majoration` —
    ISoc *plus* the art. 218 majoration — because that is what the 670/450
    provision carries: sizing against the ISoc alone would
    charge the exercise's own majoration twice (once in the provision, once
    in 671) and leave a phantom 450 with no 412 ever netting it.  Returned
    only for a ``lapsed`` AER: while the delay runs, or while a réclamation
    is pending, nothing is recognised.  A non-positive result yields None —
    the administration assessing LESS than komptine computes is not a charge to
    book.
    """
    if aer_status(aer, today=today) != "lapsed":
        return None
    borne = aer.borne_amount if aer.borne_amount is not None else aer.amount
    delta = (borne - recognized_total).quantize(_Q)
    return delta if delta > ZERO else None


def load_enrolled_tax(conn: Connection, year: int) -> EnrolledTax | None:
    """Load the AER register entry for ``year``, or None.

    Raises on a malformed stored section (missing/invalid amount, empty
    reference, unparseable date) — the writers validate, so a bad row means a
    manual DB edit and must surface loudly.
    """
    data = load_biztax_filing_data(conn, year, ENROLLED_TAX_SECTION)
    if not data:
        return None
    raw = data.get("amount")
    if raw in (None, ""):
        raise ValueError(f"enrolled_tax for year {year} has no amount")
    try:
        amount = Decimal(str(raw)).quantize(_Q)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid enrolled_tax amount {raw!r} for year {year}") from exc
    if amount < ZERO:
        raise ValueError(f"enrolled_tax amount {amount} for year {year} is negative")
    reference = str(data.get("reference") or "").strip()
    if not reference:
        raise ValueError(f"enrolled_tax for year {year} has no reference")
    raw_borne = data.get("borne_amount")
    borne = None
    if raw_borne not in (None, ""):
        try:
            borne = Decimal(str(raw_borne)).quantize(_Q)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid enrolled_tax borne_amount {raw_borne!r}") from exc
        if borne < ZERO:
            raise ValueError(f"enrolled_tax borne_amount {borne} for year {year} is negative")
    dispatch = str(data.get("dispatch_date") or "").strip() or None
    if dispatch is not None:
        datetime.date.fromisoformat(dispatch)  # fail loudly on a malformed date
    return EnrolledTax(
        amount=amount,
        reference=reference,
        note=str(data.get("note") or ""),
        dispatch_date=dispatch,
        contested=truthy_flag(data.get("contested")),
        borne_amount=borne,
    )


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def save_enrolled_tax(
    conn: Connection,
    year: int,
    *,
    amount: Decimal | str,
    reference: str,
    note: str = "",
    dispatch_date: str | None = None,
    contested: bool = False,
    borne_amount: Decimal | str | None = None,
) -> None:
    """Record the enrolled assessment (avertissement-extrait de rôle) for a year.

    Deliberately NOT guarded by ``check_biztax_not_filed``: the filing lock
    freezes what the company declared, while the enrolled amount records what
    the administration assessed — which by nature arrives after the filing
    (or without one, taxation d'office).  Pure register data: no report
    consumes it.  ``dispatch_date`` drives the art. 371
    réclamation deadline; ``borne_amount`` sizes the write-off overlay when
    the sum actually borne differs from the enrolled figure.
    """
    require_corporate(conn)
    try:
        amt = Decimal(str(amount)).quantize(_Q)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid enrolled_tax amount {amount!r}") from exc
    if amt < ZERO:
        raise ValueError(f"enrolled_tax amount {amt} is negative")
    ref = str(reference).strip()
    if not ref:
        raise ValueError("enrolled_tax requires the avertissement-extrait de rôle reference")
    payload: dict[str, object] = {"amount": str(amt), "reference": ref, "note": str(note or "")}
    if dispatch_date:
        datetime.date.fromisoformat(str(dispatch_date))  # validate, fail loudly
        payload["dispatch_date"] = str(dispatch_date)
    if truthy_flag(contested):
        payload["contested"] = True
    if borne_amount is not None and str(borne_amount) != "":
        try:
            borne = Decimal(str(borne_amount)).quantize(_Q)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid enrolled_tax borne_amount {borne_amount!r}") from exc
        if borne < ZERO:
            raise ValueError(f"enrolled_tax borne_amount {borne} is negative")
        payload["borne_amount"] = str(borne)
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, ENROLLED_TAX_SECTION, json.dumps(payload)),
    )


def clear_enrolled_tax(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, ENROLLED_TAX_SECTION, username=username, reason=reason)


# The write-off overlay's two legs.  671 — Impôts belges sur le
# résultat, suppléments: exactly what a lapsed AER's excess is, a supplement of
# tax on a prior exercise, non-deductible in full (art. 198 §1 1° CIR92 —
# carried at 0 % in vat.DNA_INCOME_DEDUCTIBILITY so the fiscal base is
# invariant to the posting).  412 — Impôts et versements anticipés: where the
# books commonly put every SPF ISoc cash movement (payments debit,
# restitutions credit), so the write-off nets the lost excess off the same
# account and the residual 412 stays interpretable as "paid, still creditable
# against the computed liability".  An enrolled excess
# never paid shows up as a NET CREDIT on 412 — a payable by presentation —
# rather than a posted 450, keeping all enrolled-article cash truth on one
# account (the derived 450 carries only the computed provision).
TAX_WRITE_OFF_EXPENSE_ACCOUNT = "671"
TAX_WRITE_OFF_COUNTERPART_ACCOUNT = "412"


@dataclass(frozen=True)
class TaxWriteOff:
    """A booked write-off overlay row — the charge a lapsed AER called for.

    The sizing figures are FROZEN at posting time (a later register edit
    cannot silently disagree with the booked entry); ``entry_id`` is the OD
    entry this row owns, created and deleted together with it.
    """

    id: int
    year: int
    aer_reference: str
    enrolled_amount: Decimal
    borne_amount: Decimal | None
    # The full recognized liability the due was sized against — ISoc + art.
    # 218 majoration (``FiscalTax.total_with_majoration``), matching the
    # 670/450 provision.  A row sized against the bare ISoc holds the same
    # figure whenever the year's majoration is zero.
    computed_total: Decimal
    amount: Decimal
    entry_id: int
    booked_year: int
    basis: str
    created_by: str
    created_at: str


def load_tax_write_off(conn: Connection, year: int) -> TaxWriteOff | None:
    """Load the booked write-off for ``year``, or None.

    Tolerates the table being absent on the READ side only,
    so dashboards keep rendering; the writers fail loudly instead.
    """
    try:
        row = conn.execute("SELECT * FROM tax_write_offs WHERE year = ?", (year,)).fetchone()
    except OperationalError:
        return None
    if row is None:
        return None
    return TaxWriteOff(
        id=row["id"],
        year=row["year"],
        aer_reference=row["aer_reference"],
        enrolled_amount=Decimal(row["enrolled_amount"]),
        borne_amount=Decimal(row["borne_amount"]) if row["borne_amount"] is not None else None,
        computed_total=Decimal(row["computed_total"]),
        amount=Decimal(row["amount"]),
        entry_id=row["entry_id"],
        booked_year=row["booked_year"],
        basis=row["basis"],
        created_by=row["created_by"],
        created_at=row["created_at"],
    )


def post_tax_write_off(
    conn: Connection,
    year: int,
    *,
    username: str,
    basis: str,
    booked_year: int | None = None,
    today: datetime.date | None = None,
) -> TaxWriteOff:
    """Book the write-off overlay a lapsed AER calls for.

    NOT a hand-typed OD: the amount is recomputed here from the enrolled-tax
    register and the fiscal engine — ``write_off_due()`` — never trusted from
    the caller, and the register row owns the entry it creates.  Refuses:

    - an AER that is not ``lapsed`` (open / contested / unknown / none) —
      nothing is recognised while the delay runs or a réclamation is pending;
    - a year that already has a write-off (idempotent, no double-booking);
    - an empty ``basis`` or ``username`` (no-silent-defaults);
    - a year where nothing is due (borne ≤ computed — the administration
      assessing LESS than komptine computes is not a charge to book).

    The charge lands in ``booked_year`` — default: the exercise in which the
    réclamation window lapsed, the prudence trigger; the OD
    entry is dated the forclusion day itself (or 31/12 of an override year).
    Debit 671, credit 412 — see the account constants above.  Audit-logged;
    commits.
    """
    from komptine.audit import log_audit
    from komptine.journal import JournalEntryLine, create_journal_entry

    require_corporate(conn)
    username = str(username or "").strip()
    if not username:
        raise ValueError("post_tax_write_off requires a username")
    basis = str(basis or "").strip()
    if not basis:
        raise ValueError("A tax write-off requires a basis: why is the loss definitive?")

    existing = conn.execute("SELECT * FROM tax_write_offs WHERE year = ?", (year,)).fetchone()
    if existing is not None:
        raise ValueError(
            f"A tax write-off for {year} is already booked "
            f"(entry #{existing['entry_id']}, {existing['amount']} EUR) — "
            "delete it first if it must be re-sized"
        )

    if today is None:
        today = datetime.date.today()

    aer = load_enrolled_tax(conn, year)
    status = aer_status(aer, today=today)
    if status != "lapsed":
        raise ValueError(
            f"No write-off can be recognised for {year}: the AER status is "
            f"'{status}' — only a lapsed réclamation window makes the excess "
            "definitive (art. 371 CIR92)"
        )

    fiscal = compute_fiscal_tax(conn, year)
    due = write_off_due(fiscal.total_with_majoration, aer, today=today)
    if due is None:
        raise ValueError(
            f"Nothing is due for {year}: the amount borne does not exceed the "
            f"recognized liability ({fiscal.total_with_majoration} EUR, "
            "ISoc + majoration art. 218)"
        )

    deadline = reclamation_deadline(aer.dispatch_date)
    closing = load_closing(conn)
    deadline_exercise = closing.year_of(deadline.isoformat())
    if booked_year is None:
        booked_year = deadline_exercise
    entry_date = (
        deadline.isoformat() if booked_year == deadline_exercise else closing.end(booked_year)
    )

    description = (
        f"Write-off excédent {aer.reference} — forclos {deadline.isoformat()} (art. 371 CIR92)"
    )
    entry_id = create_journal_entry(
        conn,
        entry_date,
        "OD",
        description,
        [
            JournalEntryLine(
                account_code=TAX_WRITE_OFF_EXPENSE_ACCOUNT, debit=due, credit=Decimal("0")
            ),
            JournalEntryLine(
                account_code=TAX_WRITE_OFF_COUNTERPART_ACCOUNT, debit=Decimal("0"), credit=due
            ),
        ],
    )

    conn.execute(
        "INSERT INTO tax_write_offs "
        "(year, aer_reference, enrolled_amount, borne_amount, computed_total, "
        " amount, entry_id, booked_year, basis, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            year,
            aer.reference,
            str(aer.amount),
            str(aer.borne_amount) if aer.borne_amount is not None else None,
            str(fiscal.total_with_majoration),
            str(due),
            entry_id,
            booked_year,
            basis,
            username,
        ),
    )
    log_audit(
        conn,
        username,
        "create",
        "tax_write_off",
        str(year),
        {
            "amount": str(due),
            "aer_reference": aer.reference,
            "entry_id": entry_id,
            "booked_year": booked_year,
            "basis": basis,
        },
    )
    conn.commit()
    result = load_tax_write_off(conn, year)
    assert result is not None  # just inserted
    return result


def delete_tax_write_off(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Reverse a booked write-off: register row and OD entry together.

    Mirrors ``delete_accrual`` — the row is removed first (the FK points at
    the entry), then the entry is hard-deleted with its snapshot into
    ``entry_deletions``.  Audit-logged; commits.
    """
    from komptine.audit import log_audit
    from komptine.journal import delete_journal_entry

    require_corporate(conn)
    username = str(username or "").strip()
    if not username:
        raise ValueError("delete_tax_write_off requires a username")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("delete_tax_write_off requires a reason")

    row = load_tax_write_off(conn, year)
    if row is None:
        raise ValueError(f"No tax write-off is booked for {year}")

    conn.execute("DELETE FROM tax_write_offs WHERE year = ?", (year,))
    delete_journal_entry(
        conn,
        row.entry_id,
        reason=f"Tax write-off {year} deleted: {reason}",
        deleted_by=username,
    )
    log_audit(
        conn,
        username,
        "delete",
        "tax_write_off",
        str(year),
        {
            "amount": str(row.amount),
            "aer_reference": row.aer_reference,
            "entry_id": row.entry_id,
            "booked_year": row.booked_year,
            "basis": row.basis,
            "reason": reason,
        },
    )
    conn.commit()


def load_loss_deduction_block(conn: Connection, year: int) -> LossDeductionBlock | None:
    """Load the art. 206/3 §1 deduction-block flag for ``year``, or None.

    None = no row = **not blocked**, so a database with zero rows computes
    exactly as it does without the flag.  A stored row with ``blocked`` true
    but no ``basis`` raises: a block with no stated ground is indistinguishable
    from an accident, and it changes the taxable base.
    """
    data = load_biztax_filing_data(conn, year, LOSS_DEDUCTION_SECTION)
    if not data:
        return None
    blocked = truthy_flag(data.get("blocked"))
    basis = str(data.get("basis") or "").strip()
    if blocked and not basis:
        raise ValueError(f"loss_deduction for year {year} is blocked without a basis")
    return LossDeductionBlock(
        blocked=blocked,
        basis=basis,
        reference=str(data.get("reference") or ""),
        note=str(data.get("note") or ""),
    )


LIBERALITES_SECTION = "liberalites"

# Art. 200 CIR92 — the déduction des libéralités is capped at 5 % of the
# fiscal result (before the deduction itself) and at €500,000 per period.
LIBERALITES_RATE_CAP = Decimal("0.05")
LIBERALITES_ABS_CAP = Decimal("500000")


@dataclass(frozen=True)
class LiberalitesRecord:
    """Per-exercise record of certified gifts eligible for the art. 200 deduction.

    ``amount`` is the certified total (the sum of the attests 281.71 held for
    the exercise, art. 145/33 §1, 2° via art. 199 CIR92); ``basis`` names the
    attest(s) it rests on and is mandatory — the deduction exists only while
    the attest can be produced, so an amount with no stated attest is
    indistinguishable from a guess.  The engine applies the art. 200 caps at
    read time; the record carries the certified figure, never the capped one.
    """

    amount: Decimal
    basis: str
    note: str


def load_liberalites(conn: Connection, year: int) -> LiberalitesRecord | None:
    """Load the certified-gifts record for ``year``, or None.

    None = no row = **no deduction claimed**, so a database with zero rows
    computes exactly as before.  A stored row without a basis or with a
    non-positive amount raises: both change the taxable base silently.
    """
    data = load_biztax_filing_data(conn, year, LIBERALITES_SECTION)
    if not data:
        return None
    basis = str(data.get("basis") or "").strip()
    if not basis:
        raise ValueError(f"liberalites for year {year} has no basis (attest reference)")
    try:
        amount = Decimal(str(data["amount"])).quantize(_Q)
    except (KeyError, ArithmeticError) as exc:
        raise ValueError(f"liberalites for year {year}: bad amount {data.get('amount')!r}") from exc
    if amount <= ZERO:
        raise ValueError(f"liberalites for year {year}: amount must be positive, got {amount}")
    return LiberalitesRecord(amount=amount, basis=basis, note=str(data.get("note") or ""))


def save_liberalites(
    conn: Connection,
    year: int,
    *,
    amount: Decimal | str,
    basis: str,
    note: str = "",
) -> None:
    """Record ``year``'s certified gifts for the art. 199–200 deduction.

    Guarded by the BizTax filed lock (the record moves the taxable base).
    ``basis`` is mandatory and must name the attest(s) 281.71 — e.g.
    ``"attest 281.71 n°1/2023 Exemple ASBL"``.  The stored amount is the
    certified total; the 5 % / €500k caps are applied by the engine at read
    time so the record never goes stale against a moving base.
    """
    basis_text = str(basis or "").strip()
    if not basis_text:
        raise ValueError("liberalites requires a basis naming the attest 281.71")
    try:
        amt = Decimal(str(amount)).quantize(_Q)
    except ArithmeticError as exc:
        raise ValueError(f"liberalites: bad amount {amount!r}") from exc
    if amt <= ZERO:
        raise ValueError(f"liberalites: amount must be positive, got {amt}")
    save_biztax_filing_data(
        conn,
        year,
        LIBERALITES_SECTION,
        {"amount": str(amt), "basis": basis_text, "note": str(note or "")},
        _allow_dedicated_section=True,
    )


def clear_liberalites(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, LIBERALITES_SECTION, username=username, reason=reason)


CAR_BENEFIT_SECTION = "car_benefit"

#: Art. 198 §1 9° CIR92: the share of a car benefit in kind that is not a
#: deductible charge — 17 %, raised to 40 % when the employer bears fuel costs
#: for the private use (BizTax 1206).
CAR_BENEFIT_DNA_RATE = Decimal("0.17")
CAR_BENEFIT_DNA_RATE_WITH_FUEL = Decimal("0.40")


@dataclass(frozen=True)
class CarBenefit:
    """One calendar year's benefits in kind for private use of company cars.

    ``atn_amount`` is the total car benefit in kind granted in the year, as the
    pay slips and fiches 281.10/281.20 carry it (komptine holds no payroll
    register, so the figure is recorded, never derived); ``employer_pays_fuel``
    says whether the employer bore fuel for that private use, which lifts the
    DNA share from 17 % to 40 %.  ``basis`` is mandatory and names the pay-slip
    evidence: the share moves the taxable base even in a loss year.
    """

    atn_amount: Decimal
    employer_pays_fuel: bool
    basis: str
    note: str
    #: The registered vehicle the benefit is for, when known: art. 66 §3 3°
    #: then takes the benefit out of that car's limited base (1205).
    vehicle_id: str | None = None

    @property
    def rate(self) -> Decimal:
        return CAR_BENEFIT_DNA_RATE_WITH_FUEL if self.employer_pays_fuel else CAR_BENEFIT_DNA_RATE

    @property
    def dna_amount(self) -> Decimal:
        return (self.atn_amount * self.rate).quantize(_Q)


def load_car_benefit(conn: Connection, year: int) -> CarBenefit | None:
    """The car-benefit record of calendar ``year``, or None (= no car benefit).

    A stored row without a basis, a non-positive amount or no fuel answer
    raises: each would move the taxable base silently.
    """
    data = load_biztax_filing_data(conn, year, CAR_BENEFIT_SECTION)
    if not data:
        return None
    basis = str(data.get("basis") or "").strip()
    if not basis:
        raise ValueError(f"car_benefit for year {year} has no basis (pay-slip evidence)")
    try:
        amount = Decimal(str(data["atn_amount"])).quantize(_Q)
    except (KeyError, ArithmeticError) as exc:
        raise ValueError(
            f"car_benefit for year {year}: bad atn_amount {data.get('atn_amount')!r}"
        ) from exc
    if amount <= ZERO:
        raise ValueError(f"car_benefit for year {year}: atn_amount must be positive, got {amount}")
    if "employer_pays_fuel" not in data:
        raise ValueError(f"car_benefit for year {year}: employer_pays_fuel is not answered")
    return CarBenefit(
        atn_amount=amount,
        employer_pays_fuel=strict_flag(
            data["employer_pays_fuel"], f"car_benefit 'employer_pays_fuel' for year {year}"
        ),
        basis=basis,
        note=str(data.get("note") or ""),
        vehicle_id=str(data.get("vehicle_id") or "").strip() or None,
    )


def save_car_benefit(
    conn: Connection,
    year: int,
    *,
    atn_amount: Decimal | str,
    employer_pays_fuel: bool,
    basis: str,
    username: str,
    note: str = "",
    vehicle_id: str | None = None,
) -> None:
    """Record calendar ``year``'s car benefits in kind (the 1206 base), audited.

    Guarded by the BizTax filed lock: the record moves the taxable base.
    ``basis`` is mandatory and must name the pay-slip evidence; ``username``
    is mandatory too — the write is audit-logged with the old and new payload.
    """
    from komptine.audit import log_audit
    from komptine.year_close import check_biztax_not_filed

    check_biztax_not_filed(conn, year)
    who = str(username or "").strip()
    if not who:
        raise ValueError("car_benefit requires a username")
    ground = str(basis or "").strip()
    if not ground:
        raise ValueError("car_benefit requires a basis naming the pay-slip evidence")
    try:
        amt = Decimal(str(atn_amount)).quantize(_Q)
    except ArithmeticError as exc:
        raise ValueError(f"car_benefit: bad atn_amount {atn_amount!r}") from exc
    if amt <= ZERO:
        raise ValueError(f"car_benefit: atn_amount must be positive, got {amt}")
    vid = str(vehicle_id or "").strip() or None
    if vid is not None:
        from komptine.vehicles import get_vehicle

        if get_vehicle(conn, vid) is None:
            raise ValueError(f"car_benefit: vehicle {vid!r} is not in the register")
    payload = {
        "atn_amount": str(amt),
        "employer_pays_fuel": "1" if employer_pays_fuel else "0",
        "basis": ground,
        "note": str(note or ""),
    }
    if vid is not None:
        payload["vehicle_id"] = vid
    previous = load_biztax_filing_data(conn, year, CAR_BENEFIT_SECTION)
    save_biztax_filing_data(conn, year, CAR_BENEFIT_SECTION, payload, _allow_dedicated_section=True)
    log_audit(
        conn,
        who,
        "update" if previous else "create",
        "biztax_filing_data",
        f"{year}/{CAR_BENEFIT_SECTION}",
        {"data": {"old": previous, "new": payload}},
    )


def clear_car_benefit(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, CAR_BENEFIT_SECTION, username=username, reason=reason)


def exercise_car_benefit_dna(
    conn: Connection, exercise_years: tuple[int, ...], end_date: str
) -> Decimal:
    """The 1206 share of an exercise: Σ of its member years' car-benefit records.

    A record is annual, so only a member year the window covers to its closing
    date counts — an open-year running estimate truncated mid-year takes
    no share of a figure it cannot prorate.
    """
    total = ZERO
    closing = load_closing(conn)
    for y in exercise_years:
        if closing.end(y) > end_date:
            continue
        rec = load_car_benefit(conn, y)
        if rec is not None:
            total += rec.dna_amount
    return total.quantize(_Q)


FILED_PROVISION_SECTION = "filed_provision"


@dataclass(frozen=True)
class FiledProvision:
    """The 670/450 tax provision an exercise was DEPOSITED with.

    The synthetic provision is recomputed per exercise on every render, so a later correction to
    the fiscal engine silently rewrites the accounts of years already deposited at the BNB.
    That is wrong twice over: Belgian practice does not restate deposited annual accounts for a
    prior-period error (the catch-up belongs to the exercise of constatation), and a deposit is
    a fact — the figures a reader can pull from the BNB must stay reproducible from komptine.

    This record pins a deposited exercise's provision to what was filed.  It is
    consumed by :func:`komptine.reports.profit_and_loss` **only** — never by
    :func:`compute_fiscal_tax` — so Cadre VIII, the BizTax PDF and the fill
    sheet keep showing komptine's own corrected figure.  The accounting
    provision and the declared tax are different quantities and are allowed to
    differ here; the cumulative difference is carried into the first exercise
    that is not BNB-filed (see ``reports._filed_provision_catchup``).

    ``basis`` is mandatory and names the deposit, e.g.
    ``"déposé BNB réf. <numéro>, exercice <année>"``: pinning an exercise's
    accounts to a number is a statement about a filing, and an amount with no
    stated deposit is indistinguishable from a hand-tuned figure.

    No row = no pin = the computed provision.
    """

    amount: Decimal
    basis: str
    note: str


def load_filed_provision(conn: Connection, year: int) -> FiledProvision | None:
    """Load ``year``'s deposited-provision anchor, or None (= not pinned).

    A stored row without a basis, or with a negative amount, raises: both
    move a deposited year's accounts silently.  Zero is legitimate — a year
    deposited with no tax provision.
    """
    data = load_biztax_filing_data(conn, year, FILED_PROVISION_SECTION)
    if not data:
        return None
    basis = str(data.get("basis") or "").strip()
    if not basis:
        raise ValueError(f"filed_provision for year {year} has no basis naming the deposit")
    try:
        amount = Decimal(str(data["amount"])).quantize(_Q)
    except (KeyError, ArithmeticError) as exc:
        raise ValueError(
            f"filed_provision for year {year}: bad amount {data.get('amount')!r}"
        ) from exc
    if amount < ZERO:
        raise ValueError(f"filed_provision for year {year}: amount must not be negative")
    return FiledProvision(amount=amount, basis=basis, note=str(data.get("note") or ""))


def save_filed_provision(
    conn: Connection,
    year: int,
    *,
    amount: Decimal | str,
    basis: str,
) -> None:
    """Pin ``year``'s accounting provision to the figure it was deposited with.

    Guarded by the BizTax filed lock, like every other recorded decision.
    ``basis`` is mandatory and must name the deposit.
    """
    basis_text = str(basis or "").strip()
    if not basis_text:
        raise ValueError("filed_provision requires a basis naming the deposit")
    try:
        amt = Decimal(str(amount)).quantize(_Q)
    except ArithmeticError as exc:
        raise ValueError(f"filed_provision: bad amount {amount!r}") from exc
    if amt < ZERO:
        raise ValueError(f"filed_provision: amount must not be negative, got {amt}")
    save_biztax_filing_data(
        conn,
        year,
        FILED_PROVISION_SECTION,
        {"amount": str(amt), "basis": basis_text, "note": ""},
        _allow_dedicated_section=True,
    )


def load_all_filed_provisions(conn: Connection) -> dict[int, FiledProvision]:
    """Every deposited-provision anchor on file, keyed by year.

    Tolerates the table being absent (hand-built test schemas), like
    :func:`komptine.vat.load_vat_deductibility_overrides`.
    """
    try:
        rows = conn.execute(
            "SELECT year FROM biztax_filing_data WHERE section_key = ? ORDER BY year",
            (FILED_PROVISION_SECTION,),
        ).fetchall()
    except Exception:
        return {}
    out: dict[int, FiledProvision] = {}
    for row in rows:
        year = int(row["year"])
        rec = load_filed_provision(conn, year)
        if rec is not None:
            out[year] = rec
    return out


def save_loss_deduction_block(
    conn: Connection,
    year: int,
    *,
    blocked: bool,
    basis: str,
    reference: str = "",
    note: str = "",
) -> None:
    """Record whether ``year``'s prior-loss deduction is barred (art. 206/3 §1).

    Guarded by the BizTax filed lock, unlike ``enrolled_tax``: this is a
    statement about the declaration filed, so once the return is filed it
    is frozen with it — withdraw the filing to change it.  ``basis`` is
    mandatory when blocking (e.g. ``"art. 206/3 §1 CIR92"``); ``reference``
    should name the assessment or the decision it rests on.
    """
    basis_text = str(basis or "").strip()
    if blocked and not basis_text:
        raise ValueError("Blocking the loss deduction requires a basis")
    save_biztax_filing_data(
        conn,
        year,
        LOSS_DEDUCTION_SECTION,
        {
            "blocked": bool(blocked),
            "basis": basis_text,
            "reference": str(reference or "").strip(),
            "note": str(note or ""),
        },
        _allow_dedicated_section=True,
    )


def clear_loss_deduction_block(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, LOSS_DEDUCTION_SECTION, username=username, reason=reason)


def _first_exercise_end_year(conn: Connection) -> int | None:
    """End year of the FIRST fiscal exercise komptine holds, or None if empty."""
    first = _first_fiscal_year(conn)
    if first is None:
        return None
    return exercise_for_year(conn, first)[-1]


def load_opening_fiscal_losses(conn: Connection, year: int) -> dict | None:
    """Declared opening fiscal-loss stock for the FIRST komptine exercise.

    Returns ``{"amount": Decimal, "basis": str, "note": str}`` or ``None``
    when no record exists (→ ``compute_fiscal_tax`` falls back to the OUV-141
    accounting anchor).  A stored record without a basis or with a malformed
    or negative amount raises: the figure replaces the anchor for every later
    exercise through the recursion, so a silently-wrong row would move the
    whole pool.
    """
    data = load_biztax_filing_data(conn, year, OPENING_LOSSES_SECTION)
    if data is None:
        return None
    basis = str(data.get("basis") or "").strip()
    if not basis:
        raise ValueError(
            f"stored opening_losses for {year} has no basis — it must name the "
            f"filed declaration (e.g. the code 1730 of the last pre-{display_name()} return)"
        )
    try:
        amount = Decimal(str(data["amount"])).quantize(_Q)
    except (KeyError, InvalidOperation) as exc:
        raise ValueError(f"stored opening_losses for {year}: bad amount {data!r}") from exc
    if amount < ZERO:
        raise ValueError(f"stored opening_losses for {year}: amount must be >= 0, got {amount}")
    return {"amount": amount, "basis": basis, "note": str(data.get("note") or "")}


def save_opening_fiscal_losses(
    conn: Connection,
    year: int,
    *,
    amount,
    basis: str,
) -> None:
    """Record the declared opening fiscal-loss stock of the first komptine exercise.

    The loss-carryforward recursion anchors its first exercise on the OUV 141
    accounting balance — an approximation that ignores the DNA of the
    pre-komptine years (when the last return filed outside komptine carried DNA, its
    code 1730 differs from the accounting carryforward by exactly that
    amount).  This record states the FISCAL figure from the last return
    filed outside komptine; ``basis`` is mandatory and must name that
    declaration.  Guarded by the BizTax filed lock, and refused for any year
    other than the first komptine exercise's end year — stored elsewhere it
    would be silently ignored by the recursion.
    """
    first_end = _first_exercise_end_year(conn)
    if first_end is not None and year != first_end:
        raise ValueError(
            f"opening_losses anchors the FIRST {display_name()} exercise (ending {first_end}), "
            f"not {year} — later exercises derive their opening from the recursion"
        )
    basis_text = str(basis or "").strip()
    if not basis_text:
        raise ValueError("Recording the opening fiscal losses requires a basis")
    try:
        amount_dec = Decimal(str(amount)).quantize(_Q)
    except InvalidOperation as exc:
        raise ValueError(f"opening_losses: bad amount {amount!r}") from exc
    if amount_dec < ZERO:
        raise ValueError(f"opening_losses: amount must be >= 0, got {amount_dec}")
    save_biztax_filing_data(
        conn,
        year,
        OPENING_LOSSES_SECTION,
        {"amount": str(amount_dec), "basis": basis_text, "note": ""},
        _allow_dedicated_section=True,
    )


def clear_opening_fiscal_losses(conn: Connection, year: int, *, username: str, reason: str) -> None:
    """Clear this decision with an audited reason."""
    _clear_dedicated_section(conn, year, OPENING_LOSSES_SECTION, username=username, reason=reason)


def truthy_flag(raw: object) -> bool:
    """Interpret a stored/posted flag value as a boolean.

    JSON round-trips a real boolean, but an HTML checkbox posts ``"on"`` and
    an absent checkbox posts nothing; ``"false"``/``"0"``/``""`` must all read
    as false rather than as the truthy non-empty strings they are.
    """
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "on", "yes")
    return bool(raw)


_TRUE_WORDS = ("1", "true", "on", "yes")
_FALSE_WORDS = ("0", "false", "off", "no", "")


def strict_flag(raw: object, label: str) -> bool:
    """Interpret a flag value, refusing anything not recognisably boolean.

    ``truthy_flag`` is right for a checkbox (absent ⇒ false), wrong for a
    JSON field that decides a tax rate: ``{"applies": "maybe"}`` would read as
    a silent "no" and skip the mandatory basis.
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        raise ValueError(f"{label} has no value")
    text = str(raw).strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    raise ValueError(f"Invalid {label} value {raw!r}")


def load_biztax_filing_data(conn: Connection, year: int, section: str) -> dict | None:
    """Load a single manual section for the given year."""
    row = conn.execute(
        "SELECT data FROM biztax_filing_data WHERE year = ? AND section_key = ?",
        (year, section),
    ).fetchone()
    if row:
        return json.loads(row["data"])
    return None


def _years_a_filing_section_answers_for(
    conn: Connection, year: int, section: str, *args, **kwargs
) -> set[int]:
    """For the deposited provision, the year it names: its accounts are not judged.

    ``filed_provision`` states what the deposit of ``year`` carried, where the
    snapshot holds what was computed at the close: it is the one decision meant to
    move its own year's accounts. The difference it leaves goes to the first exercise
    not filed, which is judged like any other year. The year's filed ISoc return is
    judged all the same (``locked_years.hold``): the provision is its 670 too, on 1080
    and 1240, so only the provision it was filed with can be recorded while it is filed.
    """
    return {year} if section == FILED_PROVISION_SECTION else set()


@holds(
    "Recording this tax decision",
    exempt=_years_a_filing_section_answers_for,
    filed_way_out=FILED_PROVISION_WAY_OUT,
)
def save_biztax_filing_data(
    conn: Connection,
    year: int,
    section: str,
    data: dict,
    *,
    _allow_dedicated_section: bool = False,
) -> None:
    """Save (upsert) a manual section for the given year.

    Blocked once the ISoc return is filed (its filing data is locked); withdraw
    the ISoc filing first. The BNB filing alone does not lock BizTax data.
    The ``enrolled_tax``, ``loss_deduction``, ``va_majoration`` and
    ``sme_rate`` sections are refused here — each has its own validating
    writer (:func:`save_enrolled_tax`, :func:`save_loss_deduction_block`,
    :func:`save_va_majoration`, :func:`save_sme_rate`), which is how a raw
    form post cannot store an unvalidated shape for any of them.
    ``_allow_dedicated_section`` is the private escape hatch those writers
    use. A dedicated section is refused in any spelling: the retired dashboard
    alias posted ``enrolled-tax`` and stored an unaudited row under it.
    """
    from komptine.exceptions import KomptineError
    from komptine.year_close import check_biztax_not_filed

    canonical = section.strip().lower().replace("-", "_")
    if canonical != section and canonical in _DEDICATED_SECTIONS:
        raise KomptineError(f"{section!r} is {canonical}, which has a dedicated writer")
    if section == ENROLLED_TAX_SECTION:
        raise KomptineError("enrolled_tax has a dedicated writer — use save_enrolled_tax")
    if section == VA_MAJORATION_SECTION:
        raise KomptineError("va_majoration has a dedicated writer — use save_va_majoration")
    if section == SMALL_COMPANY_SECTION:
        # Same hazard as sme_rate: a raw post could store a note with no
        # 'applies' (every read then raises) or "maybe" (reads False, i.e. a
        # 0 % ordinary deduction, bypassing the mandatory basis).
        raise KomptineError("small_company has a dedicated writer — use save_small_company")
    if section == LINKED_COMPANIES_SECTION:
        # A raw post could store "linked" with no company named, or skip the
        # basis and the audit the dedicated writer records.
        raise KomptineError("linked_companies has a dedicated writer — use save_linked_companies")
    if section == SME_RATE_SECTION:
        # A raw post could store {"note": …} with no 'applies' (every accounts
        # surface for the exercise then raises on read) or {"applies":"maybe"}
        # (reads False, bypassing the mandatory basis).
        raise KomptineError("sme_rate has a dedicated writer — use save_sme_rate")
    if section == LOSS_DEDUCTION_SECTION and not _allow_dedicated_section:
        raise KomptineError("loss_deduction has a dedicated writer — use save_loss_deduction_block")
    if section == OPENING_LOSSES_SECTION and not _allow_dedicated_section:
        # A raw post could store an amount with no basis, a negative amount,
        # or key it to a year the recursion never reads — the dedicated
        # writer validates all three.
        raise KomptineError(
            "opening_losses has a dedicated writer — use save_opening_fiscal_losses"
        )
    if section == LIBERALITES_SECTION and not _allow_dedicated_section:
        # A raw post could store an amount with no attest basis or a negative
        # amount — both move the taxable base silently on the next read.
        raise KomptineError("liberalites has a dedicated writer — use save_liberalites")
    if section == CAR_BENEFIT_SECTION and not _allow_dedicated_section:
        # A raw post could store an amount with no pay-slip basis, or no fuel
        # answer — both move the taxable base, even in a loss year.
        raise KomptineError("car_benefit has a dedicated writer — use save_car_benefit")
    if section == FILED_PROVISION_SECTION and not _allow_dedicated_section:
        # This pins a DEPOSITED exercise's accounts.  A raw post could store an
        # amount with no stated deposit, or a negative one, and silently rewrite
        # the P&L and balance sheet of a year that is already at the BNB.
        raise KomptineError("filed_provision has a dedicated writer — use save_filed_provision")
    if section == ADVANCE_PAYMENTS_SECTION:
        # compute_fiscal_tax parses Cadre X on every P&L/B/S render, so a
        # non-numeric or negative amount stored here would crash every
        # accounts surface for the exercise — refuse it at the
        # write choke point instead.  Raises ValueError on junk.
        _advance_payments_from_data(data)
    if section != FILED_PROVISION_SECTION:
        # The deposited provision may be recorded while the return is filed: it is what
        # lets that return be withdrawn without moving the deposited accounts
        # (year_close.withdraw_biztax_filing). It is judged like any write instead: the
        # filed return refuses a provision it was not filed with (locked_years.hold).
        check_biztax_not_filed(conn, year)
    conn.execute(
        "INSERT INTO biztax_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT (year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, section, json.dumps(data, default=str)),
    )


#: Sections the generic writer refuses, because each is a *recorded decision*
#: with a mandatory basis behind its own validating writer. The deleter refuses
#: the same set for the same reason: removing a recorded decision is a decision,
#: not a cleanup, so each goes through its own ``clear_*`` function instead.
_DEDICATED_SECTIONS = (
    ENROLLED_TAX_SECTION,
    VA_MAJORATION_SECTION,
    SMALL_COMPANY_SECTION,
    LINKED_COMPANIES_SECTION,
    SME_RATE_SECTION,
    LOSS_DEDUCTION_SECTION,
    OPENING_LOSSES_SECTION,
    LIBERALITES_SECTION,
    CAR_BENEFIT_SECTION,
    FILED_PROVISION_SECTION,
)


#: The decisions whose writer stores without auditing: the API route writes their audit row,
#: and :func:`record_decision` writes the CLI's. The others audit themselves
#: (``record_small_company``, ``save_linked_companies``, ``save_car_benefit``).
_AUDITED_BY_THE_CALLER = (
    SME_RATE_SECTION,
    VA_MAJORATION_SECTION,
    ENROLLED_TAX_SECTION,
    LOSS_DEDUCTION_SECTION,
    OPENING_LOSSES_SECTION,
    LIBERALITES_SECTION,
    FILED_PROVISION_SECTION,
)


def record_decision(
    conn: Connection, year: int, section: str, *, username: str, write: Callable[[], None]
) -> None:
    """Run ``write`` — the section's dedicated writer — and audit it: who, the old payload, the
    new one (as :func:`record_small_company` audits ``small_company``).

    For the decisions whose writer does not audit itself (:data:`_AUDITED_BY_THE_CALLER`);
    what the CLI writes them through. A blank ``username`` is refused before anything is
    written, and nothing is audited when the writer refuses.
    """
    from komptine.audit import log_audit

    if section not in _AUDITED_BY_THE_CALLER:
        raise ValueError(f"{section} is not a decision whose writer leaves the audit to its caller")
    who = str(username).strip()
    if not who:
        raise ValueError(f"{section} requires a username")
    old = load_biztax_filing_data(conn, year, section)
    write()
    new = load_biztax_filing_data(conn, year, section)
    log_audit(
        conn,
        who,
        "update",
        "biztax_filing",
        f"{year}:{section}",
        {section: {"old": old, "new": new}},
    )


def delete_biztax_filing_data(
    conn: Connection, year: int, section: str, *, username: str, reason: str
) -> dict | None:
    """Remove one manual section, recording **what was there** before it goes.

    Returns the removed payload (``None`` if there was nothing to remove), and
    audit-logs it under action ``delete`` with the old value in ``changes`` — a
    row that once fed a computation must not vanish quietly, even once it is
    inert. This is what retiring the leftover ``VI_carryforward`` anchors needs: the
    carryforward is derived lot by lot and the stored row is read only as the **first**
    exercise's opening anchor, so a row on any later year is dead weight — but dead weight with
    a history.

    ``username`` and a non-empty ``reason`` are mandatory. Blocked once the
    ISoc return is filed, like the writer. The dedicated-writer sections
    (:data:`_DEDICATED_SECTIONS`) are refused: each is a recorded decision with
    a mandatory basis, and dropping one is not housekeeping.
    """
    from komptine.exceptions import KomptineError

    if section in _DEDICATED_SECTIONS:
        raise KomptineError(
            f"{section} is a recorded decision with its own writer and a mandatory "
            "basis — removing it is a decision, not a cleanup; it does not go "
            "through the generic deleter"
        )
    return _delete_filing_section(conn, year, section, username=username, reason=reason)


def _clear_dedicated_section(
    conn: Connection, year: int, section: str, *, username: str, reason: str
) -> None:
    """Remove a dedicated decision through the same audited deletion path."""
    if section not in _DEDICATED_SECTIONS:
        raise ValueError("not a dedicated section")
    _delete_filing_section(conn, year, section, username=username, reason=reason)


@holds("Recording this tax decision", filed_way_out=FILED_PROVISION_WAY_OUT)
def _delete_filing_section(
    conn: Connection, year: int, section: str, *, username: str, reason: str
) -> dict | None:
    """Delete one section once, audited with its old payload; None if nothing was stored."""
    from komptine.audit import log_audit, require_audit_identity
    from komptine.year_close import check_biztax_not_filed

    who, why = require_audit_identity(f"removing {section}", username=username, reason=reason)
    # Assessments are a separate register and can arrive after filing.
    if section == ENROLLED_TAX_SECTION:
        require_corporate(conn)
    else:
        check_biztax_not_filed(conn, year)
    previous = load_biztax_filing_data(conn, year, section)
    if previous is None:
        return None
    conn.execute(
        "DELETE FROM biztax_filing_data WHERE year = ? AND section_key = ?",
        (year, section),
    )
    log_audit(
        conn,
        who,
        "delete",
        "biztax_filing_data",
        f"{year}/{section}",
        {"data": {"old": previous, "new": None}, "reason": {"old": None, "new": why}},
    )
    return previous


def load_all_biztax_filing_data(conn: Connection, year: int) -> dict[str, dict]:
    """Load all manual sections for the given year."""
    result: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT section_key, data FROM biztax_filing_data WHERE year = ?",
        (year,),
    ).fetchall():
        result[row["section_key"]] = json.loads(row["data"])
    return result
