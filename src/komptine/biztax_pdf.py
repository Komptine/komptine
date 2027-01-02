"""PDF of the corporate-tax computation (``/dashboard/biztax``).

Produces a sober, French-only « Impôt des sociétés — Détail du calcul » for ONE
fiscal exercise, in the form of the return (SPF Finances).

**The figures of the return, nothing else.** The PDF states the computation as
declared, cadre by cadre. The dashboard's working notes are not part of the
return and are not printed: the auto/manual badges, the « déduction bloquée »
pill, the recorded legal bases (``loss_block_basis``, ``exempt_basis``, the
``sme_rate`` or ``liberalites`` fondements), engine warnings, cross-check text,
the enrolled-tax register and write-off data, the « versement qui l'annulerait »
planning figures.  A blocked-loss exercise shows « Pertes antérieures déduites :
0,00 », as declared, with the stock carried forward unchanged.  Statute
references are left off every computed line too (art. 215/218); only the manual
cadres keep the reference that identifies the declared field (art. 219…, the
libéralités art. 199-200).  The rendered text uses short dashes only — ``esc`` normalises
em/en dashes and the U+2212 minus to ``-`` — and there is no generation-date
footer.

Like the fiches/275F writers, it refuses rather than emit a wrong document:

- company identity incomplete (no dénomination / numéro d'entreprise);
- the Cadre I ↔ P&L cross-check failed — the document would contradict the
  deposited annual accounts the administration already holds;
- corporate tax is due but no art. 218 rate is recorded — the majoration
  would be silently understated.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.sax.saxutils import escape

from komptine.biztax import TaxReturn, va_deadline_labels
from komptine.db import Connection
from komptine.exceptions import ValidationError
from komptine.exercise import CALENDAR, Closing, load_closing
from komptine.form275f import _fr_amount, _fr_date

ZERO = Decimal("0")
_Q = Decimal("0.01")

# French labels for the fixed-asset deduction categories (stored as slugs).
_CATEGORY_LABELS_FR = {
    "standard": "de base",
    "digital": "numérique",
    "energy": "économie d'énergie",
    "patent": "brevets",
}

# Manual filing-data cadres rendered when (and only when) they carry a
# non-zero figure: (section key, cadre number, French title, field rows).
_MANUAL_CADRES = (
    (
        "IV",
        "Cadre IV",
        "Bénéfices distribués",
        (
            ("dividends", "Dividendes distribués"),
            ("liquidation_advances", "Avances sur liquidation"),
            ("other_distributed", "Autres bénéfices distribués"),
        ),
    ),
    (
        "V",
        "Cadre V",
        "Revenus définitivement taxés (RDT)",
        (
            ("dividends_received", "Revenus définitivement taxés perçus (brut)"),
            ("drd_deduction", "Déduction RDT"),
        ),
    ),
    (
        "IX",
        "Cadre IX",
        "Cotisation distincte - montants déclarés",
        (
            ("secret_commissions", "Commissions secrètes (art. 219 CIR 92)"),
            ("insufficient_remuneration", "Rémunération de dirigeant insuffisante (art. 219bis)"),
            ("excess_car", "Frais de voiture excédentaires (art. 219ter)"),
            ("other", "Autres cotisations distinctes"),
        ),
    ),
    (
        "XI",
        "Cadre XI",
        "Précomptes imputables",
        (
            ("precompte_mobilier", "Précompte mobilier imputable"),
            ("precompte_immobilier", "Précompte immobilier"),
            ("foreign_tax_credits", "Quotité forfaitaire d'impôt étranger (QFIE)"),
        ),
    ),
)


def _dec(raw: object, *, section: str, key: str) -> Decimal:
    """Decimal from a stored filing-data value; empty/absent means zero.

    Junk (a non-numeric string) raises :class:`ValidationError` naming the
    section and key — the document must never render a figure it cannot
    parse, and the row is findable from the message.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ZERO
    try:
        return Decimal(str(raw)).quantize(_Q)
    except InvalidOperation as exc:
        raise ValidationError(
            f"biztax_filing_data section {section!r}, champ {key!r}: valeur non numérique {raw!r}"
        ) from exc


def _manual_rows(
    filing_data: dict[str, dict], section: str, fields: tuple[tuple[str, str], ...]
) -> list[tuple[str, Decimal]]:
    """Non-zero (label, amount) rows of one manual cadre; empty list = omit it."""
    data = filing_data.get(section) or {}
    rows: list[tuple[str, Decimal]] = []
    for key, label in fields:
        amount = _dec(data.get(key), section=section, key=key)
        if amount != ZERO:
            rows.append((label, amount))
    return rows


def write_biztax_pdf(
    tax_return: TaxReturn,
    filing_data: dict[str, dict],
    path: str | Path,
    *,
    company: dict[str, str],
    fy_start: str | None = None,
    closing: Closing = CALENDAR,
) -> None:
    """Write the French « Détail du calcul ISoc » PDF for one exercise.

    Portrait A4 (platypus).  Header: dénomination, numéro d'entreprise,
    exercice d'imposition (the return's) and the exercice comptable window
    (*closing* is the company's closing date; *fy_start* overrides the first day
    of the exercise — the constitution-date rule for a first exercise).  Body:
    Cadres I, III, VI, VII, VIII always; IV, V, IX, XI only when they carry a
    non-zero declared figure; Cadre X (versements anticipés
    + majoration art. 218) whenever tax is due, a majoration is computed or a
    payment was declared; then a récapitulatif ending on the total dû
    (ISoc + majoration — the same figure the 450 provision carries).

    Raises :class:`ValidationError` rather than emitting a wrong document —
    see the module docstring for the three refusal conditions.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    name = (company.get("name") or "").strip()
    enterprise_number = (company.get("enterprise_number") or "").strip()
    if not name or not enterprise_number:
        raise ValidationError(
            "Détail du calcul ISoc: dénomination et numéro d'entreprise sont "
            "obligatoires dans l'en-tête — compléter company_info avant l'export."
        )
    if not tax_return.cross_check_ok:
        raise ValidationError(
            "Détail du calcul ISoc: le résultat du Cadre I ne recoupe pas le "
            "résultat net du compte de résultats — le document contredirait les "
            f"comptes annuels déposés ({tax_return.cross_check_detail}). "
            "Corriger avant d'exporter."
        )

    fiscal = tax_return.fiscal_tax
    vam = fiscal.va_majoration if fiscal else None
    if vam and vam.base > ZERO and vam.rate is None and not vam.exempt:
        raise ValidationError(
            f"Détail du calcul ISoc {tax_return.year}: de l'impôt est dû mais aucun "
            "taux de majoration art. 218 n'est enregistré (section 'va_majoration') "
            "— le total dû serait sous-évalué. Enregistrer le taux avant l'export."
        )

    year = tax_return.year
    exercise_years = fiscal.exercise_years if fiscal else (year,)
    period_from = _fr_date(fy_start or closing.start(exercise_years[0]))
    period_to = _fr_date(closing.end(year))
    address = (company.get("address") or "").strip()
    denomination = f"{name} - {address}" if address else name

    styles = getSampleStyleSheet()
    body = ParagraphStyle(
        "body", parent=styles["Normal"], fontName="Helvetica", fontSize=8.5, leading=11
    )
    cell = ParagraphStyle("cell", parent=body, fontSize=8, leading=10)
    cell_right = ParagraphStyle("cell_right", parent=cell, alignment=2)
    cell_bold = ParagraphStyle("cell_bold", parent=cell, fontName="Helvetica-Bold")
    cell_bold_right = ParagraphStyle("cell_bold_right", parent=cell_bold, alignment=2)
    section_title = ParagraphStyle(
        "section_title",
        parent=body,
        fontName="Helvetica-Bold",
        fontSize=9.5,
        spaceBefore=10,
        spaceAfter=3,
    )
    doc_title = ParagraphStyle(
        "doc_title", parent=body, fontName="Helvetica-Bold", fontSize=13, leading=16
    )

    def esc(text: str) -> str:
        # Only short dashes in the document: em/en dashes and the U+2212
        # minus sign all render as "-".
        text = text.replace("\u2014", "-").replace("\u2013", "-").replace("\u2212", "-")
        return escape(text)

    grid_style = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.4, colors.Color(0.55, 0.55, 0.55)),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]
    )
    header_row_style = ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.92, 0.92, 0.92))

    def amount_table(rows: list[tuple]) -> Table:
        """Two-column label/amount table; rows are (label, Decimal|str, bold)."""
        data = []
        for label, amount, bold in rows:
            lbl = Paragraph(esc(label), cell_bold if bold else cell)
            if isinstance(amount, Decimal):
                amt = Paragraph(_fr_amount(amount), cell_bold_right if bold else cell_right)
            else:
                amt = Paragraph(esc(str(amount)), cell_bold_right if bold else cell_right)
            data.append([lbl, amt])
        table = Table(data, colWidths=[136 * mm, 40 * mm])
        table.setStyle(grid_style)
        return table

    doc = SimpleDocTemplate(
        str(path),
        pagesize=A4,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        leftMargin=17 * mm,
        rightMargin=17 * mm,
        title="Impôt des sociétés - Détail du calcul - exercice d'imposition "
        f"{tax_return.assessment_year}",
        author=name,
    )
    story: list = []
    story.append(Paragraph("Impôt des sociétés - Détail du calcul", doc_title))
    story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(f"Dénomination : <b>{esc(denomination)}</b>", body))
    story.append(Paragraph(f"Numéro d'entreprise : <b>{esc(enterprise_number)}</b>", body))
    story.append(
        Paragraph(
            f"Exercice d'imposition <b>{tax_return.assessment_year}</b> - exercice comptable du "
            f"<b>{period_from}</b> au <b>{period_to}</b>",
            body,
        )
    )
    story.append(Spacer(1, 3 * mm))
    story.append(
        Paragraph(
            "Le présent document détaille le calcul de l'impôt des sociétés tel "
            "qu'établi par la société à partir de sa comptabilité. Tous les "
            "montants sont exprimés en euros.",
            body,
        )
    )

    # ── Cadre I — Réserves et résultat reporté ─────────────────────────────
    story.append(Paragraph("Cadre I - Réserves et résultat reporté", section_title))
    story.append(
        amount_table(
            [
                (line.description, line.amount, line.code == 1060)
                for line in tax_return.cadre_i.lines
            ]
        )
    )

    # ── Cadre III — Dépenses non admises ───────────────────────────────────
    story.append(Paragraph("Cadre III - Dépenses non admises (DNA)", section_title))
    dna_rows: list[list] = [
        [
            Paragraph("Compte", cell_bold),
            Paragraph("Intitulé", cell_bold),
            Paragraph("Charge de l'exercice", cell_bold_right),
            Paragraph("Montant non admis", cell_bold_right),
        ]
    ]
    for row in tax_return.cadre_iii.rows:
        dna_rows.append(
            [
                Paragraph(esc(row.account_code), cell),
                Paragraph(esc(row.account_label), cell),
                Paragraph(_fr_amount(row.expense_amount), cell_right),
                Paragraph(_fr_amount(row.non_deductible_amount), cell_right),
            ]
        )
    dna_rows.append(
        [
            Paragraph("", cell),
            Paragraph("Total des dépenses non admises", cell_bold),
            Paragraph("", cell),
            Paragraph(_fr_amount(tax_return.cadre_iii.total_dna), cell_bold_right),
        ]
    )
    dna_table = Table(dna_rows, colWidths=[18 * mm, 88 * mm, 35 * mm, 35 * mm], repeatRows=1)
    dna_table.setStyle(TableStyle([*grid_style.getCommands(), header_row_style]))
    story.append(dna_table)

    # ── Cadres IV / V (manual, only when declared) ─────────────────────────
    for section, cadre_no, title, fields in _MANUAL_CADRES[:2]:
        rows = _manual_rows(filing_data, section, fields)
        if rows:
            story.append(Paragraph(f"{cadre_no} - {title}", section_title))
            story.append(amount_table([(label, amount, False) for label, amount in rows]))

    # ── Cadre VI — Déduction pour investissement ───────────────────────────
    cadre_vi = tax_return.cadre_vi
    story.append(Paragraph("Cadre VI - Déduction pour investissement", section_title))
    if cadre_vi.assets:
        vi_rows: list[list] = [
            [
                Paragraph("Immobilisation", cell_bold),
                Paragraph("Acquisition", cell_bold),
                Paragraph("Catégorie", cell_bold),
                Paragraph("Base", cell_bold_right),
                Paragraph("Taux", cell_bold_right),
                Paragraph("Déduction", cell_bold_right),
            ]
        ]
        for asset in cadre_vi.assets:
            category = asset.deduction_category or "-"
            vi_rows.append(
                [
                    Paragraph(esc(asset.label), cell),
                    Paragraph(_fr_date(asset.acquisition_date), cell),
                    Paragraph(esc(_CATEGORY_LABELS_FR.get(category, category)), cell),
                    Paragraph(_fr_amount(asset.net_acquisition_cost), cell_right),
                    Paragraph(f"{asset.deduction_rate}&nbsp;%", cell_right),
                    Paragraph(_fr_amount(asset.deduction_amount), cell_right),
                ]
            )
        vi_table = Table(
            vi_rows, colWidths=[62 * mm, 22 * mm, 26 * mm, 24 * mm, 16 * mm, 26 * mm], repeatRows=1
        )
        vi_table.setStyle(TableStyle([*grid_style.getCommands(), header_row_style]))
        story.append(vi_table)
        story.append(Spacer(1, 1.5 * mm))
    vi_summary: list[tuple] = [
        ("Déduction de l'exercice", cadre_vi.current_year_deduction, False),
        ("Report des exercices antérieurs", cadre_vi.carryforward_in, False),
        ("Déduction utilisée pour l'exercice", cadre_vi.deduction_used, True),
    ]
    if cadre_vi.carryforward_out != ZERO:
        vi_summary.append(
            ("Solde reporté sur l'exercice suivant", cadre_vi.carryforward_out, False)
        )
    story.append(amount_table(vi_summary))

    # ── Cadre VII — Pertes antérieures ─────────────────────────────────────
    # Figures only: a blocked exercise shows a zero deduction and the stock
    # carried forward, with no annotation (see the module docstring).
    story.append(Paragraph("Cadre VII - Pertes antérieures récupérables", section_title))
    story.append(
        amount_table(
            [
                (
                    "Pertes antérieures au début de l'exercice",
                    tax_return.cadre_vii.opening_losses,
                    False,
                ),
                ("Pertes antérieures déduites", tax_return.cadre_vii.losses_consumed, False),
                (
                    "Solde reporté sur l'exercice suivant",
                    tax_return.cadre_vii.remaining_losses,
                    True,
                ),
            ]
        )
    )

    # ── Cadre VIII — Base imposable et calcul de l'impôt ───────────────────
    from komptine.reports import _SME_RATE_REDUCED, _SME_THRESHOLD, _STANDARD_RATE

    cadre_viii = tax_return.cadre_viii
    # The 1206 car-benefit share is part of Cadre III but no deduction reaches
    # it (art. 206/3 §1): shown after the deductions, so the lines add up.
    viii_rows: list[tuple] = [
        ("Résultat de la période (Cadre I)", cadre_viii.profit_of_period, False),
        (
            "+ Dépenses non admises (Cadre III)",
            cadre_viii.dna_addback - cadre_viii.car_benefit_dna,
            False,
        ),
    ]
    # The taxed reserve (1020 write-downs, 1009 provisions) is part of the
    # reserved profit, so its change joins the result before every deduction.
    if cadre_viii.taxed_write_downs_change != ZERO:
        viii_rows.append(
            (
                "+ Réductions de valeur et provisions imposables (codes 1020 et 1009),"
                " variation de l'exercice",
                cadre_viii.taxed_write_downs_change,
                False,
            )
        )
    if cadre_viii.liberalites_deduction != ZERO:
        viii_rows.append(
            (
                "− Libéralités déductibles (art. 199–200 CIR 92)",
                cadre_viii.liberalites_deduction,
                False,
            )
        )
    viii_rows.extend(
        [
            ("− Déduction pour investissement (Cadre VI)", cadre_viii.investment_deduction, False),
            ("− Pertes antérieures déduites (Cadre VII)", cadre_viii.prior_losses_deducted, False),
        ]
    )
    if cadre_viii.car_benefit_dna != ZERO:
        viii_rows.append(
            (
                "+ Quotité ATN voiture (art. 198 §1 9° CIR 92, code 1206) — aucune déduction",
                cadre_viii.car_benefit_dna,
                False,
            )
        )
    viii_rows.append(("Base imposable", cadre_viii.taxable_base, True))
    base = cadre_viii.taxable_base
    std_pct = f"{(_STANDARD_RATE * 100):.0f}"
    sme_pct = f"{(_SME_RATE_REDUCED * 100):.0f}"
    if base > ZERO:
        if cadre_viii.is_sme:
            first = min(base, _SME_THRESHOLD)
            viii_rows.append(
                (
                    f"Impôt au taux réduit PME de {sme_pct} % sur {_fr_amount(first)}",
                    (first * _SME_RATE_REDUCED).quantize(_Q),
                    False,
                )
            )
            if base > _SME_THRESHOLD:
                rest = base - _SME_THRESHOLD
                viii_rows.append(
                    (
                        f"Impôt au taux de {std_pct} % sur le solde de {_fr_amount(rest)}",
                        (rest * _STANDARD_RATE).quantize(_Q),
                        False,
                    )
                )
        else:
            viii_rows.append((f"Impôt au taux de {std_pct} %", cadre_viii.tax_amount, False))
    viii_rows.append(("Impôt des sociétés", cadre_viii.tax_amount, True))
    story.append(Paragraph("Cadre VIII - Base imposable et calcul de l'impôt", section_title))
    story.append(amount_table(viii_rows))

    # ── Cadre IX (manual, only when declared) ──────────────────────────────
    section, cadre_no, title, fields = _MANUAL_CADRES[2]
    ix_rows = _manual_rows(filing_data, section, fields)
    if ix_rows:
        story.append(Paragraph(f"{cadre_no} - {title}", section_title))
        story.append(amount_table([(label, amount, False) for label, amount in ix_rows]))

    # ── Cadre X — Versements anticipés et majoration art. 218 ──────────────
    payments = vam.advance_payments if vam else None
    show_cadre_x = vam is not None and (
        vam.base > ZERO or vam.amount > ZERO or (payments and payments.total > ZERO)
    )
    if show_cadre_x:
        story.append(Paragraph("Cadre X - Versements anticipés et majoration", section_title))
        deadlines = va_deadline_labels(closing, year, with_year=True)
        va_rows: list[tuple] = [
            (f"Versement anticipé VA{quarter} - {deadline}", paid, False)
            for quarter, (deadline, paid) in enumerate(
                zip(deadlines, vam.quarters_paid, strict=True), start=1
            )
        ]
        if payments.unallocated > ZERO:
            va_rows.append(("Versements non ventilés par trimestre", payments.unallocated, False))
        va_rows.append(("Total des versements anticipés", payments.total, True))
        story.append(amount_table(va_rows))
        story.append(Spacer(1, 1.5 * mm))

        if vam.exempt or vam.base <= ZERO:
            story.append(amount_table([("Majoration due", ZERO, True)]))
        else:
            story.append(
                amount_table(
                    [
                        ("Impôt servant de base au calcul (Cadre VIII)", vam.base, False),
                        (f"Majoration brute ({_fr_amount(vam.rate_pct)} %)", vam.gross, False),
                        ("− Crédit des versements anticipés", vam.va_credit, False),
                        ("Majoration due", vam.amount, True),
                    ]
                )
            )

    # ── Cadre XI (manual, only when declared) ──────────────────────────────
    section, cadre_no, title, fields = _MANUAL_CADRES[3]
    xi_rows = _manual_rows(filing_data, section, fields)
    if xi_rows:
        story.append(Paragraph(f"{cadre_no} - {title}", section_title))
        story.append(amount_table([(label, amount, False) for label, amount in xi_rows]))

    # ── Récapitulatif ──────────────────────────────────────────────────────
    story.append(Paragraph("Récapitulatif", section_title))
    recap: list[tuple] = [
        ("Base imposable", cadre_viii.taxable_base, False),
        ("Impôt des sociétés", cadre_viii.tax_amount, False),
    ]
    total_due = cadre_viii.tax_amount
    if vam and vam.amount > ZERO:
        recap.append(("Majoration versements anticipés", vam.amount, False))
        total_due = fiscal.total_with_majoration
    recap.append(("Total dû", total_due, True))
    story.append(amount_table(recap))
    doc.build(story)


def write_biztax_pdf_file(conn: Connection, path: str | Path, year: int) -> None:
    """Convenience wrapper: compute + company identity + write the ISoc PDF.

    Mirrors ``form275f.write_form275f_pdf_file``: computes the return
    (:func:`komptine.biztax.compute_tax_return` — raises ``ValueError`` for a
    stub year inside a merged exercise), loads the manual filing data and the
    company identity, derives the exercice-comptable start (the constitution date
    when the exercise holds it: a first exercise, long or of one year — the
    declared-window rule of ``bnb._declared_exercise_start``), and writes the PDF
    to *path*.
    Raises :class:`ValidationError` for the writer's refusal conditions.
    """
    from komptine.biztax import (
        compute_tax_return,
        load_all_biztax_filing_data,
        load_constitution_date,
    )
    from komptine.form275f import company_275f_info

    closing = load_closing(conn)
    tax_return = compute_tax_return(conn, year)
    filing_data = load_all_biztax_filing_data(conn, year)
    company = company_275f_info(conn)
    fy_start = None
    exercise_years = tax_return.fiscal_tax.exercise_years
    constitution = load_constitution_date(conn)
    if constitution and closing.year_of(constitution) == exercise_years[0]:
        fy_start = constitution
    write_biztax_pdf(
        tax_return,
        filing_data,
        path,
        company=company,
        fy_start=fy_start,
        closing=closing,
    )
