"""Relevé 275 U — déduction pour investissement.

The investment deduction is granted only if a **relevé 275U accompanies the
ISoc return** (the 275U tab in Biztax). It is also the form that *establishes*
the carried-forward stock: what is not declared there is not reportable later.

The form is **not** a per-asset listing — that detail is the annex to be kept at
the administration's disposal, and :func:`write_form275u_pdf` emits it as a
second page. The filed form is an aggregate grid: one column per investment
category with its rate printed in the header, then a recap on official codes.

This module computes those codes from :func:`biztax.compute_cadre_vi` and the
lot chain (:class:`biztax.CarryforwardStock`), and refuses to emit a return
standing on an unresolved question — see :func:`check_emittable`.

**Codes**, as the official relevé numbers them (companies NOT opting for the
R&D tax credit; the 84xx / 1437.2 variant is out of scope and stated as such):

* ``8310`` déduction en une fois + étalée de la période
* ``8311`` déductions étalées des périodes imposables précédentes — komptine never
  elects the spread deduction, so this is structurally 0 (see ``SPREAD_NOTE``)
* ``8330`` cumul des déductions antérieures non encore déduites, split by
  ORIGIN into ``8321`` navires · ``8324`` immobilisations neuves d'une petite
  société **de la période précédente** · ``8325`` actifs numériques au taux de
  20 % de la période précédente · ``8322`` autres investissements
* ``8340`` déduction déductible en principe = 8310 + 8311 + 8330
* ``1437.1`` déduction déductible **pour la période imposable** — the figure
  that must equal the return's own deduction line
* ``8370`` à reporter, split on the same axes into ``8361`` / ``8363`` /
  ``8364`` / ``8362``

**From assessment year 2026** the relevé splits every line at the acquisition
date 01.01.2025 (loi du 12.05.2024): the codes above keep the older
acquisitions — minus ``8325`` and ``8364``, which the EI 2026 form no longer
prints — and the reformed ones get their own: ``8315`` (deduction of the
period), ``8333`` (spread), ``8350`` = ``8351`` navires + ``8352`` autres
(carried in), and ``8381`` navires / ``8382`` autres (carried out). Checked
against the official EI 2026 form (SPF Finances, « 121-275-u-2026-fr »).

**The relevé of EI 2025** (« 121-275-u-2025-fr ») already has ``8315``, ``8381``
and ``8382``: an exercise closing before 31 December 2025 can hold acquisitions
from 01.01.2025. It has no code for a stock of them carried in, which cannot exist
yet, keeps ``8325`` and no longer prints ``8364``.

**8370 never carries a lot that has run out of periods.** The EI 2026
explanations: the amount carried « ne prend pas en compte » the unused part of
8324, which « ne peut plus être reportée ». So a lot whose last usable
exercise is this one is not declared as reportable — hence the form's own
``u ≤ s − t``, and :attr:`Form275UResult.lapsing`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape as esc

from komptine.company import require_corporate
from komptine.db import Connection
from komptine.exceptions import ValidationError
from komptine.form275f import _fr_amount as fr_amount
from komptine.form275f import company_275f_info
from komptine.i18n import M_, join_messages

ZERO = Decimal("0")
_Q = Decimal("0.01")

#: komptine never elects the déduction étalée (art. 70 CIR92): it trades a bigger
#: total spread over the depreciation period for a smaller immediate one. Code
#: 8311 is therefore structurally zero rather than accidentally blank — stated so
#: a reader knows the line was considered and declined, not forgotten.
SPREAD_NOTE = M_(
    "spread deduction not elected (art. 70 CIR92) — code 8311 structurally nil",
    fr="déduction étalée non élue (art. 70 CIR92) — code 8311 structurellement nul",
)


@dataclass(frozen=True)
class Column275U:
    """One investment column of the grid: its rate and what it carries."""

    column: str
    label: str
    rate: Decimal
    investment_value: Decimal
    deduction: Decimal
    #: Acquired from 01.01.2025 — declared in the relevé's reformed section.
    reformed: bool = False
    #: Acquisitions in the column (the thematic blocks ask for the count).
    asset_count: int = 0


@dataclass(frozen=True)
class Form275UResult:
    """The 275U of one exercise, on its official codes."""

    year: int
    assessment_year: int
    period_from: str
    period_to: str
    columns: tuple[Column275U, ...] = ()
    #: 8310 … 8370, keyed by the code as it is printed on the form.
    codes: dict[str, Decimal] = field(default_factory=dict)
    #: Per-asset detail for the annex, retained and excluded alike.
    assets: tuple = ()
    excluded_assets: tuple = ()
    #: ``asset_id`` → why that acquisition claims nothing, one of the three
    #: mechanisms :meth:`biztax.CadreVI.exclusion_reason` distinguishes. Carried
    #: on the result so the page and the spreadsheet can attribute an exclusion
    #: without recomputing the Cadre VI.
    exclusion_reasons: dict[int, str] = field(default_factory=dict)
    #: ``asset_id`` → ``documents.id`` of the pièce behind the acquisition, so
    #: every surface can link an annex line to its invoice. An asset without
    #: one (an opening-balance asset, an unmatched payment) is simply absent.
    asset_documents: dict[int, str] = field(default_factory=dict)
    #: The carried-forward stock behind codes 8330/8370, lot by lot, or
    #: ``None`` for a database predating it. Reported, never recomputed here.
    stock: object | None = None
    #: Unused deduction whose last usable exercise is this one: it can no
    #: longer be carried, so it is NOT in 8370 (``8340 − 1437.1 − lapsing``).
    lapsing: Decimal = ZERO
    #: Why this return may not be filed yet — empty when it may.
    blockers: tuple[str, ...] = ()

    @property
    def total_investment_value(self) -> Decimal:
        return sum((c.investment_value for c in self.columns), ZERO).quantize(_Q)

    @property
    def emittable(self) -> bool:
        return not self.blockers


_COLUMN_LABELS = {
    "ordinaire": M_(
        "New fixed assets directly related to the economic activity actually carried on",
        fr="Immobilisations neuves directement liées à l'activité économique réellement exercée",
    ),
    "digital": M_(
        "Digital assets for payment, invoicing and security systems",
        fr="Actifs numériques pour systèmes de paiement, de facturation et sécurisation",
    ),
    "energy": M_("Energy-saving investments", fr="Investissements économiseurs d'énergie"),
    "patent": M_("Patents", fr="Brevets"),
}

#: The reformed section's own wording (EI 2026 relevé, « à partir du
#: 01.01.2025 »). A column absent here is labelled from :data:`_COLUMN_LABELS`
#: with the section named, rather than given a heading the form may not print.
_REFORMED_COLUMN_LABELS = {
    "ordinaire": M_(
        "Basic deduction – small companies: fixed assets directly related to the economic"
        " activity actually carried on",
        fr="Déduction de base – petites sociétés : immobilisations directement "
        "liées à l'activité économique réellement exercée",
    ),
    "digital": M_(
        "Basic deduction – small companies: digital fixed assets",
        fr="Déduction de base – petites sociétés : immobilisations numériques",
    ),
}

#: First assessment year whose relevé declares the acquisitions from 01.01.2025 apart:
#: on EI 2025, those of an exercise closing before 31 December 2025.
REFORM_CODES_FROM_AY = 2025
#: First assessment year whose relevé splits every line at 01.01.2025.
REFORM_LAYOUT_FROM_AY = 2026


def _acquired_from_reform(label: str) -> str:
    """``label`` (a column heading) qualified as the reformed section's."""
    return M_(
        "{label} (acquired from 01.01.2025)",
        fr="{label} (acquises à partir du 01.01.2025)",
        label=label,
    )


def column_label(column: str, reformed: bool) -> str:
    """The 275U column heading of ``column``, in the section it is declared in."""
    if not reformed:
        return _COLUMN_LABELS.get(column, column)
    if column in _REFORMED_COLUMN_LABELS:
        return _acquired_from_reform(_REFORMED_COLUMN_LABELS[column])
    return _acquired_from_reform(_COLUMN_LABELS.get(column, column))


def _bucket(lot, year: int, reform_layout: bool) -> str:
    """Which 8330/8350 sub-code a carried-in lot belongs to.

    The axis is (reform side, column, origin period) — never the regime, which
    decides expiry and nothing else. 8324 (and 8325 before EI 2026) are
    *previous period* buckets by construction; everything with a longer history
    falls to 8322. A reformed lot has only navires (8351, never modelled) and
    autres (8352).
    """
    if lot.reformed:
        return "8352"
    previous = lot.origin_year == year - 1
    if lot.column == "ordinaire" and previous:
        return "8324"
    if not reform_layout and lot.column == "digital" and lot.regime == "digital20" and previous:
        return "8325"
    return "8322"


def _out_bucket(lot, year: int, reform_codes: bool) -> str:
    """Same axis on the carry-out side, where 'present period' replaces 'previous'.

    8364 is gone from EI 2025 on, one relevé before 8325.
    """
    if lot.reformed:
        return "8382"
    present = lot.origin_year == year
    if lot.column == "ordinaire" and present:
        return "8363"
    if not reform_codes and lot.column == "digital" and lot.regime == "digital20" and present:
        return "8364"
    return "8362"


def lapsing_lots(stock, year: int) -> tuple:
    """Carried-out lots whose last usable exercise is ``year``.

    They are still in the chain's ``lots_out`` (the next exercise reports them
    as expired on arrival), but the relevé must not declare them as reportable.
    """
    if stock is None:
        return ()
    return tuple(
        lot for lot in stock.lots_out if lot.expires_after is not None and lot.expires_after <= year
    )


def investment_codes(cadre_vi, year: int, assessment_year: int) -> dict[str, Decimal]:
    """The 275U recap codes of one exercise, from its Cadre VI alone.

    Pure: no database, so every surface derives its figures from **one**
    implementation of how the relevé splits its buckets, and they cannot come
    to differ. ``cadre_vi.stock`` supplies the lots; a Cadre VI
    without one simply reports no carried stock
    rather than guessing at it.

    ``assessment_year`` picks the layout: from EI 2025 the relevé declares
    acquisitions from 01.01.2025 on their own codes, from EI 2026 the stock of
    them carried in too. An older layout meeting one raises: no exercise of those
    years reaches that date.
    """
    from komptine.biztax import acquired_under_reform

    reform_codes = assessment_year >= REFORM_CODES_FROM_AY
    reform_layout = assessment_year >= REFORM_LAYOUT_FROM_AY
    own_old = sum(
        (
            a.deduction_amount
            for a in cadre_vi.assets
            if not acquired_under_reform(a.acquisition_date)
        ),
        ZERO,
    ).quantize(_Q)
    own_new = sum(
        (a.deduction_amount for a in cadre_vi.assets if acquired_under_reform(a.acquisition_date)),
        ZERO,
    ).quantize(_Q)
    if own_old + own_new != cadre_vi.current_year_deduction.quantize(_Q):
        raise ValidationError(
            f"275U {year}: the assets' deductions ({own_old} + {own_new}) do not sum to "
            f"the Cadre VI deduction of the period ({cadre_vi.current_year_deduction})"
        )

    codes: dict[str, Decimal] = {
        "8310": own_old,
        "8311": ZERO,
        "8321": ZERO,
        "8322": ZERO,
        "8324": ZERO,
        "8361": ZERO,
        "8362": ZERO,
        "8363": ZERO,
    }
    if reform_codes:
        codes.update({"8315": own_new, "8381": ZERO, "8382": ZERO})
    else:
        codes["8364"] = ZERO
    if reform_layout:
        codes.update({"8333": ZERO, "8351": ZERO, "8352": ZERO})
    else:
        codes["8325"] = ZERO

    stock = cadre_vi.stock
    lapsing = lapsing_lots(stock, year)
    reformed_seen = own_new > ZERO
    if stock is not None:
        for lot in stock.lots_in:
            reformed_seen = reformed_seen or lot.reformed
            codes[_bucket(lot, year, reform_layout)] += lot.amount
        for lot in stock.lots_out:
            if lot in lapsing:
                continue
            reformed_seen = reformed_seen or lot.reformed
            codes[_out_bucket(lot, year, reform_codes)] += lot.amount
    if reformed_seen and not reform_codes:
        raise ValidationError(
            f"275U {year} (EI {assessment_year}): acquisitions from 01.01.2025 on a relevé "
            f"that predates their codes — check that form before declaring them"
        )

    codes["8330"] = (
        codes["8321"] + codes["8324"] + codes.get("8325", ZERO) + codes["8322"]
    ).quantize(_Q)
    principle = codes["8310"] + codes["8311"] + codes["8330"] + codes.get("8315", ZERO)
    if reform_layout:
        codes["8350"] = (codes["8351"] + codes["8352"]).quantize(_Q)
        principle += codes["8333"] + codes["8350"]
    codes["8340"] = principle.quantize(_Q)
    codes["1437.1"] = cadre_vi.deduction_used
    codes["8370"] = sum(
        (codes[c] for c in ("8361", "8363", "8364", "8362", "8381", "8382") if c in codes),
        ZERO,
    ).quantize(_Q)
    return {key: value.quantize(_Q) for key, value in codes.items()}


def compute_275u(conn: Connection, year: int, *, tax_return=None) -> Form275UResult:
    """Compute the 275U of ``year`` from the Cadre VI and its lot chain.

    Raises :class:`ValueError` (through ``compute_tax_return``) for a year that
    is not the final year of a fiscal exercise — a stub year of a long first
    exercise has no return of its own.

    ``tax_return`` is that year's :func:`komptine.biztax.compute_tax_return`
    when the caller already holds it (the BizTax fill sheet does) — it is the
    most expensive computation komptine has, so it is passed, never redone.
    """
    from komptine.biztax import compute_tax_return, exercise_for_year
    from komptine.exercise import exercise_end, exercise_start

    require_corporate(conn)
    if tax_return is None:
        tax_return = compute_tax_return(conn, year)
    elif tax_return.year != year:
        raise ValueError(f"tax_return is for {tax_return.year}, not {year}")
    vi = tax_return.cadre_vi
    exercise = exercise_for_year(conn, year)
    period_from = exercise_start(conn, exercise[0])
    period_to = exercise_end(conn, year)

    # --- the grid: one column per rate actually used -----------------------
    from komptine.biztax import acquired_under_reform

    by_column: dict[tuple[bool, str, Decimal], list] = {}
    for asset in vi.assets:
        key = (acquired_under_reform(asset.acquisition_date), asset.column, asset.deduction_rate)
        by_column.setdefault(key, []).append(asset)
    columns = tuple(
        Column275U(
            column=col,
            label=column_label(col, reformed),
            rate=rate,
            # The declared investment value is the share that actually opens
            # the deduction: a partly-ceded asset declares its retained share,
            # so that value × rate reproduces the deduction.
            investment_value=sum(
                ((a.net_acquisition_cost * a.kept_fraction) for a in assets), ZERO
            ).quantize(_Q),
            deduction=sum((a.deduction_amount for a in assets), ZERO).quantize(_Q),
            reformed=reformed,
            asset_count=len(assets),
        )
        for (reformed, col, rate), assets in sorted(by_column.items(), key=lambda kv: kv[0])
    )

    codes = investment_codes(vi, year, tax_return.assessment_year)
    lapsing = sum((lot.amount for lot in lapsing_lots(vi.stock, year)), ZERO).quantize(_Q)
    _assert_internally_consistent(codes, tax_return, year, lapsing)
    annexed = [a.asset_id for a in (*vi.assets, *vi.excluded_assets)]

    return Form275UResult(
        year=year,
        assessment_year=tax_return.assessment_year,
        period_from=period_from,
        period_to=period_to,
        columns=columns,
        codes=codes,
        assets=tuple(vi.assets),
        excluded_assets=tuple(vi.excluded_assets),
        exclusion_reasons={a.asset_id: vi.exclusion_reason(a) for a in vi.excluded_assets},
        asset_documents=asset_documents(conn, annexed),
        stock=vi.stock,
        lapsing=lapsing,
        blockers=tuple(check_emittable(conn, year, vi)),
    )


def asset_documents(conn: Connection, asset_ids: list[int]) -> dict[int, str]:
    """``asset_id`` → the non-void document behind each acquisition.

    The register's own ``fixed_assets.document_id`` wins; failing that, the
    document allocated to the asset's bank transaction — the same fallback the
    fixed-asset register page links through — but only when that payment is
    documented by exactly one pièce, since a payment funding several invoices
    does not say which one is the asset.
    """
    if not asset_ids:
        return {}
    placeholders = ",".join("?" * len(asset_ids))
    rows = conn.execute(
        f"SELECT fa.id AS asset_id, d.id AS own_doc, "
        f"(SELECT CASE WHEN COUNT(DISTINCT a.document_id) = 1 "
        f"             THEN MIN(a.document_id) END "
        f" FROM allocations a "
        f" JOIN documents ad ON ad.id = a.document_id AND ad.is_void = 0 "
        f" WHERE a.bank_transaction_id = fa.bank_transaction_id) AS paid_doc "
        f"FROM fixed_assets fa "
        f"LEFT JOIN documents d ON d.id = fa.document_id AND d.is_void = 0 "
        f"WHERE fa.id IN ({placeholders})",
        asset_ids,
    ).fetchall()
    return {
        r["asset_id"]: r["own_doc"] or r["paid_doc"] for r in rows if r["own_doc"] or r["paid_doc"]
    }


def document_url(base_url: str, document_id: str) -> str:
    """Absolute dashboard URL of a document, for the PDF and the spreadsheet."""
    return f"{base_url.rstrip('/')}/dashboard/document/{document_id}"


def _assert_internally_consistent(codes: dict, tax_return, year: int, lapsing: Decimal) -> None:
    """Fail loudly rather than file a form that disagrees with its own return.

    ``1437.1`` is the same figure the return deducts, and what is deductible in
    principle is deducted, carried forward, or lapses at this exercise's end
    (``lapsing`` — a lot out of periods). A silent divergence here is a
    declaration that contradicts itself on its own two pages.
    """
    declared = codes["1437.1"]
    on_return = tax_return.cadre_viii.investment_deduction
    if declared != on_return:
        raise ValidationError(
            f"275U {year}: code 1437.1 ({declared}) differs from the investment "
            f"deduction the return deducts ({on_return}) — the form and Cadre VIII "
            f"cannot disagree"
        )
    if codes["8340"] - declared - lapsing != codes["8370"]:
        raise ValidationError(
            f"275U {year}: 8340 ({codes['8340']}) − 1437.1 ({declared}) − lapsing "
            f"({lapsing}) is {codes['8340'] - declared - lapsing}, but 8370 carries "
            f"{codes['8370']} — what is deductible in principle is deducted, carried "
            f"forward or lapses"
        )


def check_emittable(conn: Connection, year: int, cadre_vi=None) -> list[str]:
    """Reasons this exercise's 275U may not be filed yet, most material first.

    Refusing is the point: every blocker here is a figure that would go on a
    filed form resting on something nobody decided. The computation is never
    blocked — only the emission.
    """
    from komptine.biztax import compute_cadre_vi, load_small_company

    if cadre_vi is None:
        cadre_vi = compute_cadre_vi(conn, year, ZERO)
    blockers: list[str] = []

    # User-facing, and printed on the form itself, so French like the document
    # (the dashboard shows them in its reader's language).
    unresolved = cadre_vi.unresolved_assets
    if unresolved:
        ids = ", ".join(f"#{a.asset_id}" for a in unresolved[:8])
        more = "…" if len(unresolved) > 8 else ""
        blockers.append(
            M_(
                "{count} acquisition(s) whose art. 75, 3° verdict is still “to check”"
                " ({ids}{more}): they are deducted as claimed, which is precisely what is not"
                " filed without a decision",
                fr="{count} acquisition(s) dont le verdict art. 75, 3° reste "
                "« à vérifier » ({ids}{more}) : elles sont déduites comme réclamées, "
                "ce qui est précisément ce qu'on ne dépose pas sans décision",
                count=len(unresolved),
                ids=ids,
                more=more,
            )
        )

    if load_small_company(conn, year) is None:
        blockers.append(
            M_(
                "the small-company status (art. 1:24 CSA) is not recorded for this exercise,"
                " whereas the ordinary column of this form is reserved for it (art. 201 §1 1°)",
                fr="la qualité de petite société (art. 1:24 CSA) n'est pas consignée pour "
                "cet exercice, alors que la colonne ordinaire de ce relevé lui est "
                "réservée (art. 201 §1 1°)",
            )
        )

    unclassified = [
        a
        for a in (*cadre_vi.assets, *cadre_vi.excluded_assets)
        if not (a.deduction_category or "").strip()
    ]
    if unclassified:
        ids = ", ".join(f"#{a.asset_id}" for a in unclassified[:8])
        blockers.append(
            M_(
                "{count} acquisition(s) without a deduction category ({ids}): set the category"
                " or the exclusion before filing the form",
                fr="{count} acquisition(s) sans catégorie de déduction ({ids}) : "
                "précisez la catégorie ou l’exclusion avant de déposer le relevé",
                count=len(unclassified),
                ids=ids,
            )
        )
    return blockers


# ---------------------------------------------------------------------------
# The form itself
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecapLine:
    """One printed line of the recap grid, independent of the medium.

    The PDF, the consultable page and the spreadsheet all render :func:`recap_lines`,
    so the relevé has **one** description of its own structure and the three
    cannot come to show different lines.
    """

    label: str
    code: str
    #: A summing line (8310 / 8330 / 8340 / 1437.1 / 8370), printed bold.
    total: bool
    #: A « dont … » breakdown of the summing line above it, printed indented.
    indent: bool = False

    @property
    def site_computed(self) -> bool:
        """BizTax derives this code itself: it is checked, never typed."""
        return self.code in SITE_COMPUTED_CODES


#: The recap codes the BizTax website computes from the rest of the tab — the
#: form prints them as formulas (k1, m1, m, o, s, u). On the EI 2026 form
#: each of them shows « 0,00 » even when
#: nothing feeds it while every typed code stays blank. **8370 is the sum of its
#: « dont » sub-codes**: leave 8382 empty and the site declares nothing carried
#: forward, however large 8340 is. 1437.1 is typed — it is a decision (how much
#: of the deduction this period absorbs), not a sum.
SITE_COMPUTED_CODES = frozenset({"8310", "8330", "8315", "8350", "8340", "8370"})


@dataclass(frozen=True)
class GridPlacement:
    """Where one :class:`Column275U` is typed on the relevé's investment grid.

    The grid is the part of the tab above the recap: its cells have no code,
    only a block heading, a column heading and a row letter, so the filer needs
    all three. Only the value row is typed; the deduction row is the website's
    own ``value × Pourcent.``.
    """

    #: The block headings from the top of the tab down to the grid, joined « › ».
    block: str
    #: The column heading as the form prints it (the rate printed under it).
    column: str
    #: Row letter of « Valeur d'investissement ou de revient » — typed.
    value_row: str
    #: Row letter of « En une fois » — computed by the website.
    deduction_row: str
    #: The thematic blocks also ask « Nombre d'investissements » per column.
    counts_investments: bool = False


_BEFORE_2025 = M_(
    "Fixed assets acquired or created before 01.01.2025",
    fr="Immobilisations acquises ou constituées avant le 01.01.2025",
)
_FROM_2025 = M_(
    "Fixed assets acquired or created from 01.01.2025",
    fr="Immobilisations acquises ou constituées à partir du 01.01.2025",
)
_ONE_OFF = M_("One-off investment deduction", fr="Déduction pour investissement en une fois")
_BY_SMALL = M_(
    "Investments in new fixed assets by small companies",
    fr="Investissements en immobilisations neuves par des petites sociétés",
)
_BY_ALL = M_(
    "Investments in new fixed assets by all companies",
    fr="Investissements en immobilisations neuves par toutes les sociétés",
)
_BASIC_SMALL = M_("Basic deduction – small companies", fr="Déduction de base – petites sociétés")


def _block(*headings: str) -> str:
    """The block headings from the top of the tab down to the grid, joined « › »."""
    return join_messages(" › ", headings)


#: EI 2026 relevé (« 121-275-u-2026-fr »), section « sociétés qui n'optent pas
#: pour le crédit d'impôt pour recherche et développement » — the only section
#: komptine fills. Keyed by (acquired under the reform, komptine column).
_GRID_EI2026: dict[tuple[bool, str], GridPlacement] = {
    (False, "ordinaire"): GridPlacement(
        _block(_BEFORE_2025, _ONE_OFF, _BY_SMALL),
        M_(
            "New fixed assets directly related to the economic activity actually carried on",
            fr="Immobilisations neuves directement liées à l'activité économique réellement"
            " exercée",
        ),
        "(g1)",
        "(h1)",
    ),
    (False, "digital"): GridPlacement(
        _block(_BEFORE_2025, _ONE_OFF, _BY_SMALL),
        M_(
            "Digital assets for payment, invoicing and security systems",
            fr="Actifs numériques pour systèmes de paiement, de facturation et sécurisation",
        ),
        "(g1)",
        "(h1)",
    ),
    (False, "energy"): GridPlacement(
        _block(_BEFORE_2025, _ONE_OFF, _BY_ALL),
        M_("Energy-saving investments", fr="Investissements économiseurs d'énergie"),
        "(a1)",
        "(b1)",
    ),
    (False, "patent"): GridPlacement(
        _block(_BEFORE_2025, _ONE_OFF, _BY_ALL),
        M_("Patents", fr="Brevets"),
        "(a1)",
        "(b1)",
    ),
    (True, "ordinaire"): GridPlacement(
        _block(_FROM_2025, _ONE_OFF, _BASIC_SMALL),
        M_(
            "Fixed assets directly related to the economic activity actually carried on",
            fr="Immobilisations directement liées à l'activité économique réellement exercée",
        ),
        "(a)",
        "(b)",
    ),
    (True, "digital"): GridPlacement(
        _block(_FROM_2025, _ONE_OFF, _BASIC_SMALL),
        M_("Digital fixed assets", fr="Immobilisations numériques"),
        "(a)",
        "(b)",
    ),
    (True, "energy"): GridPlacement(
        _block(
            _FROM_2025,
            _ONE_OFF,
            M_(
                "Increased thematic deduction – small companies",
                fr="Déduction majorée thématique – petites sociétés",
            ),
        ),
        M_(
            "Investments in the efficient use of energy and renewable energy",
            fr="Investissements dans l'utilisation efficiente de l'énergie et les énergies"
            " renouvelables",
        ),
        "(c)",
        "(d)",
        counts_investments=True,
    ),
    (True, "patent"): GridPlacement(
        _block(_FROM_2025, _ONE_OFF, M_("Technology deduction", fr="Déduction technologique")),
        M_("Patents", fr="Brevets"),
        "(g)",
        "(h)",
    ),
}


def grid_placement(column: Column275U, assessment_year: int) -> GridPlacement | None:
    """Where ``column`` is typed on the relevé of ``assessment_year``.

    ``None`` when komptine does not know the cell: a relevé older than EI 2026
    (never checked here) or a column the EI 2026 grid has no mapping for. The
    caller reports that rather than guessing a cell.
    """
    if assessment_year < REFORM_LAYOUT_FROM_AY:
        return None
    return _GRID_EI2026.get((column.reformed, column.column))


_ONE_OFF_AND_SPREAD = M_(
    "One-off investment deduction and spread deduction",
    fr="Déduction pour investissement en une fois et déduction étalée",
)
_SPREAD_PRIOR = M_(
    "Spread deductions for investments of previous taxable periods",
    fr="Déductions étalées en raison d'investissements des périodes imposables précédentes",
)
_CUMULATED = M_(
    "Cumulated earlier investment deductions not yet deducted",
    fr="Cumul des déductions pour investissement antérieures qui n'ont pas encore été déduites",
)
_SHIPS_ANY = M_("of which new or second-hand ships", fr="dont navires neufs ou de seconde main")
_NEW_PREVIOUS_SMALL = M_(
    "of which new fixed assets of the previous taxable period by small companies",
    fr="dont immobilisations neuves de la période imposable précédente par des petites sociétés",
)
_OTHER = M_("of which other investments", fr="dont autres investissements")
_IN_PRINCIPLE = M_(
    "Investment deduction deductible in principle",
    fr="Déduction pour investissement déductible en principe",
)
_FOR_PERIOD = M_(
    "Investment deduction deductible for the taxable period",
    fr="Déduction pour investissement déductible pour la période imposable",
)
_TO_CARRY = M_(
    "To carry forward to later taxable periods",
    fr="À reporter sur les périodes imposables ultérieures",
)
_SHIPS = M_("of which ships", fr="dont navires")
_NEW_PRESENT_SMALL = M_(
    "of which new fixed assets of the present taxable period by small companies",
    fr="dont immobilisations neuves de la présente période imposable par des petites sociétés",
)

_DIGITAL_PREVIOUS = M_(
    "of which digital assets of the previous taxable period at the 20 % rate",
    fr="dont actifs numériques de la période imposable précédente au taux de 20 %",
)

#: The recap as printed on the relevé up to EI 2024.
RECAP_LINES_BEFORE_REFORM: tuple[RecapLine, ...] = (
    RecapLine(_ONE_OFF_AND_SPREAD, "8310", True),
    RecapLine(_SPREAD_PRIOR, "8311", False),
    RecapLine(_CUMULATED, "8330", True),
    RecapLine(_SHIPS_ANY, "8321", False, True),
    RecapLine(_NEW_PREVIOUS_SMALL, "8324", False, True),
    RecapLine(_DIGITAL_PREVIOUS, "8325", False, True),
    RecapLine(_OTHER, "8322", False, True),
    RecapLine(_IN_PRINCIPLE, "8340", True),
    RecapLine(_FOR_PERIOD, "1437.1", True),
    RecapLine(_TO_CARRY, "8370", True),
    RecapLine(_SHIPS, "8361", False, True),
    RecapLine(_NEW_PRESENT_SMALL, "8363", False, True),
    RecapLine(
        M_(
            "of which digital assets of the present period at the 20 % rate",
            fr="dont actifs numériques de la présente période au taux de 20 %",
        ),
        "8364",
        False,
        True,
    ),
    RecapLine(_OTHER, "8362", False, True),
)


def _before(label: str) -> str:
    """A recap line of the acquisitions before 01.01.2025."""
    return M_(
        "{label} — acquired before 01.01.2025",
        fr="{label} — acquises avant le 01.01.2025",
        label=label,
    )


def _from(label: str) -> str:
    """A recap line of the acquisitions from 01.01.2025."""
    return M_(
        "{label} — acquired from 01.01.2025",
        fr="{label} — acquises à partir du 01.01.2025",
        label=label,
    )


#: The recap as printed on the relevé of EI 2025 (« 121-275-u-2025-fr »).
RECAP_LINES_EI2025: tuple[RecapLine, ...] = (
    RecapLine(_before(_ONE_OFF_AND_SPREAD), "8310", True),
    RecapLine(_before(_SPREAD_PRIOR), "8311", False),
    RecapLine(_before(_CUMULATED), "8330", True),
    RecapLine(_SHIPS_ANY, "8321", False, True),
    RecapLine(_NEW_PREVIOUS_SMALL, "8324", False, True),
    RecapLine(_DIGITAL_PREVIOUS, "8325", False, True),
    RecapLine(_OTHER, "8322", False, True),
    RecapLine(_from(_ONE_OFF_AND_SPREAD), "8315", True),
    RecapLine(_IN_PRINCIPLE, "8340", True),
    RecapLine(_FOR_PERIOD, "1437.1", True),
    RecapLine(_TO_CARRY, "8370", True),
    RecapLine(_before(_SHIPS), "8361", False, True),
    RecapLine(_before(_NEW_PRESENT_SMALL), "8363", False, True),
    RecapLine(_before(_OTHER), "8362", False, True),
    RecapLine(_from(_SHIPS), "8381", False, True),
    RecapLine(_from(_OTHER), "8382", False, True),
)

#: The recap as printed on the relevé from EI 2026: every line split at the
#: acquisition date 01.01.2025, in the form's own order.
RECAP_LINES_REFORM: tuple[RecapLine, ...] = (
    RecapLine(_before(_ONE_OFF_AND_SPREAD), "8310", True),
    RecapLine(_before(_SPREAD_PRIOR), "8311", False),
    RecapLine(_before(_CUMULATED), "8330", True),
    RecapLine(_SHIPS_ANY, "8321", False, True),
    RecapLine(_NEW_PREVIOUS_SMALL, "8324", False, True),
    RecapLine(_OTHER, "8322", False, True),
    RecapLine(_from(_ONE_OFF_AND_SPREAD), "8315", True),
    RecapLine(_from(_SPREAD_PRIOR), "8333", False),
    RecapLine(_from(_CUMULATED), "8350", True),
    RecapLine(_SHIPS_ANY, "8351", False, True),
    RecapLine(_OTHER, "8352", False, True),
    RecapLine(_IN_PRINCIPLE, "8340", True),
    RecapLine(_FOR_PERIOD, "1437.1", True),
    RecapLine(_TO_CARRY, "8370", True),
    RecapLine(_before(_SHIPS), "8361", False, True),
    RecapLine(_before(_NEW_PRESENT_SMALL), "8363", False, True),
    RecapLine(_before(_OTHER), "8362", False, True),
    RecapLine(_from(_SHIPS), "8381", False, True),
    RecapLine(_from(_OTHER), "8382", False, True),
)


def recap_lines(assessment_year: int) -> tuple[RecapLine, ...]:
    """The recap lines the relevé of ``assessment_year`` prints."""
    if assessment_year >= REFORM_LAYOUT_FROM_AY:
        return RECAP_LINES_REFORM
    if assessment_year >= REFORM_CODES_FROM_AY:
        return RECAP_LINES_EI2025
    return RECAP_LINES_BEFORE_REFORM


def recap_rows(result: Form275UResult) -> list[tuple[RecapLine, Decimal]]:
    """:func:`recap_lines` paired with this return's amounts, in printed order."""
    return [(line, result.codes[line.code]) for line in recap_lines(result.assessment_year)]


def annex_assets(result: Form275UResult) -> list:
    """Every acquisition of the exercise, retained and excluded, in date order.

    The excluded ones are never dropped: an asset whose kept share is nil is
    listed with a nil amount, so the annex and the fixed-asset register hold the
    same set of acquisitions and a reader can see what was given up.
    """
    return sorted((*result.assets, *result.excluded_assets), key=lambda a: a.acquisition_date)


def fr_date(iso_date: str) -> str:
    """Format a required ISO date, rejecting an incomplete date."""
    y, m, d = iso_date.split("-")
    return f"{d}/{m}/{y}"


def write_form275u_pdf(
    result: Form275UResult,
    path: str | Path,
    *,
    company: dict[str, str],
    base_url: str | None,
    force: bool = False,
) -> None:
    """Write the **Relevé 275 U** of ``result`` — form page plus per-asset annex.

    ``base_url`` (e.g. ``https://compta.example.com``) makes each annex line a
    link to the dashboard page of its pièce; ``None`` writes the annex without
    links (a CLI export has no server to point at).

    Refuses (raises :class:`ValidationError`) while ``result.blockers`` is
    non-empty: an unresolved art. 75, 3° verdict or an unrecorded
    petite-société condition is a figure nobody decided, and this is the
    document that files it. ``force=True`` emits anyway and stamps the
    blockers on the form — for a draft circulated to an adviser, never for a
    deposit.

    Also refuses an empty return: a 275U with no investment declares nothing.
    """
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    if not result.columns:
        raise ValidationError(
            f"275U {result.year} : aucun investissement ouvrant la déduction — rien à déclarer."
        )
    if result.blockers and not force:
        raise ValidationError(
            f"275U {result.year} : ce relevé ne peut pas être déposé en l'état :\n  - "
            + "\n  - ".join(result.blockers)
            + "\nRésoudre ces points, ou passer force=True pour un PROJET qui porte "
            "ces réserves imprimées en tête."
        )

    st = getSampleStyleSheet()
    small = ParagraphStyle("s", parent=st["Normal"], fontName="Helvetica", fontSize=8, leading=10)
    tiny = ParagraphStyle("t", parent=small, fontSize=6.5, leading=8)
    hdr = ParagraphStyle(
        "h", parent=small, fontName="Helvetica-Bold", fontSize=7.5, alignment=TA_CENTER
    )
    right = ParagraphStyle("r", parent=small, alignment=TA_RIGHT)
    cell = ParagraphStyle("c", parent=small, fontSize=7, leading=8.5)
    warn = ParagraphStyle("w", parent=small, fontSize=7.5, textColor=colors.HexColor("#8a1f11"))
    link = ParagraphStyle("l", parent=cell, textColor=colors.HexColor("#1d4ed8"))

    name = (company.get("name") or "").strip()
    address = (company.get("address") or "").strip()
    denomination = f"{name} — {address}" if address else name

    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        title=f"Relevé 275 U — EI {result.assessment_year}",
    )
    story: list = [Paragraph("<b>Relevé 275 U</b>", small), Spacer(1, 3 * mm)]
    story.append(
        Paragraph(
            "<b>Service Public Fédéral FINANCES</b> — Administration générale "
            "de la Fiscalité &nbsp;·&nbsp; <b>Déduction pour investissement</b>",
            small,
        )
    )
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(f"Dénomination : <b>{esc(denomination)}</b>", small))
    story.append(
        Paragraph(
            f"Numéro d'entreprise : <b>{esc(company.get('enterprise_number', ''))}</b>", small
        )
    )
    story.append(
        Paragraph(
            f"EXERCICE D'IMPOSITION <b>{result.assessment_year}</b> (Exercice comptable du "
            f"{fr_date(result.period_from)} au {fr_date(result.period_to)})",
            small,
        )
    )
    story.append(Spacer(1, 4 * mm))
    if result.blockers:
        story.append(
            Paragraph("<b>PROJET — NE PAS DÉPOSER.</b> " + esc(" ; ".join(result.blockers)), warn)
        )
        story.append(Spacer(1, 3 * mm))
    story.append(
        Paragraph(
            "Déduction pour investissement pour les sociétés qui n'optent pas "
            "pour le crédit d'impôt pour recherche et développement",
            small,
        )
    )
    story.append(Spacer(1, 2 * mm))

    grid = [
        [Paragraph("", hdr), Paragraph("Codes", hdr)]
        + [
            Paragraph(f"{esc(c.label)}<br/><b>Pourcent. : {fr_amount(c.rate)} %</b>", hdr)
            for c in result.columns
        ]
    ]
    grid.append(
        [
            Paragraph(
                "<b>Déduction pour investissement en une fois</b><br/>"
                "&nbsp;&nbsp;Valeur d'investissement ou de revient",
                cell,
            ),
            "",
        ]
        + [Paragraph(fr_amount(c.investment_value), right) for c in result.columns]
    )
    grid.append(
        [Paragraph("&nbsp;&nbsp;En une fois (valeur × pourcent.)", cell), ""]
        + [Paragraph(f"<b>{fr_amount(c.deduction)}</b>", right) for c in result.columns]
    )
    widths = [78 * mm, 14 * mm] + [(88 / max(1, len(result.columns))) * mm] * len(result.columns)
    t = Table(grid, colWidths=widths)
    t.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.93, 0.93, 0.93)),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(t)
    story.append(Spacer(1, 6 * mm))

    recap = [[Paragraph("", hdr), Paragraph("Codes", hdr), Paragraph("Période imposable", hdr)]]
    for line, value in recap_rows(result):
        label = ("&nbsp;" * 4 + line.label) if line.indent else line.label
        text = f"<b>{fr_amount(value)}</b>" if line.total else fr_amount(value)
        recap.append([Paragraph(label, cell), Paragraph(line.code, hdr), Paragraph(text, right)])
    t2 = Table(recap, colWidths=[115 * mm, 20 * mm, 45 * mm])
    t2.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.93, 0.93, 0.93)),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(t2)
    story.append(Spacer(1, 8 * mm))
    story.append(
        Paragraph(
            "CERTIFIÉ EXACT, &nbsp;&nbsp; …………………………………… (date) &nbsp;&nbsp; "
            "…………………………………… (signature)",
            small,
        )
    )
    story.append(Spacer(1, 5 * mm))
    story.append(
        Paragraph(
            f"<i>{esc(SPREAD_NOTE)}. Structure et codes repris du relevé 275 U "
            f"officiel — à confronter à l'onglet 275U de Biztax avant dépôt, "
            f"c'est lui qui imprime les codes et le taux qui font foi.</i>",
            tiny,
        )
    )

    # --- annex: the per-asset detail, kept at the administration's disposal
    story.append(PageBreak())
    story.append(
        Paragraph(
            f"<b>Relevé 275 U — annexe</b> &nbsp;·&nbsp; détail des "
            f"immobilisations, exercice {result.year} <i>(à tenir à la "
            f"disposition de l'administration)</i>",
            small,
        )
    )
    story.append(Spacer(1, 3 * mm))
    rows = [
        [
            Paragraph(h, hdr)
            for h in (
                "#",
                "Date",
                "Nature de l'immobilisation",
                "Valeur HTVA",
                "Quote-part",
                "Colonne",
                "Taux",
                "Déduction",
            )
        ]
    ]
    for a in annex_assets(result):
        part = "100 %" if a.kept_fraction == 1 else f"{(a.kept_fraction * 100):.1f} %"
        doc_id = result.asset_documents.get(a.asset_id)
        if base_url and doc_id:
            nature = Paragraph(
                f'<a href="{esc(document_url(base_url, doc_id))}">{esc(a.label[:70])}</a>', link
            )
        else:
            nature = Paragraph(esc(a.label[:70]), cell)
        rows.append(
            [
                Paragraph(str(a.asset_id), cell),
                Paragraph(a.acquisition_date, cell),
                nature,
                Paragraph(fr_amount(a.net_acquisition_cost), right),
                Paragraph(part, right),
                Paragraph(a.column or "—", cell),
                Paragraph(fr_amount(a.deduction_rate), right),
                Paragraph(fr_amount(a.deduction_amount), right),
            ]
        )
    t3 = Table(
        rows,
        colWidths=[9 * mm, 18 * mm, 55 * mm, 21 * mm, 17 * mm, 19 * mm, 13 * mm, 21 * mm],
        repeatRows=1,
    )
    t3.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.93, 0.93, 0.93)),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    story.append(t3)
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            "<i>La quote-part traduit l'art. 75, 3° CIR92 : un bien dont le droit d'usage est cédé "
            "à un tiers n'ouvre pas la déduction, un bien mixte l'ouvre sur sa propre part. Les "
            "actifs à quote-part nulle sont repris ici avec un montant nul — ils ne sont jamais "
            "retirés du relevé.</i>",
            tiny,
        )
    )

    doc.build(story)


def write_form275u_pdf_file(
    conn: Connection, path: str | Path, year: int, *, base_url: str | None, force: bool = False
) -> Form275UResult:
    """Compute and write in one call. Returns the result for the caller to report."""
    result = compute_275u(conn, year)
    write_form275u_pdf(
        result, path, company=company_275f_info(conn), base_url=base_url, force=force
    )
    return result
