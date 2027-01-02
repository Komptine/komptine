"""BizTax fill sheet — the ISoc return on the official 275.1.A / 275U codes.

BizTax accepts an XBRL upload, but komptine never had the SPF taxonomy: the old
export wrote placeholder element names (``Code_NNNN``) that BizTax rejects, and
its internal numbering collided with official codes meaning something else
(komptine's 1301 was the DNA total; the form's 1301 is *dividendes ordinaires*).
The return is therefore TYPED on the BizTax website, and this module says what
to type: one line per official code, in the order the form prints them, the
amount already in the website's format (``1234,56`` — decimal comma, no
thousands separator).

It computes no tax figure of its own. Every amount is read from
:func:`komptine.biztax.compute_tax_return` (and :func:`komptine.form275u.compute_275u`
for the 275U tab), so the sheet cannot disagree with the BizTax page. What it
adds is the mapping onto the official codes — and where it cannot map a figure
it says so in ``blockers`` instead of guessing a line.

The codes are those of the 275.1.A for **assessment year 2026**; the form
renumbers now and then (AY2026 added 1072/1073), so a later year must be
checked against its own PDF before this sheet is trusted for it.

See ``design/biztax.md`` — "The return is typed from a fill sheet".
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal

from komptine.branding import display_name
from komptine.db import Connection
from komptine.i18n import M_, join_messages
from komptine.vat import VAT_WRITE_OFF_DNA_ACCOUNT

ZERO = Decimal("0")
_Q = Decimal("0.01")

#: Reserve accounts (PCMN) → their 275.1.A line. Anything else booked under 13
#: (132 réserves immunisées above all) is exempt or unclassified and refuses
#: to be mapped silently.
_RESERVE_CODES: tuple[tuple[str, str, str], ...] = (
    ("130", "1005", M_("Legal reserve", fr="Réserve légale")),
    ("131", "1006", M_("Unavailable reserves", fr="Réserves indisponibles")),
    ("133", "1007", M_("Available reserves", fr="Réserves disponibles")),
)

#: DNA account prefix → 275.1.A line. Longest prefix wins; an account matching
#: none is declared on 1239 ("autres") and named in the notes.
_DNA_CODE_BY_PREFIX: dict[str, str] = {
    "670": "1201",
    "671": "1201",
    # Every fines prefix of vat.DNA_INCOME_DEDUCTIBILITY (art. 53, 6° CIR/92).
    "6430": "1203",
    "658": "1203",
    "6640": "1203",
    # Not a fines prefix any more (the legal 663 is a disposal loss, deductible): reached
    # only by a book that kept its fines there under the earlier chart, by its override.
    "663": "1203",
    "614": "1205",
    "6130": "1208",
    "6131": "1207",
    "6132": "1207",
    "6133": "1209",
    "6232": "1215",
    "6490": "1216",
    "6491": "1216",
}

_DNA_LABELS: dict[str, str] = {
    "1201": M_("Non-deductible taxes", fr="Impôts non déductibles"),
    "1203": M_(
        "Fines, penalties and confiscations of any kind",
        fr="Amendes, pénalités et confiscations de toute nature",
    ),
    "1205": M_(
        "Non-deductible car expenses and capital losses on motor vehicles",
        fr="Frais de voiture et moins-values sur véhicules automobiles non déductibles",
    ),
    "1206": M_(
        "Car expenses up to a share of the benefit in kind",
        fr="Frais de voiture à concurrence d'une quotité de l'avantage de toute nature",
    ),
    "1207": M_(
        "Non-deductible reception and business gift expenses",
        fr="Frais de réception et de cadeaux d'affaires non déductibles",
    ),
    "1208": M_("Non-deductible restaurant expenses", fr="Frais de restaurant non déductibles"),
    "1209": M_(
        "Non-specific professional clothing expenses",
        fr="Frais de vêtements professionnels non spécifiques",
    ),
    "1215": M_(
        "Benefits of meal vouchers, sport/culture vouchers or eco-vouchers",
        fr="Avantages de titres-repas, chèques sport/culture ou éco-chèques",
    ),
    "1216": M_("Gifts", fr="Libéralités"),
    "1217": M_(
        "Write-downs and capital losses on shares",
        fr="Réductions de valeur et moins-values sur actions ou parts",
    ),
    "1239": M_(
        "Other disallowed expenses and items of the result",
        fr="Autres dépenses non admises et éléments du résultat",
    ),
}

_OTHER_DNA_CODE = "1239"

#: Said on the 1217 line: the one case the rule does not cover.
_LIQUIDATION_NOTE = M_(
    "if the loss results from the total distribution of the company's assets, it is"
    " deductible up to the paid-up capital: to correct by hand",
    fr="si la perte résulte du partage total de l'avoir social, elle est déductible à "
    "concurrence du capital libéré : à corriger à la main",
)

#: Every BizTax tab of the AY2026 ISoc return, with what komptine knows about it.
#: The data-driven ones (275.1.B, 275U, 275F) are resolved in
#: :func:`_tab_statuses`; the rest are regimes komptine does not model.
_UNMODELLED_TABS: tuple[tuple[str, str], ...] = (
    (
        "275LF",
        M_(
            "Transfer pricing Local File — groups above the legal thresholds",
            fr="Local File prix de transfert — groupes au-delà des seuils légaux",
        ),
    ),
    (
        "204.3",
        M_(
            "EXEMPT write-downs and provisions for liabilities and charges",
            fr="Réductions de valeur et provisions pour risques et charges EXONÉRÉES",
        ),
    ),
    ("275A", M_("Liquidation reserve", fr="Réserve de liquidation")),
    (
        "275B / 275K / 276K / 276N / 276P",
        M_(
            "Capital gains regimes (spread taxation, reinvestment)",
            fr="Régimes de plus-values (taxation étalée, remploi)",
        ),
    ),
    (
        "275SE",
        M_(
            "Exceeding borrowing costs (limitation of the interest deduction)",
            fr="Surcoûts d'emprunt (limitation de la déduction des intérêts)",
        ),
    ),
    (
        "275RR / 275W / 276W1-4",
        M_(
            "Special reserves and exemptions (staff, etc.)",
            fr="Réserves et exonérations particulières (personnel, etc.)",
        ),
    ),
    (
        "275INNO",
        M_("Innovation income deduction", fr="Déduction pour revenus d'innovation"),
    ),
    (
        "274 APT-8 / APT-9",
        M_(
            "Exemptions from paying over the payroll withholding tax",
            fr="Dispenses de versement du précompte professionnel",
        ),
    ),
    (
        "CONVENTIONS",
        M_("Intra-group transfer agreements", fr="Conventions de transfert intra-groupe"),
    ),
    (
        "270MLH",
        M_(
            "Real rights of use (usufruct…) on immovable property",
            fr="Droits réels d'usage (usufruit…) sur un bien immobilier",
        ),
    ),
)


def biztax_amount(value: Decimal) -> str:
    """An amount as the BizTax website takes it: ``1234,56`` / ``-1234,56``.

    Decimal comma, exactly two decimals, no thousands separator.
    """
    quantized = Decimal(value).quantize(_Q)
    return f"{quantized:f}".replace(".", ",")


@dataclass(frozen=True)
class FillLine:
    """One official code and what to put in it.

    ``amount`` is the "Période imposable" column — or, on a reserve line, the
    "A la fin de la période imposable" column, ``start`` being "Au début".
    ``answer`` carries the yes/no codes (``"Oui"``/``"Non"``) and the
    headcount; ``None`` with no amount means komptine cannot answer — type it
    yourself. ``computed`` lines are totals the website derives itself: type
    nothing, compare.
    """

    code: str
    label: str
    amount: Decimal | None = None
    start: Decimal | None = None
    answer: str | None = None
    computed: bool = False
    source: str = ""

    @property
    def amount_text(self) -> str:
        return "" if self.amount is None else biztax_amount(self.amount)

    @property
    def start_text(self) -> str:
        return "" if self.start is None else biztax_amount(self.start)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "label": self.label,
            "start": self.start_text or None,
            "amount": self.amount_text or None,
            "answer": self.answer,
            "computed": self.computed,
            "source": self.source,
        }


@dataclass(frozen=True)
class FillSection:
    """One heading of one BizTax tab."""

    tab: str
    title: str
    lines: tuple[FillLine, ...]
    #: Reserve-style section: two columns (start / end of the period).
    two_columns: bool = False
    note: str = ""


@dataclass(frozen=True)
class FxComponent:
    """One family of foreign-currency results inside the accounting result.

    ``effect`` is signed on the result: positive = gain, negative = loss.
    """

    label: str
    accounts: str
    effect: Decimal
    treatment: str

    @property
    def effect_text(self) -> str:
        return biztax_amount(self.effect)


@dataclass(frozen=True)
class TabStatus:
    tab: str
    title: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class FillSheet:
    year: int
    assessment_year: int
    period_from: str
    period_to: str
    sections: tuple[FillSection, ...]
    fx: tuple[FxComponent, ...]
    tabs: tuple[TabStatus, ...]
    #: Figures komptine could not place on a code — the return is not complete
    #: until each one is resolved by hand.
    blockers: tuple[str, ...] = ()
    #: Choices the sheet made that a filer should see (e.g. an account
    #: declared on the catch-all 1239).
    notes: tuple[str, ...] = field(default_factory=tuple)

    def line(self, code: str) -> FillLine:
        """The line for ``code`` (first match, any tab). Raises if absent."""
        for section in self.sections:
            for line in section.lines:
                if line.code == code:
                    return line
        raise KeyError(code)

    def as_dict(self) -> dict:
        return {
            "year": self.year,
            "assessment_year": self.assessment_year,
            "period_from": self.period_from,
            "period_to": self.period_to,
            "amount_format": "1234,56 (virgule décimale, sans séparateur de milliers)",
            "sections": [
                {
                    "tab": s.tab,
                    "title": s.title,
                    "two_columns": s.two_columns,
                    "note": s.note,
                    "lines": [line.as_dict() for line in s.lines],
                }
                for s in self.sections
            ],
            "fx": [
                {
                    "label": c.label,
                    "accounts": c.accounts,
                    "effect": c.effect_text,
                    "treatment": c.treatment,
                }
                for c in self.fx
            ],
            "tabs": [
                {"tab": t.tab, "title": t.title, "status": t.status, "detail": t.detail}
                for t in self.tabs
            ],
            "blockers": list(self.blockers),
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _reserves_section(
    conn,
    tax_return,
    prior_end: str,
    to_date: str,
    blockers: list[str],
    notes: list[str],
    *,
    prior_exercise_under_rule: bool,
    taxed_parts: dict,
):
    """The reserve lines, start and end of the period, down to 1080.

    ``prior_exercise_under_rule`` says whether the previous exercise is in
    komptine's books and its return was computed with the write-down rules
    (``write_downs.rule_applies``): only then is the 1020 balance it ended
    with a reserve its return declared as taxed. ``taxed_parts`` is what the
    engine's taxed reserve is made of (``exercise_taxed_reserve_parts``).
    """
    from komptine import year_end
    from komptine.biztax import _booked_balance

    cadre_i = tax_return.cadre_i
    fiscal = tax_return.fiscal_tax
    lines: list[FillLine] = []
    mapped_start = mapped_end = ZERO
    for prefix, code, label in _RESERVE_CODES:
        start = _booked_balance(conn, prefix, prior_end)
        end = _booked_balance(conn, prefix, to_date)
        mapped_start += start
        mapped_end += end
        if start or end:
            lines.append(
                FillLine(
                    code,
                    label,
                    amount=end,
                    start=start,
                    source=M_("account {prefix}", fr="compte {prefix}", prefix=prefix),
                )
            )

    other_start = (cadre_i.reserves_start - mapped_start).quantize(_Q)
    other_end = (cadre_i.reserves_end - mapped_end).quantize(_Q)
    if other_start or other_end:
        blockers.append(
            M_(
                "Reserves outside 130/131/133 (132 exempt reserves or another 13x): start"
                " {start}, end {end} — to split by hand (exempt reserves: codes 1101 to 1140).",
                fr="Réserves hors 130/131/133 (132 réserves immunisées ou autre 13x) : "
                "début {start}, fin {end} — "
                "à ventiler à la main (réserves exonérées : codes 1101 à 1140).",
                start=biztax_amount(other_start),
                end=biztax_amount(other_end),
            )
        )
    for prefix, what in (
        (
            "12",
            M_(
                "revaluation surpluses (12) — taxable share in 1004",
                fr="plus-values de réévaluation (12) — quotité imposable en 1004",
            ),
        ),
        (
            "16",
            M_(
                "provisions and deferred taxes (16) — taxable in 1009 unless form 204.3",
                fr="provisions et impôts différés (16) — imposables en 1009 sauf relevé 204.3",
            ),
        ),
    ):
        start = _booked_balance(conn, prefix, prior_end)
        end = _booked_balance(conn, prefix, to_date)
        if prefix == "16" and _provisions_explained(conn, start, end, prior_end, to_date, notes):
            continue
        if start or end:
            blockers.append(
                M_(
                    "Balance of {what}: start {start}, end {end}. "
                    "{product} does not take it into the taxable base: to decide before filing.",
                    fr="Solde de {what} : début {start}, fin {end}. "
                    "{product} ne le reprend pas dans la base imposable : à trancher avant"
                    " dépôt.",
                    what=what,
                    start=biztax_amount(start),
                    end=biztax_amount(end),
                    product=display_name(),
                )
            )

    lines.append(
        FillLine(
            "1008",
            M_("Profit (loss) carried forward", fr="Bénéfice (Perte) reporté(e)"),
            amount=cadre_i.carried_forward_end,
            start=cadre_i.carried_forward_start,
            source=M_(
                "result carried forward (14), derived from the profit and loss account",
                fr="résultat reporté (14), dérivé du compte de résultats",
            ),
        )
    )
    # The write-downs on bonds are never exempt (art. 22 §1 1° AR/CIR92): a
    # taxed reserve, whose change the engine already put in the base.
    taxed_start = fiscal.taxed_write_downs_start
    taxed_end = fiscal.taxed_write_downs_end
    provisions_start, provisions_end = taxed_parts["provisions"]
    if provisions_start or provisions_end:
        lines.append(
            FillLine(
                "1009",
                M_("Taxable provisions", fr="Provisions imposables"),
                amount=provisions_end,
                start=provisions_start,
                source=M_(
                    "provisions recorded as taxed at the closing date (komptine year-end"
                    " set-provisions)",
                    fr="provisions enregistrées comme imposables à la clôture (komptine year-end"
                    " set-provisions)",
                ),
            )
        )
    bonds_start, bonds_end = taxed_parts["bonds"]
    recorded_start, recorded_end = taxed_parts["receivables"]
    write_downs_start = (bonds_start + recorded_start).quantize(_Q)
    write_downs_end = (bonds_end + recorded_end).quantize(_Q)
    if write_downs_start or write_downs_end:
        sources = []
        if bonds_start or bonds_end:
            sources.append(
                M_(
                    "write-downs booked on bonds and fixed-income securities (529): never"
                    " exempt (art. 22 §1 1° AR/CIR92)",
                    fr="réductions de valeur actées sur obligations et titres à revenu fixe "
                    "(529) : jamais exonérées (art. 22 §1 1° AR/CIR92)",
                )
            )
        if recorded_start or recorded_end:
            sources.append(
                M_(
                    "write-downs on customer invoices recorded as taxed (komptine year-end"
                    " write-down)",
                    fr="réductions de valeur sur factures clients enregistrées comme imposables"
                    " (komptine year-end write-down)",
                )
            )
        lines.append(
            FillLine(
                "1020",
                M_("Taxed write-downs", fr="Réductions de valeur imposables"),
                amount=write_downs_end,
                start=write_downs_start,
                source=join_messages(" ; ", sources),
            )
        )
        if bonds_start and not prior_exercise_under_rule:
            blockers.append(
                M_(
                    "Taxed write-downs (1020) at the start of the period: {amount}, taken from"
                    " the 529 balance of a period whose return {product} did not prepare under"
                    " this rule (previous exercise filed before it, or earlier than the books):"
                    " check that this amount appears in 1020 at the end of the previous return."
                    " If it was deducted there, its reversal is taxable: correct the start of"
                    " 1020 and the base by hand.",
                    fr="Réductions de valeur imposables (1020) au début de la période : "
                    "{amount}, reprises du solde de 529 d'une période dont "
                    "la déclaration n'a pas été établie par {product} selon cette règle"
                    " (exercice "
                    "précédent déposé avant elle, ou antérieur aux livres) : vérifier que ce "
                    "montant figure "
                    "en 1020 à la fin de la déclaration précédente. S'il y a été déduit, sa "
                    "reprise est imposable : corriger le début de 1020 et la base à la main.",
                    amount=biztax_amount(bonds_start),
                    product=display_name(),
                )
            )
    _recorded_write_down_notes(conn, year_end, prior_end, to_date, notes)
    total_start = (cadre_i.reserves_start + cadre_i.carried_forward_start + taxed_start).quantize(
        _Q
    )
    total_end = (cadre_i.reserves_end + cadre_i.carried_forward_end + taxed_end).quantize(_Q)
    lines.append(
        FillLine(
            "1040",
            M_("Taxable reserves", fr="Réserves imposables"),
            amount=total_end,
            start=total_start,
            computed=True,
        )
    )
    lines.append(
        FillLine(
            "1070",
            M_(
                "Taxable reserves after adjustment of the opening reserves",
                fr="Réserves imposables après adaptation de la situation de début des réserves",
            ),
            start=total_start,
            computed=True,
            source=M_(
                "no adjustment of the opening position (1051 to 1061) is modelled",
                fr="aucune adaptation de la situation de début (1051 à 1061) n'est modélisée",
            ),
        )
    )
    lines.append(
        FillLine(
            "1080",
            M_("Taxable reserved profits", fr="Bénéfices réservés imposables"),
            amount=(total_end - total_start).quantize(_Q),
            computed=True,
        )
    )
    return (
        FillSection(
            "275.1.A",
            M_(
                "Reserves — taxable reserved profits",
                fr="Réserves — bénéfices réservés imposables",
            ),
            tuple(lines),
            two_columns=True,
        ),
        (total_end - total_start).quantize(_Q),
    )


def _dna_code(account_code: str, vehicle_accounts: set[str]) -> str | None:
    if account_code in vehicle_accounts:
        return "1205"
    best = None
    for prefix, code in _DNA_CODE_BY_PREFIX.items():
        if account_code.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, code)
    return best[1] if best else None


def _write_off_dna_by_code(conn, exercise, vehicle_accounts, row, notes) -> dict | None:
    """Split the lost-VAT write-off's DNA slice (6404) by the nature of its pièces.

    A non-deductible VAT follows the expense it was charged on (accessory
    principle): the DNA share of the VAT on a fuel bill is a car cost (1205),
    on a restaurant bill a restaurant cost (1208). ``vat_write_offs`` froze,
    per document, the expense accounts and the DNA share at posting — that is
    the detail, so it is used rather than parking the whole 6404 on 1239.

    Returns ``None`` (caller falls back to 1239 with a note) when the frozen
    breakdowns do not add up to what 6404 carries in the P&L — a hand-booked
    6404 line, say — because a split that does not tie is not a split.
    """
    from komptine.vat import load_vat_write_offs

    by_code: dict[str, Decimal] = {}
    for write_off in load_vat_write_offs(conn).values():
        if write_off.expiry_year not in exercise:
            continue
        for item in write_off.breakdown:
            dna = Decimal(str(item["dna"]))
            if dna == ZERO:
                continue
            codes = {_dna_code(a, vehicle_accounts) for a in item["accounts"]}
            if len(codes) == 1 and None not in codes:
                code = codes.pop()
            else:
                code = _OTHER_DNA_CODE
                reason = (
                    M_(
                        "document with no booked nature, added back as DNA in full out of prudence",
                        fr="pièce sans nature comptabilisée, reprise en DNA en entier par prudence",
                    )
                    if not item["accounts"]
                    else M_(
                        "accounts {accounts} without a single code",
                        fr="comptes {accounts} sans code unique",
                        accounts=", ".join(item["accounts"]),
                    )
                )
                notes.append(
                    M_(
                        "Time-barred VAT (6404) of document {document}… ({amount}) declared in"
                        " 1239: {reason}.",
                        fr="TVA forclose (6404) de la pièce {document}… "
                        "({amount}) déclarée en 1239 : {reason}.",
                        document=item["document_id"][:8],
                        amount=biztax_amount(dna),
                        reason=reason,
                    )
                )
            by_code[code] = by_code.get(code, ZERO) + dna
    if sum(by_code.values(), ZERO).quantize(_Q) != row.non_deductible_amount.quantize(_Q):
        notes.append(
            M_(
                "Account 6404 ({amount}) declared in 1239: the detail of the exercise's VAT"
                " write-offs ({detail}) does not justify it in full.",
                fr="Compte 6404 ({amount}) déclaré en 1239 : le "
                "détail des write-offs TVA de l'exercice "
                "({detail}) ne le justifie pas en entier.",
                amount=biztax_amount(row.non_deductible_amount),
                detail=biztax_amount(sum(by_code.values(), ZERO)),
            )
        )
        return None
    return by_code


def _dna_section(conn, tax_return, exercise: tuple[int, ...], notes: list[str]):
    from komptine.vehicles import vehicle_income_deductibility_overrides

    vehicle_accounts: set[str] = set()
    for y in exercise:
        vehicle_accounts |= set(vehicle_income_deductibility_overrides(conn, y))

    by_code: dict[str, Decimal] = {}
    sources: dict[str, list[str]] = {}
    for row in tax_return.cadre_iii.rows:
        if row.account_code == VAT_WRITE_OFF_DNA_ACCOUNT:
            split = _write_off_dna_by_code(conn, exercise, vehicle_accounts, row, notes)
            if split is None:  # already noted: the whole 6404 stays on 1239
                split = {_OTHER_DNA_CODE: row.non_deductible_amount}
            for code, amount in split.items():
                by_code[code] = by_code.get(code, ZERO) + amount
                sources.setdefault(code, []).append(f"{row.account_code} {row.account_label}")
            continue
        if row.biztax_code:
            # A return-level DNA with its own code (the 1206 car-benefit share).
            code = row.biztax_code
        elif row.vehicle_id:
            # A car's own depreciation, limited at its art. 66 rate: its
            # dotation account (6302) says nothing about the car.
            code = "1205"
        else:
            code = _dna_code(row.account_code, vehicle_accounts)
        if code is None:
            code = _OTHER_DNA_CODE
            notes.append(
                M_(
                    "DNA of account {account} {label} ({amount}) declared in 1239 (other): to"
                    " reclassify if a specific code applies (a non-deductible VAT follows the"
                    " nature of the original expense).",
                    fr="DNA du compte {account} {label} "
                    "({amount}) déclarée en 1239 (autres) : "
                    "à reclasser si un code spécifique s'applique (une TVA non déductible suit "
                    "la nature de la dépense d'origine).",
                    account=row.account_code,
                    label=row.account_label,
                    amount=biztax_amount(row.non_deductible_amount),
                )
            )
        by_code[code] = by_code.get(code, ZERO) + row.non_deductible_amount
        sources.setdefault(code, []).append(f"{row.account_code} {row.account_label}".strip())

    total = tax_return.cadre_iii.total_dna.quantize(_Q)
    if sum(by_code.values(), ZERO).quantize(_Q) != total:
        raise ValueError(
            f"DNA per code {sum(by_code.values(), ZERO)} does not tie to Cadre III {total}"
        )
    lines = [
        FillLine(
            code,
            _DNA_LABELS[code],
            amount=by_code[code].quantize(_Q),
            source=(
                _share_dna_source(tax_return.cadre_iii)
                if code == "1217"
                else ", ".join(sources[code])
            ),
        )
        for code in sorted(by_code)
        if by_code[code] != ZERO
    ]
    lines.append(
        FillLine(
            "1240",
            M_(
                "Disallowed expenses and other items of the result",
                fr="Dépenses non admises et autres éléments du résultat",
            ),
            amount=total,
            computed=True,
        )
    )
    return (
        FillSection("275.1.A", M_("Disallowed expenses", fr="Dépenses non admises"), tuple(lines)),
        total,
    )


def _share_item_amount(item) -> str:
    """One share item and its amount, as the 1217 source and the 1052 blocker list them."""
    return M_(
        "{source}: {amount}",
        fr="{source} : {amount}",
        source=item.source,
        amount=biztax_amount(item.amount),
    )


def _share_dna_source(cadre_iii) -> str:
    """Where the 1217 add-back comes from, and the case it leaves to the filer."""
    parts = [_share_item_amount(item) for item in cadre_iii.share_items if item.kind != "reversal"]
    return M_(
        "art. 198 §1 7° CIR92 — {items} — {note}",
        items=join_messages(" ; ", parts),
        note=_LIQUIDATION_NOTE,
    )


def _share_reversal_blocker(cadre_iii, blockers: list[str]) -> None:
    """A reversal of a write-down on shares: 1052 is a fact komptine cannot establish."""
    reversals = [item for item in cadre_iii.share_items if item.kind == "reversal"]
    if not reversals:
        return
    detail = join_messages(" ; ", (_share_item_amount(item) for item in reversals))
    blockers.append(
        M_(
            "Reversal of a write-down on shares in the exercise ({detail}): included in the"
            " result, hence taxed. If the reversed write-down had been added back as a"
            " disallowed expense in an earlier period, the reversal is neutralised in 1052"
            " “Reversals of write-downs on shares previously added back as disallowed"
            " expenses” (upward adjustment of the opening reserves) — {product} cannot"
            " establish that it was: to decide and to enter by hand.",
            fr="Reprise de réduction de valeur sur actions ou parts dans l'exercice ({detail}) : "
            "comprise dans le résultat, donc imposée. Si la réduction de valeur reprise avait été "
            "rejetée en dépenses non admises lors d'une période antérieure, la reprise se "
            "neutralise en 1052 « Reprises de réductions de valeur sur actions antérieurement "
            "reprises dans les dépenses non admises » (adaptation en plus de la situation de début "
            "des réserves) — {product} ne peut pas établir qu'elle l'a été : à trancher et à"
            " saisir "
            "à la main.",
            detail=detail,
            product=display_name(),
        )
    )


def _provisions_explained(
    conn, start: Decimal, end: Decimal, prior_end: str, to_date: str, notes: list[str]
) -> bool:
    """Whether the recorded provisions account for the whole class 16 balance.

    They do when the provisions on record at both ends of the period are the
    balances the books carry: each one then has its tax treatment on record, the
    taxed ones in 1009. The start of the first answered exercise is what that
    answer states the books opened with. Otherwise the balance keeps its blocker.
    """
    from komptine import year_end

    if not (start or end):
        return False
    before = year_end.provisions_at(conn, prior_end, opening=True) or (ZERO, ZERO)
    after = year_end.provisions_at(conn, to_date) or (ZERO, ZERO)
    if before[0] != start or after[0] != end:
        return False
    exempt_start = before[0] - before[1]
    exempt_end = after[0] - after[1]
    exempt = [
        p for p in year_end.provisions_standing(conn, to_date) if p.tax == "exempt" and p.amount
    ]
    if exempt_start or exempt_end:
        notes.append(
            M_(
                "Provisions recorded as exempt: start {start}, end {end} ({detail}). They stay"
                " in the result as booked. Type them among the exempt reserves (codes 1101 to"
                " 1140) and attach form 204.3: for a company the exemption needs an obligation"
                " it contracted, or a legal or regulatory one other than accounting law (art."
                " 194 CIR92), and every condition of art. 48 CIR92 and of art. 24 to 27"
                " AR/CIR92.",
                fr="Provisions enregistrées comme exonérées : début {start}, fin {end}"
                " ({detail}). Elles restent dans le résultat telles que comptabilisées. À"
                " reprendre parmi les réserves exonérées (codes 1101 à 1140), avec le relevé"
                " 204.3 : pour une société, l'exonération suppose une obligation qu'elle a"
                " contractée, ou une obligation légale ou réglementaire autre que comptable"
                " (art. 194 CIR92), et toutes les conditions de l'art. 48 CIR92 et des art. 24"
                " à 27 AR/CIR92.",
                start=biztax_amount(exempt_start),
                end=biztax_amount(exempt_end),
                detail=" ; ".join(f"{p.label} {biztax_amount(p.amount)}" for p in exempt) or "—",
            )
        )
    return True


def _recorded_write_down_notes(conn, year_end, prior_end: str, to_date: str, notes) -> None:
    """The write-downs on customer invoices recorded as exempt: code 1101, form 204.3."""
    before = year_end.write_downs_standing(conn, prior_end)
    after = year_end.write_downs_standing(conn, to_date)
    start = sum((w.amount for w in before if w.tax_treatment == "exempt"), ZERO)
    exempt = [w for w in after if w.tax_treatment == "exempt" and w.amount]
    if not (start or exempt):
        return
    numbers = {}
    if exempt:  # a write-down reversed in full leaves none to name
        numbers = {
            r["id"]: r["document_number"]
            for r in conn.execute(
                "SELECT id, document_number FROM documents WHERE id IN ("
                + ",".join("?" * len(exempt))
                + ")",
                [w.document_id for w in exempt],
            ).fetchall()
        }
    notes.append(
        M_(
            "Write-downs on customer invoices recorded as exempt: exempt reserve 1101, start"
            " {start}, end {end} ({detail}). They stay in the result as booked. Attach form"
            " 204.3, receivable by receivable (art. 48 CIR92, art. 22 to 27 AR/CIR92).",
            fr="Réductions de valeur sur factures clients enregistrées comme exonérées : réserve"
            " exonérée 1101, début {start}, fin {end} ({detail}). Elles restent dans le"
            " résultat telles que comptabilisées. Joindre le relevé 204.3, créance par créance"
            " (art. 48 CIR92, art. 22 à 27 AR/CIR92).",
            start=biztax_amount(start),
            end=biztax_amount(sum((w.amount for w in exempt), ZERO)),
            detail=" ; ".join(
                f"{numbers.get(w.document_id, w.document_id)} {biztax_amount(w.amount)}"
                for w in exempt
            )
            or "—",
        )
    )


def _receivable_blocker(conn, from_date: str, to_date: str, blockers: list[str]) -> None:
    """A write-down or reversal on receivables: exempt only under art. 48, else 1020.

    The entries booked from a recorded decision (``year_end.set_write_down``) carry
    their tax treatment and are left out: what remains was booked by hand.
    """
    from komptine import year_end
    from komptine.write_downs import SECURITIES_RECEIVABLE_CONTRAS, receivable_write_downs

    movements = receivable_write_downs(
        conn, from_date, to_date, exclude_entries=year_end.recorded_write_down_entries(conn)
    )
    if not movements:
        return
    detail = join_messages(
        " ; ",
        (
            M_(
                "{account}: charged {charged}, reversals or uses {released}",
                fr="{account} : dotations {charged}, reprises ou utilisations {released}",
                account=m.account_code,
                charged=biztax_amount(m.charged),
                released=biztax_amount(m.released),
            )
            for m in movements
        ),
    )
    securities = ""
    if any(m.account_code.startswith(SECURITIES_RECEIVABLE_CONTRAS) for m in movements):
        securities = M_(
            " On 2819 / 2839 / 2859, a write-down on bonds or fixed-income securities (2812,"
            " 2832, 2852) is never exempt (art. 22 §1 1° AR/CIR92): taxed reserve 1020.",
            fr=" Sur 2819 / 2839 / 2859, une réduction de valeur sur des obligations ou titres à "
            "revenu fixe (2812, 2832, 2852) n'est jamais exonérée (art. 22 §1 1° AR/CIR92) : "
            "réserve imposable 1020.",
        )
    blockers.append(
        M_(
            "Write-downs on receivables in the exercise ({detail}): {product} leaves them in the"
            " result as booked (charge deducted, reversal taxed). They are exempt (exempt"
            " reserve 1101, form 204.3) only if every condition of art. 48 CIR92 and of art. 22"
            " to 27 AR/CIR92 is met: a loss of a professional nature, clearly specified, made"
            " likely by circumstances specific to that receivable that arose during the period"
            " (not a general risk), booked at closing on separate accounts and justified"
            " receivable by receivable. Otherwise, it is a taxed reserve (1020): to"
            " decide.{securities}",
            fr="Réductions de valeur sur créances dans l'exercice ({detail}) : {product} les"
            " laisse dans "
            "le résultat telles que comptabilisées (dotation déduite, reprise imposée). Elles ne "
            "sont exonérées (réserve exonérée 1101, relevé 204.3) "
            "que si toutes les conditions de l'art. 48 CIR92 et des art. 22 à 27 AR/CIR92 sont "
            "remplies : une perte de nature professionnelle, nettement précisée, rendue probable "
            "par des circonstances propres à cette créance survenues pendant la période (pas un "
            "risque général), comptabilisée à la clôture sur des comptes distincts et justifiée "
            "créance par créance. À défaut, c'est une réserve imposable (1020) : à"
            " trancher.{securities}",
            detail=detail,
            product=display_name(),
            securities=securities,
        )
    )


def _dividends_blocker(filing: dict, blockers: list[str]) -> None:
    section = filing.get("IV") or {}
    declared = {k: v for k, v in section.items() if k != "note" and v not in (None, "", "0")}
    for key, raw in declared.items():
        if Decimal(str(raw)) != ZERO:
            blockers.append(
                M_(
                    "Distributed dividends entered (cadre IV, {key} = {raw}): {product} neither"
                    " deducts them from the closing reserves (1008) nor splits them over 1301"
                    " to 1306 — to carry over by hand, with box 1322.",
                    fr="Dividendes distribués saisis (cadre IV, {key} = {raw}) : {product} ne les "
                    "retranche pas des réserves de fin (1008) et ne les ventile pas sur "
                    "1301 à 1306 — à reporter à la main, avec la case 1322.",
                    key=key,
                    raw=raw,
                    product=display_name(),
                )
            )


def _manual_cadre_blockers(filing: dict, blockers: list[str]) -> None:
    what = {
        "V": M_(
            "dividends received deduction (1433 and the detail 1631 to 1650)",
            fr="revenus définitivement taxés (1433 et le détail 1631 à 1650)",
        ),
        "IX": M_("separate assessments (1519 to 1528)", fr="cotisations distinctes (1519 à 1528)"),
        "XI": M_(
            "creditable withholding taxes and tax credits (1830 to 1859)",
            fr="précomptes et crédits d'impôt imputables (1830 à 1859)",
        ),
    }
    for section, where in what.items():
        data = filing.get(section) or {}
        for key, raw in data.items():
            if key == "note" or raw in (None, ""):
                continue
            if Decimal(str(raw)) != ZERO:
                blockers.append(
                    M_(
                        "Cadre {section} entered ({key} = {raw}): {product} does not place it on"
                        " a code — {where}, to carry over by hand.",
                        fr="Cadre {section} saisi ({key} = {raw}) : {product} ne le place pas sur"
                        " un "
                        "code — {where}, à reporter à la main.",
                        section=section,
                        key=key,
                        raw=raw,
                        product=display_name(),
                        where=where,
                    )
                )


def _vehicle_disposal_blockers(conn, exercise: tuple[int, ...], blockers: list[str]) -> None:
    """A car sold in the exercise whose result komptine cannot limit (art. 66 §1 CIR92).

    A loss is limited in the DNA (1205). What is left: a disposal with no
    recorded price or an undefined ratio, and a gain — its untaxed share has
    no code komptine knows how to place, so it is stated rather than guessed.
    """
    from komptine.vehicles import period_start_year, vehicle_disposals

    for y in exercise:
        disposals = vehicle_disposals(conn, y)
        blockers.extend(disposals.unresolved)
        for d in disposals.computed:
            # The ratio reads a 0 % the law leaves open, of a period before this exercise
            # (one of this exercise is already flagged, _vehicle_rate_blockers). Nothing to
            # limit at book value; a gain has its own review below, a loss is on 1205.
            earlier = [open_year for open_year in d.open_rate_years if open_year not in exercise]
            open_rate = (
                M_(
                    "Its depreciation of {years}, in the taxable period that began in {start},"
                    " was accepted at the 0 % of a car with CO2 emissions ordered from 1 January"
                    " 2026 (ordered on {ordered}; loi du 25.11.2021, art. 3, 5°), which art. 12"
                    " of that law applies to the periods that begin on or after 1 January 2026:"
                    " a rate still to be decided.",
                    fr="Ses amortissements de {years}, dans la période imposable commencée en"
                    " {start}, ont été admis aux 0 % d'une voiture émettant du CO2 commandée à"
                    " partir du 1er janvier 2026 (commandée le {ordered} ; loi du 25.11.2021,"
                    " art. 3, 5°), que l'art. 12 de cette loi applique aux périodes qui débutent"
                    " au plus tôt le 1er janvier 2026 : un taux encore à décider.",
                    years=", ".join(str(open_year) for open_year in earlier),
                    start=period_start_year(conn, earlier[0]),
                    ordered=d.vehicle.regime_date,
                )
                if earlier
                else None
            )
            if open_rate is not None and d.result < ZERO:
                blockers.append(
                    join_messages(
                        " ",
                        (
                            M_(
                                "Vehicle {asset} (asset #{asset_id}), disposed of on {date}"
                                " at a loss of {loss}.",
                                fr="Véhicule {asset} (actif #{asset_id}), cédé le {date} avec"
                                " une moins-value de {loss}.",
                                asset=d.asset_label,
                                asset_id=d.asset_id,
                                date=d.disposal_date,
                                loss=biztax_amount(-d.result),
                            ),
                            open_rate,
                            M_(
                                "The loss is limited by that ratio (art. 66 §1 CIR92): have the"
                                " rate confirmed before filing, or correct code 1205 by hand.",
                                fr="La moins-value est limitée par ce rapport (art. 66 §1"
                                " CIR92) : faire confirmer le taux avant le dépôt, ou corriger"
                                " le code 1205 à la main.",
                            ),
                        ),
                    )
                )
            if d.untaxed_gain > ZERO:
                gain = M_(
                    "Capital gain on a vehicle ({asset}, asset #{asset_id}, disposed of on"
                    " {date}): {result}, of which {untaxed} not taxable according to the"
                    " ratio between allowed and booked depreciation (art. 66 §1 CIR92) —"
                    " {product} does not place it on a code: to handle by hand.",
                    fr="Plus-value sur véhicule ({asset}, actif #{asset_id}, cédé le "
                    "{date}) : {result}, dont "
                    "{untaxed} non imposable selon le rapport entre "
                    "amortissements admis et comptabilisés (art. 66 §1 CIR92) — {product}"
                    " ne la "
                    "place pas sur un code : à traiter à la main.",
                    asset=d.asset_label,
                    asset_id=d.asset_id,
                    date=d.disposal_date,
                    result=biztax_amount(d.result),
                    untaxed=biztax_amount(d.untaxed_gain),
                    product=display_name(),
                )
                blockers.append(
                    gain if open_rate is None else join_messages(" ", (gain, open_rate))
                )


def _vehicle_rate_blockers(conn, exercise: tuple[int, ...], blockers: list[str]) -> None:
    """A car deducted at 0 % where the law gives no clear rate: for a human to decide.

    A car with CO2 emissions ordered from 1 January 2026 is deducted at 0 % (loi du
    25.11.2021, art. 3, 5°), but art. 12 of that law applies that 0 % to the taxable
    periods that begin on or after 1 January 2026 only, and no official answer covers a
    period begun before (:func:`komptine.vehicles.zero_rate_to_review`). The 0 % stays
    computed, the cautious reading; this blocker keeps it from being filed unseen.
    """
    from komptine.vehicles import period_start_year, zero_rate_to_review

    cars = {}
    for y in exercise:
        for vehicle in zero_rate_to_review(conn, y):
            cars.setdefault(vehicle.id, vehicle)
    if not cars:
        return
    start_year = period_start_year(conn, exercise[0])
    for vehicle in cars.values():
        blockers.append(
            M_(
                "Vehicle {car}, ordered on {ordered}, in a taxable period that began in"
                " {start}: {product} deducts none of its costs, the 0 % of a car with CO2"
                " emissions ordered from 1 January 2026 (loi du 25.11.2021, art. 3, 5°). Art. 12"
                " of that law applies it to the periods that begin on or after 1 January 2026,"
                " and no official answer covers a period begun before. 0 % is the cautious"
                " reading: have it confirmed before filing, or correct code 1205 by hand at the"
                " rate decided.",
                fr="Véhicule {car}, commandé le {ordered}, dans une période imposable commencée"
                " en {start} : {product} ne déduit aucun de ses frais, les 0 % d'une voiture"
                " émettant du CO2 commandée à partir du 1er janvier 2026 (loi du 25.11.2021, art."
                " 3, 5°)."
                " L'art. 12 de cette loi les applique aux périodes qui débutent au plus tôt le"
                " 1er janvier 2026, et aucune réponse officielle ne vise une période commencée"
                " avant. 0 % est la lecture prudente : la faire confirmer avant le dépôt, ou"
                " corriger le code 1205 à la main au taux décidé.",
                car=vehicle.description,
                ordered=vehicle.regime_date,
                start=start_year,
                product=display_name(),
            )
        )


def _lost_vat_rate_blockers(conn, exercise: tuple[int, ...], blockers: list[str]) -> None:
    """Lost VAT written off in the exercise on the costs of a car whose 0 % is open.

    The write-off splits a document's VAT by the nature of its costs; on a car ordered from
    1 January 2026, in a period begun before, that nature's rate is the open question of
    :func:`_vehicle_rate_blockers`, so the document is added back in full by prudence and
    marked (``open_vehicle_rate`` in the frozen breakdown) until its rate is recorded
    (``lost_vat_rate_overrides``). A breakdown frozen before the mark holds none.

    While the exercise's return is open, the split booked is also read again against
    today's (``vat.lost_vat_breakdown``): a rate that changed since the posting — a car's
    order date or CO2 corrected, a mapping, a recorded rate — would otherwise stay declared
    as booked. A document whose add-back differs blocks until the write-off is booked again.
    """
    import datetime

    from komptine.vat import load_vat_write_offs, lost_vat_breakdown
    from komptine.year_close import is_biztax_filed

    open_return = not is_biztax_filed(conn, exercise[-1])
    for write_off in load_vat_write_offs(conn).values():
        if write_off.expiry_year not in exercise:
            continue
        if open_return:
            # The day after the window closed: the pool as the posting saw it, by its date.
            pool = lost_vat_breakdown(
                conn, today=datetime.date(write_off.expiry_year + 1, 1, 1)
            ).get(write_off.expiry_year)
            today = {d.document_id: d.dna for d in (pool.documents if pool else ())}
            for item in write_off.breakdown:
                booked = Decimal(str(item["dna"]))
                now = today.get(item["document_id"])
                if now is None or now == booked:
                    continue  # a document out of the pool is the VAT page's own warning
                blockers.append(
                    M_(
                        "Time-barred VAT written off in {year}: document {document} was booked"
                        " with {booked} added back, where its split today adds back {now} (the"
                        " rate of its costs changed since: a car's order date or CO2, a"
                        " mapping, a recorded rate). Before filing, delete the write-off and"
                        " book it again, or record the document's rate (komptine vat"
                        ' set-lost-rate {document} --rate <0..1> --basis "<why>").',
                        fr="TVA forclose passée en perte en {year} : la pièce {document} a été"
                        " comptabilisée avec {booked} repris, là où sa répartition reprend"
                        " aujourd'hui {now} (le taux de ses frais a changé depuis : date de"
                        " commande ou CO2 d'une voiture, affectation, taux enregistré). Avant le"
                        " dépôt, supprimer la perte et la passer à nouveau, ou enregistrer le"
                        " taux de la pièce (komptine vat set-lost-rate {document} --rate <0..1>"
                        ' --basis "<why>").',
                        year=write_off.expiry_year,
                        document=item["document_id"],
                        booked=biztax_amount(booked),
                        now=biztax_amount(now),
                    )
                )
        for item in write_off.breakdown:
            if not item.get("open_vehicle_rate"):  # absent from an older breakdown
                continue
            blockers.append(
                M_(
                    "Time-barred VAT written off in {year}: document {document} ({amount}) was"
                    " booked on {accounts}, the costs of a car whose 0 % the law leaves open"
                    " (ordered from 1 January 2026, in a period begun before: loi du"
                    " 25.11.2021, art. 3, 5° and art. 12), and is added back in full by"
                    " prudence. Decide its rate before filing: delete the write-off, record"
                    " the rate (komptine vat set-lost-rate {document} --rate <0..1> --basis"
                    ' "<why>"), then book the write-off again.',
                    fr="TVA forclose passée en perte en {year} : la pièce {document} ({amount})"
                    " a été comptabilisée en {accounts}, les frais d'une voiture dont la loi"
                    " laisse les 0 % ouverts (commandée à partir du 1er janvier 2026, dans une"
                    " période commencée avant : loi du 25.11.2021, art. 3, 5° et art. 12), et"
                    " est reprise en entier par prudence. Décider son taux avant le dépôt :"
                    " supprimer la perte, enregistrer le taux (komptine vat set-lost-rate"
                    ' {document} --rate <0..1> --basis "<why>"), puis passer la perte à'
                    " nouveau.",
                    year=write_off.expiry_year,
                    document=item["document_id"],
                    amount=biztax_amount(Decimal(str(item["vat"]))),
                    accounts=", ".join(item["accounts"]),
                )
            )


def _deposited_provision_blocker(conn, year: int, fiscal, blockers: list[str]) -> None:
    """Deposited accounts whose provision komptine now computes otherwise, unrecorded.

    The 670/450 is computed on every read: a rule reaching an exercise whose accounts are
    deposited, and whose return is still open, moves the provision the deposit carried,
    and without a record of it (``filed_provision``) the deposited accounts move with it and
    no later exercise takes the difference. The year-close snapshot holds what was frozen
    (``year_close.snapshot_tax_provision``): named here, it is recorded by hand, on the
    deposit's reference — a snapshot is komptine's own figure, not the deposit itself.
    """
    from komptine.biztax import load_filed_provision
    from komptine.year_close import is_bnb_filed, snapshot_tax_provision

    if not is_bnb_filed(conn, year) or load_filed_provision(conn, year) is not None:
        return
    deposited = snapshot_tax_provision(conn, year)
    computed = fiscal.total_with_majoration.quantize(_Q)
    if deposited is None or deposited == computed:
        return
    blockers.append(
        M_(
            "The annual accounts of {year} are deposited with a tax provision of {deposited}"
            " (their year-close snapshot), and {product} now computes {computed} for the"
            " exercise. Record the deposited provision before filing (komptine biztax"
            " set-filed-provision --year {year} --amount {amount} --basis \"<the deposit's"
            ' reference>" --username <you>): the deposited accounts keep it, and the first'
            " exercise not deposited takes the difference.",
            fr="Les comptes annuels de {year} sont déposés avec une provision pour impôt de"
            " {deposited} (leur clôture d'exercice), et {product} calcule désormais {computed}"
            " pour l'exercice. Enregistrer la provision déposée avant de déposer la"
            " déclaration (komptine biztax set-filed-provision --year {year} --amount {amount}"
            ' --basis "<the deposit\'s reference>" --username <you>) : les comptes déposés la'
            " gardent, et le premier exercice non déposé prend la différence.",
            year=year,
            deposited=biztax_amount(deposited),
            computed=biztax_amount(computed),
            amount=deposited,
            product=display_name(),
        )
    )


def _profit_sections(fiscal, profit_plus_dna: Decimal, blockers: list[str]):
    """Détail des bénéfices, the « Répartition suivant provenance » grid, the base.

    The grid has three columns (exonéré par convention / non exonéré par
    convention / belge) and BizTax checks it against the loss block: 1722 must
    equal the negative part of 1490, which it derives from 1431. So 1431 is the
    one figure of the grid that must be TYPED — and in the « Belge » column,
    komptine modelling no treaty-exempt foreign income (f-rcorp-2911 is what an
    empty 1431 produces on a loss year).
    """
    if fiscal.loss_deduction_blocked:
        blockers.append(
            M_(
                "Exercise under the deduction ban (art. 206/3 §1 CIR92, basis: {basis}): split"
                " the items concerned into 1420/1421 by hand — the sheet does not know which.",
                fr="Exercice sous interdiction de déduction (art. 206/3 §1 CIR92, base : "
                "{basis}) : ventiler les éléments visés en 1420/1421 à la "
                "main — la fiche ne sait pas lesquels.",
                basis=fiscal.loss_block_basis,
            )
        )
    # The 1206 car-benefit share is carved out of the result (1420) before any
    # deduction, and comes back in the base (1460): art. 206/3 §1 CIR92.
    carved = fiscal.car_benefit_dna
    deductible = (profit_plus_dna - carved).quantize(_Q)
    detail_lines = [
        FillLine(
            "1410",
            M_("Result of the taxable period", fr="Résultat de la période imposable"),
            amount=profit_plus_dna,
            computed=True,
            source="1080 + 1240 + 1320",
        ),
    ]
    if carved:
        detail_lines += [
            FillLine(
                "1420",
                M_(
                    "Items of the result to which the deduction ban applies",
                    fr="Eléments du résultat sur lesquels s'applique l'interdiction de déduction",
                ),
                amount=carved,
                computed=True,
                source=M_(
                    "= (1206) car benefit-in-kind share — the website takes it from 1206",
                    fr="= (1206) quotité ATN voiture — le site la reprend de 1206",
                ),
            ),
            FillLine(
                "1427",
                M_(
                    "Result after applying the deduction ban",
                    fr="Résultat après application de l'interdiction de déduction",
                ),
                amount=deductible,
                computed=True,
                source="1410 − 1420",
            ),
        ]
    detail_lines.append(
        FillLine(
            "1430",
            M_("Remaining result", fr="Résultat subsistant"),
            amount=deductible,
            computed=True,
        )
    )
    detail = FillSection(
        "275.1.A", M_("Detail of the profits", fr="Détail des bénéfices"), tuple(detail_lines)
    )
    grid = [
        FillLine(
            "1431",
            M_(
                "Remaining result by origin — “Belgian” column",
                fr="Résultat subsistant suivant sa provenance — colonne « Belge »",
            ),
            amount=deductible,
            source=M_(
                "TO ENTER: the whole result is of Belgian origin (no treaty-exempt income is"
                " modelled)",
                fr="À SAISIR : tout le résultat est d'origine belge (aucun revenu exonéré "
                "par convention n'est modélisé)",
            ),
        ),
        FillLine(
            "1490",
            M_(
                "Remaining result by origin after corrections — “Belgian”",
                fr="Résultat subsistant suivant sa provenance après corrections — « Belge »",
            ),
            amount=deductible,
            computed=True,
            source=M_(
                "= 1431 (no correction 1485 to 1487)",
                fr="= 1431 (aucune correction 1485 à 1487)",
            ),
        ),
    ]
    if fiscal.liberalites_deduction:
        grid.append(
            FillLine(
                "1432",
                M_("Non-taxable items — “Belgian”", fr="Éléments non imposables — « Belge »"),
                amount=fiscal.liberalites_deduction,
                source=M_("1601 exempt gifts", fr="1601 libéralités exonérées"),
            )
        )
    grid.append(
        FillLine(
            "1437",
            M_("Investment deduction — “Belgian”", fr="Déduction pour investissement — « Belge »"),
            amount=fiscal.investment_deduction,
            source=M_("= 1437.1 of form 275U", fr="= 1437.1 du relevé 275U"),
        )
    )
    grid.append(
        FillLine(
            "1436",
            M_("Prior losses — “Belgian”", fr="Pertes antérieures — « Belge »"),
            amount=fiscal.losses_consumed,
        )
    )
    grid.append(
        FillLine(
            "1450",
            M_(
                "Remaining profit by origin — “Belgian”",
                fr="Bénéfice subsistant suivant sa provenance — « Belge »",
            ),
            # Before the carved-out 1206 share comes back: 1460 = 1450 + 1206.
            amount=(fiscal.taxable_base - carved).quantize(_Q),
            computed=True,
        )
    )
    provenance = FillSection(
        "275.1.A",
        M_(
            "Breakdown by origin — everything in the “Belgian” column",
            fr="Répartition suivant provenance — tout dans la colonne « Belge »",
        ),
        tuple(grid),
        note=M_(
            "Columns “Exempt by treaty” and “Not exempt by treaty”: empty; 1485, 1486, 1487:"
            " empty. BizTax requires 1722 = negative part of 1490 — an empty 1431 gives the"
            " error f-rcorp-2911.",
            fr="Colonnes « Exonéré par convention » et « Non exonéré par convention » : vides ; "
            "1485, 1486, 1487 : vides. BizTax exige 1722 = partie négative de 1490 — un 1431 "
            "vide donne l'erreur f-rcorp-2911.",
        ),
    )
    base = FillSection(
        "275.1.A",
        M_("Taxable base", fr="Base imposable"),
        (
            FillLine(
                "1460",
                M_("Taxable at the standard rate", fr="Imposable au taux normal"),
                amount=fiscal.taxable_base,
                computed=True,
                source=(
                    M_(
                        "(1450) + (1206): the car benefit-in-kind share is taxed even in a loss"
                        " year",
                        fr="(1450) + (1206) : la quotité ATN voiture est imposée même en perte",
                    )
                    if carved
                    else ""
                ),
            ),
        ),
    )
    return detail, provenance, base


def _negative(value: Decimal) -> Decimal:
    """A loss as the form's N / (-) codes carry it: negative, and never « -0,00 »."""
    return -value.quantize(_Q) if value else ZERO


def _losses_section(fiscal, fiscal_result: Decimal):
    period_loss = -fiscal_result if fiscal_result < ZERO else ZERO
    return FillSection(
        "275.1.A",
        M_("Recoverable losses", fr="Pertes récupérables"),
        (
            FillLine(
                "1721",
                M_(
                    "Balance of recoverable prior losses",
                    fr="Solde des pertes antérieures récupérables",
                ),
                amount=_negative(fiscal.opening_fiscal_losses),
            ),
            # 1723 is the one line of the block the form does not mark N.
            FillLine(
                "1723",
                M_("Losses recovered", fr="Pertes récupérées"),
                amount=fiscal.losses_consumed,
            ),
            FillLine(
                "1722",
                M_("Loss of the taxable period", fr="Perte de la période imposable"),
                amount=_negative(period_loss),
            ),
            FillLine(
                "1730",
                M_(
                    "Loss to carry forward to the next taxable period",
                    fr="Perte à reporter sur la période imposable suivante",
                ),
                amount=_negative(fiscal.remaining_fiscal_losses),
                source=M_(
                    "TAX stock: ≠ accounting loss carried forward (14) — the DNA, the investment"
                    " deduction and the exercises under the deduction ban (art. 206/3) keep it"
                    " apart",
                    fr="stock FISCAL : ≠ perte reportée comptable (14) — les DNA, la "
                    "déduction pour investissement et les exercices sous interdiction de "
                    "déduction (art. 206/3) l'en écartent",
                ),
            ),
        ),
        note=M_(
            "Codes marked N / (-) on the form (1721, 1722, 1730): negative amounts, entered with"
            " the “-” sign. 1723 is positive.",
            fr="Codes marqués N / (-) sur le formulaire (1721, 1722, 1730) : montants négatifs, "
            "saisis avec le signe « - ». 1723 est positif.",
        ),
    )


def _yes_no(flag: bool) -> str:
    return M_("Yes", fr="Oui") if flag else M_("No", fr="Non")


def _rates_section(conn, year: int, tax_return, fiscal, notes: list[str]):
    from komptine.biztax import art218_exemption_window, load_advance_payments

    small = tax_return.cadre_vi.small_company
    window = art218_exemption_window(conn, year)
    if window.period_index is not None and small is not None:
        answer_1496 = _yes_no(small and window.period_index <= 4)
        source_1496 = M_(
            "{detail}; small company: {answer}",
            fr="{detail} ; petite société : {answer}",
            detail=window.detail,
            answer=_yes_no(small),
        )
    elif window.predates_books:
        answer_1496 = _yes_no(False)
        source_1496 = window.detail
    else:
        answer_1496 = None
        source_1496 = window.detail
        notes.append(
            M_(
                "Code 1496 to answer by hand: {detail}.",
                fr="Code 1496 à répondre à la main : {detail}.",
                detail=window.detail,
            )
        )
    payments = load_advance_payments(conn, year)
    return FillSection(
        "275.1.A",
        M_(
            "Limitation of deductions, rates and advance payments",
            fr="Limitation des déductions, taux et versements anticipés",
        ),
        (
            FillLine(
                "1496",
                M_(
                    "One of the first four taxable periods of a small company",
                    fr="Une des quatre premières périodes imposables d'une petite société",
                ),
                answer=answer_1496,
                source=source_1496,
            ),
            FillLine(
                "1754",
                M_(
                    "Entitled to the reduced rate of 20 % on the first 100.000 € bracket",
                    fr="Droit au taux réduit de 20 % sur la première tranche de 100.000 €",
                ),
                answer=_yes_no(fiscal.is_sme),
                source=M_(
                    "SME rate decision (art. 215 CIR92)",
                    fr="décision taux PME (art. 215 CIR92)",
                ),
            ),
            FillLine(
                "1801",
                M_(
                    "One of the first three financial years of a small company",
                    fr="Un des trois premiers exercices d'une petite société",
                ),
                answer=_yes_no(fiscal.va_majoration.exempt),
                source=M_(
                    "exemption from the surcharge (art. 218 §2) recorded",
                    fr="exonération de la majoration (art. 218 §2) enregistrée",
                ),
            ),
            FillLine(
                "1810",
                M_(
                    "Advance payments to take into account",
                    fr="Versements anticipés à prendre en considération",
                ),
                amount=payments.total.quantize(_Q),
                source="cadre X",
            ),
        ),
    )


#: Income of the company's normal activity, for art. 1:24 CSA: operating and
#: financial products (70 to 75) — never the non-recurring ones (76).
_NORMAL_ACTIVITY_PRODUCTS = ("70", "71", "72", "73", "74", "75")


def size_turnover(conn, exercise: tuple[int, ...]) -> tuple[Decimal, str]:
    """The « chiffre d'affaires net » of the art. 1:24 CSA size test, and why.

    Rubric 70 as a rule — but « lorsque plus de la moitié des produits
    résultant de l'activité normale d'une société sont des produits non visés
    par la définition du poste "chiffre d'affaires net" », the criterion is
    « le total des produits d'exploitation et financiers à l'exclusion des
    produits non récurrents ». A company whose income is mostly rents (74) or
    interest (75) would otherwise declare a turnover a fraction of its income.

    Read off the income statement AS PRESENTED (``profit_and_loss``), where
    652/752 and 655/755 are netted — the figures of the deposited accounts —
    not the gross pre-tax rows, which would count a gain its offsetting loss
    cancels.
    """
    from komptine.reports import profit_and_loss

    turnover = products = ZERO
    cache: dict = {}
    for y in exercise:
        for row in profit_and_loss(conn, f"{y}-01-01", f"{y}-12-31", _cache=cache).rows:
            if row.account_code.startswith("70"):
                turnover += row.amount
            if row.account_code.startswith(_NORMAL_ACTIVITY_PRODUCTS):
                products += row.amount
    turnover, products = turnover.quantize(_Q), products.quantize(_Q)
    if turnover * 2 < products:
        return products, M_(
            "art. 1:24 CSA: the turnover (accounts 70, {turnover}) is less than half of the"
            " income from normal activity — total operating and financial income excluding"
            " non-recurring income (accounts 70 to 75)",
            fr="art. 1:24 CSA : le chiffre d'affaires (comptes 70, {turnover}) "
            "est moins de la moitié des produits de l'activité normale — total des produits "
            "d'exploitation et financiers hors non récurrents (comptes 70 à 75)",
            turnover=biztax_amount(turnover),
        )
    return turnover, M_("accounts 70 of the exercise", fr="comptes 70 de l'exercice")


@dataclass(frozen=True)
class CompanySize:
    """One company's art. 1:24 CSA size figures for the exercise ending in a year."""

    #: Average FTE from the deposited social balance sheet (code 1003), or
    #: None when that section was never filled.
    fte: Decimal | None
    turnover: Decimal
    turnover_source: str
    total_assets: Decimal


def company_size(conn, year: int) -> CompanySize:
    """The size figures of the fiscal exercise ending in ``year``.

    Raises ``ValueError`` when no exercise of this company ends in ``year``
    (a stub year inside a long first exercise).
    """
    import json

    from komptine.biztax import exercise_for_year
    from komptine.reports import filed_balance_sheet

    exercise = exercise_for_year(conn, year)
    if exercise[-1] != year:
        raise ValueError(f"{year} is a stub year of fiscal exercise {exercise[0]}–{exercise[-1]}")
    turnover, turnover_source = size_turnover(conn, exercise)
    # The balance sheet AS FILED: present_balance_sheet applies the Belgian
    # non-compensation rule the BNB deposit applies (a receivable account in
    # credit is a debt, grossed up to the liabilities). The raw balance_sheet()
    # nets it inside the assets and totals less (e.g. by a receivable account in
    # credit).
    closing = f"{year}-12-31"
    total_assets = filed_balance_sheet(conn, closing).total_assets
    fte = None
    row = conn.execute(
        "SELECT data FROM bnb_filing_data WHERE year = ? AND section_key = 'social'", (year,)
    ).fetchone()
    if row is not None:
        social = json.loads(row["data"])
        if social.get("sans_objet"):
            # A bilan social filed « sans objet » is the deposit's own statement
            # that the company had no staff — the BNB export emits 1003 = 0.00
            # for it — so it is zero FTE, not an unanswered question.
            fte = Decimal("0")
        elif social.get("1003") not in (None, ""):
            fte = Decimal(str(social["1003"]))
    return CompanySize(
        fte=fte,
        turnover=turnover,
        turnover_source=turnover_source,
        total_assets=total_assets.quantize(_Q),
    )


def _company_name(conn) -> str:
    row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
    if row is None or not str(row["value"] or "").strip():
        raise ValueError("company_info.name is not set")
    return row["value"]


def _fte_text(fte: Decimal) -> str:
    return f"{fte:f}".replace(".", ",")


@contextmanager
def linked_company_connection(conn, year: int):
    """The linked company's database, for the consolidated size codes — or None.

    Opened only when ``year``'s recorded 1871 decision is « linked » AND this
    instance has an intercompany connection (``INTERCOMPANY_DB_URL``); the
    fill sheet turns a missing one into a blocker, never into standalone
    figures. Closed on exit.
    """
    import os

    from komptine.biztax import load_linked_companies
    from komptine.company import is_sole_proprietor

    if is_sole_proprietor(conn):
        yield None
        return
    decision = load_linked_companies(conn, year)
    if decision is None or not decision.linked or not os.environ.get("INTERCOMPANY_DB_URL"):
        yield None
        return
    from komptine.intercompany import get_intercompany_connection

    remote = get_intercompany_connection()
    try:
        yield remote
    finally:
        remote._close_real()


def _linked_size(conn, year: int, decision, linked_conn, blockers: list[str]):
    """The linked company's size, or None with the reason appended to ``blockers``."""
    from komptine.biztax import normalize_enterprise_number

    named = ", ".join(decision.enterprise_numbers)
    if len(decision.enterprise_numbers) > 1:
        blockers.append(
            M_(
                "1871 = Yes with several linked companies ({named}): {product} consolidates only"
                " one linked company (its intercompany connection) — 1872 to 1874 to add up by"
                " hand.",
                fr="1871 = Oui avec plusieurs sociétés liées ({named}) : {product} ne consolide"
                " qu'une "
                "société liée (sa connexion intercompany) — 1872 à 1874 à additionner à la main.",
                named=named,
                product=display_name(),
            )
        )
        return None
    if linked_conn is None:
        blockers.append(
            M_(
                "1871 = Yes: 1872 to 1874 are declared on a consolidated basis with {named}"
                " (art. 1:24 §6 CSA), but this instance has no connection to its database"
                " (INTERCOMPANY_DB_URL / INTERCOMPANY_AUTH_TOKEN) — to add up by hand.",
                fr="1871 = Oui : 1872 à 1874 se déclarent sur base consolidée avec {named} "
                "(art. 1:24 §6 CSA), mais cette instance n'a pas de connexion à sa base "
                "(INTERCOMPANY_DB_URL / INTERCOMPANY_AUTH_TOKEN) — à additionner à la main.",
                named=named,
            )
        )
        return None
    row = linked_conn.execute("SELECT value FROM company_info WHERE key = 'vat_number'").fetchone()
    remote_number = normalize_enterprise_number(row["value"]) if row else None
    if remote_number != decision.enterprise_numbers[0]:
        blockers.append(
            M_(
                "1871 = Yes with {named}, but the intercompany connection leads to {remote} —"
                " 1872 to 1874 not consolidated.",
                fr="1871 = Oui avec {named}, mais la connexion intercompany mène à "
                "{remote} — 1872 à 1874 non consolidés.",
                named=named,
                remote=remote_number
                or M_("a company without a number", fr="une société sans numéro"),
            )
        )
        return None
    try:
        return company_size(linked_conn, year)
    except ValueError as exc:
        blockers.append(
            M_(
                "1871 = Yes: the linked company {named} has no exercise closed in {year}"
                " ({error}) — 1872 to 1874 to consolidate by hand.",
                fr="1871 = Oui : la société liée {named} n'a pas d'exercice clôturé en {year} "
                "({error}) — 1872 à 1874 à consolider à la main.",
                named=named,
                year=year,
                error=str(exc),
            )
        )
        return None


def _size_section(
    conn, year: int, notes: list[str], blockers: list[str], linked_conn
) -> FillSection:
    from komptine.biztax import load_linked_companies

    own = company_size(conn, year)
    decision = load_linked_companies(conn, year)
    linked = None
    if decision is None:
        answer_1871, source_1871 = None, M_("to complete", fr="à compléter")
        notes.append(
            M_(
                "Code 1871 (company linked to one or more other companies, art. 1:20 CSA) to"
                " tick by hand: no decision recorded (komptine biztax set-linked --year …"
                " --with … or --not-linked, --basis … --username …). If “Yes”, 1872 to 1874"
                " are to be given on a consolidated basis (art. 1:24 §6 CSA) — the amounts"
                " below are those of the company alone.",
                fr="Code 1871 (société liée à une ou plusieurs autres sociétés, art. 1:20 CSA) "
                "à cocher à la main : aucune décision enregistrée (komptine biztax set-linked "
                "--year … --with … ou --not-linked, --basis … --username …). "
                "Si « Oui », 1872 à 1874 sont à donner sur base consolidée (art. 1:24 §6 CSA) — "
                "les montants ci-dessous sont ceux de la société seule.",
            )
        )
    else:
        answer_1871 = _yes_no(decision.linked)
        source_1871 = M_(
            "recorded decision: {basis}", fr="décision enregistrée : {basis}", basis=decision.basis
        )
        if decision.linked:
            linked = _linked_size(conn, year, decision, linked_conn, blockers)

    if decision is not None and decision.linked:
        if linked is None:
            fte = turnover = total = None
            fte_source = turnover_source = total_source = M_(
                "to complete: sum consolidated with the linked company (see “Resolve before"
                " filing”)",
                fr="à compléter : somme consolidée avec la société liée (voir « À résoudre »)",
            )
        else:
            own_name, linked_name = _company_name(conn), _company_name(linked_conn)
            both = f"{own_name} + {linked_name}"
            simple = M_(
                "simple consolidation (art. 1:24 §6 CSA), without intra-group elimination",
                fr="consolidation simple (art. 1:24 §6 CSA), sans élimination intragroupe",
            )
            fte = None if own.fte is None or linked.fte is None else own.fte + linked.fte
            fte_source = (
                M_(
                    "{simple}: {both}, filed social balance sheet code 1003 ({own} + {linked})",
                    fr="{simple} : {both}, bilan social déposé code 1003 ({own} + {linked})",
                    simple=simple,
                    both=both,
                    own=_fte_text(own.fte),
                    linked=_fte_text(linked.fte),
                )
                if fte is not None
                else M_(
                    "to complete: average FTE missing from the social balance sheet of one of the"
                    " companies",
                    fr="à compléter : moyenne ETP manquante au bilan social d'une des sociétés",
                )
            )
            turnover = own.turnover + linked.turnover
            turnover_source = M_(
                "{simple}: {own_name} {own_turnover} + {linked_name} {linked_turnover}",
                fr="{simple} : {own_name} {own_turnover} + {linked_name} {linked_turnover}",
                simple=simple,
                own_name=own_name,
                own_turnover=biztax_amount(own.turnover),
                linked_name=linked_name,
                linked_turnover=biztax_amount(linked.turnover),
            )
            total = own.total_assets + linked.total_assets
            total_source = M_(
                "{simple}: balance sheets at {date} as filed, {own_name} {own_total} +"
                " {linked_name} {linked_total}",
                fr="{simple} : bilans au {date} tels que déposés, {own_name} "
                "{own_total} + {linked_name} "
                "{linked_total}",
                simple=simple,
                date=f"{year}-12-31",
                own_name=own_name,
                own_total=biztax_amount(own.total_assets),
                linked_name=linked_name,
                linked_total=biztax_amount(linked.total_assets),
            )
    else:
        fte = own.fte
        fte_source = (
            M_(
                "social balance sheet filed with the NBB, code 1003 (average number of employees"
                " in FTE)",
                fr="bilan social déposé à la BNB, code 1003 (nombre moyen de travailleurs en ETP)",
            )
            if fte is not None
            else M_(
                "to complete: annual average in FTE", fr="à compléter : moyenne annuelle en ETP"
            )
        )
        turnover, turnover_source = own.turnover, own.turnover_source
        total = own.total_assets
        total_source = M_(
            "balance sheet at {date} as filed with the NBB (without offsetting)",
            fr="bilan au {date} tel que déposé à la BNB (sans compensation)",
            date=f"{year}-12-31",
        )
    if fte is None:
        notes.append(
            M_(
                "Code 1872 (employees, annual average FTE) to complete by hand.",
                fr="Code 1872 (travailleurs, moyenne annuelle ETP) à compléter à la main.",
            )
        )
    return FillSection(
        "275.1.A",
        M_("Size of the company", fr="Taille de la société"),
        (
            FillLine(
                "1871",
                M_(
                    "The company is linked to one or more other companies",
                    fr="La société est liée à une ou plusieurs autres sociétés",
                ),
                answer=answer_1871,
                source=source_1871,
            ),
            FillLine(
                "1872",
                M_(
                    "Number of employees, annual average",
                    fr="Nombre de travailleurs, en moyenne annuelle",
                ),
                answer=None if fte is None else _fte_text(fte),
                source=fte_source,
            ),
            FillLine(
                "1873",
                M_(
                    "Annual net turnover, excluding VAT",
                    fr="Chiffre d'affaires net annuel, hors TVA",
                ),
                amount=turnover,
                source=turnover_source,
            ),
            FillLine(
                "1874",
                M_("Balance sheet total", fr="Total du bilan"),
                amount=total,
                source=total_source,
            ),
        ),
    )


def _rate_text(rate: Decimal) -> str:
    return f"{rate.normalize():f} %".replace(".", ",")


def _form275u_grid(result, blockers: list[str]) -> list[FillSection]:
    """The investment grid: one section per block of the form a column sits in.

    Its cells carry no code — a block heading, a column heading and a row
    letter locate them — so each line's ``code`` is the form's row letter and
    the section title is the block path. Only the value row is typed.
    """
    from komptine.form275u import REFORM_LAYOUT_FROM_AY, grid_placement

    sections: list[FillSection] = []
    for column in result.columns:
        placement = grid_placement(
            column, result.assessment_year, small_company=result.small_company
        )
        rate = _rate_text(column.rate)
        if placement is None:
            # An older relevé, or a column the EI 2026 grid was never mapped
            # for: say which figure it is, never pretend to know the cell.
            if result.assessment_year >= REFORM_LAYOUT_FROM_AY:
                blockers.append(
                    M_(
                        "275U: column “{column}” at {rate} — grid box not identified on the"
                        " form, to place by hand",
                        fr="275U : colonne « {column} » à {rate} — case de la grille non "
                        "identifiée sur le relevé, à placer à la main",
                        column=column.label,
                        rate=rate,
                    )
                )
            sections.append(
                FillSection(
                    "275U",
                    M_(
                        "Grid — column “{column}” (Percent.: {rate})",
                        fr="Grille — colonne « {column} » (Pourcent. : {rate})",
                        column=column.label,
                        rate=rate,
                    ),
                    (
                        FillLine(
                            "",
                            M_(
                                "Investment or cost value",
                                fr="Valeur d'investissement ou de revient",
                            ),
                            amount=column.investment_value,
                        ),
                        FillLine(
                            "",
                            M_(
                                "In one go (value × percentage)",
                                fr="En une fois (valeur × pourcentage)",
                            ),
                            amount=column.deduction,
                            computed=True,
                        ),
                    ),
                )
            )
            continue
        lines = [
            FillLine(
                placement.value_row,
                M_(
                    "Investment or cost value — column “{column}” (Percent.: {rate})",
                    fr="Valeur d'investissement ou de revient — colonne « {column} » "
                    "(Pourcent. : {rate})",
                    column=placement.column,
                    rate=rate,
                ),
                amount=column.investment_value,
                source=M_(
                    "{count} acquisition(s) — annex to form 275U",
                    fr="{count} acquisition(s) — annexe du relevé 275U",
                    count=column.asset_count,
                ),
            ),
            FillLine(
                placement.deduction_row,
                M_(
                    "In one go ({deduction_row} = {value_row} x Percent.) — same column",
                    fr="En une fois ({deduction_row} = {value_row} x Pourcent.) — même colonne",
                    deduction_row=placement.deduction_row.strip("()"),
                    value_row=placement.value_row.strip("()"),
                ),
                amount=column.deduction,
                computed=True,
            ),
        ]
        if placement.counts_investments:
            lines.append(
                FillLine(
                    "",
                    M_(
                        "Number of investments — same column",
                        fr="Nombre d'investissements — même colonne",
                    ),
                    answer=str(column.asset_count),
                )
            )
        sections.append(
            FillSection(
                "275U",
                M_("Grid — {block}", fr="Grille — {block}", block=placement.block),
                tuple(lines),
            )
        )
    return sections


def _form275u_section(conn, year: int, tax_return, blockers: list[str]):
    """The 275U tab: the investment grid, then the recap on official codes.

    Returns ``(sections, needed, result)``. Recap codes the website computes
    are marked ``computed``; a typed code whose amount is nil is left out of
    the lines and named in the note instead — the tab is a long list of empty
    boxes, and what matters is the few that must be typed.
    """
    from komptine.form275u import compute_275u, recap_rows

    result = compute_275u(conn, year, tax_return=tax_return)
    rows = recap_rows(result)
    # No deduction and nothing carried: there is no 275U to file, so what
    # would stop one from being filed is moot.
    needed = any(value for _, value in rows) or bool(result.columns)
    if not needed:
        return [], False, result
    blockers.extend(
        M_("275U: {blocker}", fr="275U : {blocker}", blocker=blocker) for blocker in result.blockers
    )

    sections = _form275u_grid(result, blockers)
    grid_note = M_(
        "Section “companies that do not opt for the research and development tax credit”. In"
        " the grid, enter only the “Investment value” line of the column shown; “In one go” is"
        " computed by the website. All the other boxes of the grid stay empty.",
        fr="Section « sociétés qui n'optent pas pour le crédit d'impôt pour recherche et "
        "développement ». Dans la grille, ne saisir que la ligne « Valeur d'investissement » "
        "de la colonne indiquée ; « En une fois » est calculé par le site. Toutes les autres "
        "cases de la grille restent vides.",
    )
    if sections:
        last = sections[-1]
        sections[-1] = FillSection(last.tab, last.title, last.lines, note=grid_note)
    else:
        sections.append(
            FillSection(
                "275U",
                M_("Investment grid", fr="Grille"),
                (),
                note=M_(
                    "No acquisition in the period: the grid stays empty. {note}",
                    fr="Aucune acquisition de la période : la grille reste vide. {note}",
                    note=grid_note,
                ),
            )
        )

    recap: list[FillLine] = []
    left_blank: list[str] = []
    for line, value in rows:
        # 1437.1 is always shown: it must equal 1437 of the 275.1.A, nil or not.
        if not line.site_computed and not value and line.code != "1437.1":
            left_blank.append(line.code)
            continue
        recap.append(FillLine(line.code, line.label, amount=value, computed=line.site_computed))
    blank = ""
    if left_blank:
        blank = M_(
            " Leave empty: {codes}.", fr=" Laisser vides : {codes}.", codes=", ".join(left_blank)
        )
    lapsing = ""
    if result.lapsing:
        lapsing = M_(
            " Cannot be carried forward, time limit passed: {amount} — not declared in 8370.",
            fr=" Non reportable, délai écoulé : {amount} — pas déclaré en 8370.",
            amount=result.lapsing,
        )
    note = M_(
        "8370 is the sum of its “of which” lines (8361 … 8382): an “of which” left empty removes"
        " its amount, and what is not declared as carried forward can no longer be deducted"
        " later. 1437.1 = 1437 of tab 275.1.A.{blank}{lapsing}",
        fr="8370 est la somme de ses « dont » (8361 … 8382) : un « dont » laissé vide en retire "
        "le montant, et ce qui n'est pas déclaré en report ne peut plus être déduit plus tard. "
        "1437.1 = 1437 de l'onglet 275.1.A.{blank}{lapsing}",
        blank=blank,
        lapsing=lapsing,
    )
    sections.append(
        FillSection(
            "275U",
            M_(
                "Determination of the deductible investment deduction and follow-up of"
                " carry-forwards",
                fr="Détermination de la déduction pour investissement déductible et suivi des"
                " reports",
            ),
            tuple(recap),
            note=note,
        )
    )
    return sections, True, result


def _fx_components(
    conn, exercise: tuple[int, ...], year: int, blockers, notes, *, share_rule: bool
):
    """The foreign-currency results inside the accounting result, and their tax fate.

    komptine posts none of them: they are read-time atoms of the position register
    (``positions.position_pnl_details``), already inside the P&L the base starts
    from. This splits them by nature so each can be checked against its tax rule.

    ``share_rule`` (``write_downs.rule_applies``): the impairments and
    realisations of positions held on share accounts follow the shares'
    regime (1217, the 1052 blocker) and leave the « à trancher » family.
    """
    from komptine.positions import non_monetary_currencies, position_pnl_details

    buckets: dict[str, Decimal] = {
        "monetary": ZERO,
        "realised": ZERO,
        "impairment": ZERO,
        "shares": ZERO,
        "anchor": ZERO,
    }
    accounts: dict[str, set[str]] = {k: set() for k in buckets}
    share_ids: frozenset[int] = frozenset()
    if share_rule:
        from komptine.write_downs import share_position_ids

        share_ids = share_position_ids(conn)
    for y in exercise:
        for d in position_pnl_details(conn, f"{y}-01-01", f"{y}-12-31"):
            effect = d.natural_amount if d.account_code.startswith("7") else -d.natural_amount
            if d.source == "anchor":
                key = "anchor"
            elif d.position_id in share_ids and d.source in ("impairment", "realization"):
                key = "shares"
            elif d.source == "impairment":
                key = "impairment"
            elif d.account_code.startswith(("655", "755")):
                key = "monetary"
            else:
                key = "realised"
            buckets[key] += effect
            accounts[key].add(d.account_code)

    def acc(key: str) -> str:
        return ", ".join(sorted(accounts[key]))

    components: list[FxComponent] = []
    if accounts["monetary"]:
        components.append(
            FxComponent(
                M_(
                    "Translation differences on monetary items (receivables, debts, foreign"
                    " currency accounts), realised and unrealised at the closing rate",
                    fr="Écarts de conversion sur postes monétaires (créances, dettes, comptes en "
                    "devises), réalisés et non réalisés au cours de clôture",
                ),
                acc("monetary"),
                buckets["monetary"].quantize(_Q),
                M_(
                    "Included in the result, hence in the base: a loss is deducted, a gain is"
                    " taxed. The exemption of unrealised expressed capital gains (art. 44 §1 1°"
                    " CIR92) is not claimed: it would require carrying them to an unavailable"
                    " reserve in the approved accounts. No line to enter.",
                    fr="Compris dans le résultat, donc dans la base : une perte est déduite, un "
                    "gain est "
                    "imposé. L'exonération des plus-values exprimées non réalisées (art. 44 §1 1° "
                    "CIR92) n'est pas revendiquée : elle exigerait de les porter à une réserve "
                    "indisponible dans les comptes approuvés. Aucune ligne à saisir.",
                ),
            )
        )
    if accounts["realised"]:
        components.append(
            FxComponent(
                M_(
                    "Realised capital gains and losses on non-monetary items",
                    fr="Plus- et moins-values réalisées sur postes non monétaires",
                ),
                acc("realised"),
                buckets["realised"].quantize(_Q),
                M_(
                    "Included in the result: a capital gain is taxable, a capital loss"
                    " deductible. None bears on shares (the 1217 regime / capital gains on"
                    " shares does not apply). No line to enter.",
                    fr="Comprises dans le résultat : plus-value imposable, moins-value "
                    "déductible. Aucune "
                    "ne porte sur des actions ou parts (le régime 1217 / plus-values sur actions "
                    "ne "
                    "joue pas). Aucune ligne à saisir.",
                ),
            )
        )
    if accounts["impairment"]:
        components.append(
            FxComponent(
                M_(
                    "Write-downs and reversals on non-monetary items (valued at the lower of"
                    " cost or market)",
                    fr="Réductions de valeur et reprises sur postes non monétaires (évaluation au "
                    "plus bas du coût ou du marché)",
                ),
                acc("impairment"),
                buckets["impairment"].quantize(_Q),
                M_(
                    "{product} treats them as deductible (reversal taxable). A disallowed"
                    " write-down would be a taxed reserve (code 1020) and its reversal would then"
                    " not be taxable: to decide.",
                    fr="{product} les traite comme déductibles (reprise imposable). Une réduction"
                    " de "
                    "valeur non admise serait une réserve imposable (code 1020) et sa reprise ne "
                    "serait alors pas imposable : à trancher.",
                    product=display_name(),
                ),
            )
        )
        blockers.append(
            M_(
                "Write-downs / reversals on non-monetary items in the exercise ({amount}): tax"
                " treatment to decide (deductible, or taxed reserve 1020).",
                fr="Réductions de valeur / reprises sur postes non monétaires dans l'exercice "
                "({amount}) : traitement fiscal à trancher "
                "(déductible, ou réserve imposable 1020).",
                amount=biztax_amount(buckets["impairment"]),
            )
        )
    if accounts["shares"]:
        components.append(
            FxComponent(
                M_(
                    "Write-downs, reversals and realised results on shares (position register)",
                    fr="Réductions de valeur, reprises et résultats réalisés sur actions ou parts "
                    "(registre des positions)",
                ),
                acc("shares"),
                buckets["shares"].quantize(_Q),
                M_(
                    "Write-downs (651) and realised capital losses (652): not deductible, added"
                    " back in 1217 (art. 198 §1 7° CIR92). Reversals (7562): included in the"
                    " result — see the 1052 point to decide. Realised capital gains (752):"
                    " included in the result, no exemption is modelled.",
                    fr="Réductions de valeur (651) et moins-values réalisées (652) : non "
                    "déductibles, "
                    "reprises en 1217 (art. 198 §1 7° CIR92). Reprises (7562) : comprises dans le "
                    "résultat — voir le point 1052 à trancher. Plus-values réalisées (752) : "
                    "comprises dans le résultat, aucune exonération n'est modélisée.",
                ),
            )
        )
    if accounts["anchor"]:
        components.append(
            FxComponent(
                M_(
                    "Income and expenses in foreign currency, converted at the transaction rate",
                    fr="Produits et charges en devises, convertis au cours de la transaction",
                ),
                acc("anchor"),
                buckets["anchor"].quantize(_Q),
                M_(
                    "Ordinary treatment, account by account (interest received is taxable, a"
                    " DNA expense in foreign currency is added back as DNA for its euro"
                    " equivalent).",
                    fr="Traitement ordinaire, compte par compte (un intérêt perçu est imposable, "
                    "une "
                    "charge DNA en devises est reprise en DNA pour sa contre-valeur en euros).",
                ),
            )
        )

    # A monetary item carried at historical cost at year-end escapes the
    # closing-rate conversion Belgian GAAP requires (at least for a loss).
    non_monetary = non_monetary_currencies(conn)
    to_date = f"{year}-12-31"
    for row in conn.execute(
        "SELECT account_code, currency, revaluation_rule FROM positions "
        "WHERE currency != 'EUR' AND open_date <= ? "
        "AND (closed_date IS NULL OR closed_date > ?) AND revaluation_rule != 'mark_to_market' "
        "AND COALESCE(is_void, 0) = 0",
        (to_date, to_date),
    ).fetchall():
        if row["currency"] not in non_monetary:
            notes.append(
                M_(
                    "Monetary item {account} in {currency} open at {date} and valued “{rule}”:"
                    " not converted at the closing rate — any latent exchange loss is not in the"
                    " result.",
                    fr="Poste monétaire {account} en {currency} ouvert au "
                    "{date} et évalué « {rule} » : pas converti au cours de "
                    "clôture — la perte de change latente éventuelle n'est pas dans le résultat.",
                    account=row["account_code"],
                    currency=row["currency"],
                    date=to_date,
                    rule=row["revaluation_rule"],
                )
            )
    return tuple(components)


def _tab_statuses(conn, year: int, exercise, form275u_needed: bool, form275u_result):
    from komptine.form275f import compute_275f

    to_fill = M_("to fill in", fr="à remplir")
    not_applicable = M_("not applicable", fr="non applicable")
    investment_deduction = M_("Investment deduction", fr="Déduction pour investissement")
    tax_havens = M_(
        "Payments to states with no or low taxation",
        fr="Paiements vers des États à fiscalité inexistante ou peu élevée",
    )
    tabs: list[TabStatus] = [
        TabStatus(
            "Id",
            M_("Identification"),
            M_("to complete", fr="à compléter"),
            M_(
                "contact person; IBAN/BIC only if a refund is expected",
                fr="personne de contact ; IBAN/BIC seulement si un remboursement est attendu",
            ),
        ),
        TabStatus(
            "275.1.A",
            M_("Return", fr="Déclaration"),
            to_fill,
            M_("this sheet", fr="cette fiche"),
        ),
    ]
    from komptine.year_close import no_deposit_approval

    bnb = conn.execute("SELECT bnb_filed_at FROM annual_filings WHERE year = ?", (year,)).fetchone()
    if no_deposit_approval(conn, year) is not None:
        # A partnership's year that owes no deposit (art. 3:9 CSA): stage 1 of
        # ``annual_filings`` then records the partners' approval, never a deposit, so the
        # accounts go with the return whether that stage is recorded or not.
        accounts_detail = M_(
            "no deposit of the annual accounts with the NBB is due (art. 3:9 CSA): to attach,"
            " as the partners approved them (art. 307 CIR92)",
            fr="aucun dépôt des comptes annuels à la BNB n'est dû (art. 3:9 CSA) : à joindre,"
            " tels que les associés les ont approuvés (art. 307 CIR92)",
        )
    elif bnb is not None and bnb["bnb_filed_at"]:
        accounts_detail = M_(
            "annual accounts filed with the NBB on {date}: not to be attached",
            fr="comptes annuels déposés à la BNB le {date} : pas à joindre",
            date=bnb["bnb_filed_at"][:10],
        )
    else:
        accounts_detail = M_(
            "annual accounts NOT filed with the NBB according to {product}: to attach",
            fr="comptes annuels NON déposés à la BNB selon {product} : à joindre",
            product=display_name(),
        )
    tabs.append(
        TabStatus(
            "275.1.B",
            M_("Attachments (PDF)", fr="Annexes (PDF)"),
            M_("to attach", fr="à joindre"),
            M_(
                "reports to the general meeting and resolutions (minutes approving the"
                " accounts): mandatory; {accounts}",
                fr="rapports à l'assemblée générale et délibérations (PV d'approbation des "
                "comptes) : obligatoire ; {accounts}",
                accounts=accounts_detail,
            ),
        )
    )
    if form275u_needed:
        status = (
            to_fill
            if not form275u_result.blockers
            else M_("to fill in — blocked", fr="à remplir — bloqué")
        )
        tabs.append(
            TabStatus(
                "275U",
                investment_deduction,
                status,
                M_("see the 275U section of this sheet", fr="voir la section 275U de cette fiche"),
            )
        )
    else:
        tabs.append(
            TabStatus(
                "275U",
                investment_deduction,
                not_applicable,
                M_("no deduction or carry-forward", fr="aucune déduction ni report"),
            )
        )
    declarable = []
    total = ZERO
    for y in exercise:
        result = compute_275f(conn, y)
        declarable.extend(result.declarable)
        total += result.total_declarable_eur
    if declarable:
        tabs.append(
            TabStatus(
                "275F",
                tax_havens,
                to_fill,
                M_(
                    "{count} declarable beneficiary(ies), {total} — see /dashboard/form-275f",
                    fr="{count} bénéficiaire(s) déclarable(s), {total} — voir /dashboard/form-275f",
                    count=len(declarable),
                    total=biztax_amount(total),
                ),
            )
        )
    else:
        tabs.append(
            TabStatus(
                "275F",
                tax_havens,
                not_applicable,
                M_(
                    "total of the payments to listed states < 100.000 €",
                    fr="total des paiements vers des États listés < 100.000 €",
                ),
            )
        )
    for tab, title in _UNMODELLED_TABS:
        tabs.append(
            TabStatus(
                tab,
                title,
                M_("empty", fr="vide"),
                M_(
                    "regime not modelled by {product} — fill in only if it applies",
                    fr="régime non modélisé par {product} — ne remplir que s'il s'applique",
                    product=display_name(),
                ),
            )
        )
    return tuple(tabs)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def compute_fill_sheet(
    conn: Connection, year: int, *, linked_conn: Connection | None = None
) -> FillSheet:
    """The BizTax fill sheet of the fiscal exercise ending in ``year``.

    Raises ``ValueError`` for a stub year inside a long first exercise (the
    whole exercise is declared on its end year), like
    :func:`komptine.biztax.compute_tax_return`.

    ``linked_conn`` is the linked company's database (see
    :func:`linked_company_connection`): read only when ``year``'s recorded
    1871 decision is « linked », to sum the size codes 1872–1874.
    """
    from komptine.exercise import require_calendar_year

    require_calendar_year(conn, "the BizTax fill sheet")
    from komptine.biztax import (
        compute_tax_return,
        fiscal_exercises_through,
        load_all_biztax_filing_data,
    )
    from komptine.write_downs import rule_applies

    tax_return = compute_tax_return(conn, year)
    fiscal = tax_return.fiscal_tax
    if fiscal is None:
        raise ValueError(f"no fiscal computation for {year}")
    exercise = fiscal.exercise_years
    period_from = f"{exercise[0]}-01-01"
    period_to = f"{year}-12-31"
    prior_end = f"{exercise[0] - 1}-12-31"
    filing = load_all_biztax_filing_data(conn, year)
    # The write-down rules (``design/biztax.md`` « Write-downs and losses by
    # asset »): a return filed before them keeps the sheet it was filed from.
    write_down_rule = rule_applies(conn, year)
    exercises = fiscal_exercises_through(conn, year)
    prior_exercise_under_rule = len(exercises) > 1 and rule_applies(conn, exercises[-2][-1])

    blockers: list[str] = []
    notes: list[str] = []

    from komptine.write_downs import exercise_taxed_reserve_parts

    reserves, reserved_profit = _reserves_section(
        conn,
        tax_return,
        prior_end,
        period_to,
        blockers,
        notes,
        prior_exercise_under_rule=prior_exercise_under_rule,
        taxed_parts=exercise_taxed_reserve_parts(conn, year, exercise, period_to, _cache={}),
    )
    dna, dna_total = _dna_section(conn, tax_return, exercise, notes)
    _share_reversal_blocker(tax_return.cadre_iii, blockers)
    if write_down_rule:
        _receivable_blocker(conn, period_from, period_to, blockers)
    _dividends_blocker(filing, blockers)
    _manual_cadre_blockers(filing, blockers)
    _vehicle_disposal_blockers(conn, exercise, blockers)
    _vehicle_rate_blockers(conn, exercise, blockers)
    _lost_vat_rate_blockers(conn, exercise, blockers)
    _deposited_provision_blocker(conn, year, fiscal, blockers)

    # 1410: the whole result, the 1206 car-benefit share included (it is part
    # of 1240); the engine keeps that share out of ``non_tax_dna``. The change
    # of the taxed reserve 1020 is inside 1080, so it is part of it too.
    profit_plus_dna = (
        fiscal.pretax_result
        + fiscal.non_tax_dna
        + fiscal.car_benefit_dna
        + fiscal.taxed_write_downs_change
    ).quantize(_Q)
    if (reserved_profit + dna_total).quantize(_Q) != profit_plus_dna:
        blockers.append(
            M_(
                "Inconsistency: 1080 ({reserved}) + 1240 ({dna}) ≠ result before tax + DNA"
                " ({expected}) — do not file before it is explained.",
                fr="Incohérence : 1080 ({reserved}) + 1240 "
                "({dna}) ≠ résultat avant impôt + DNA "
                "({expected}) — ne pas déposer avant explication.",
                reserved=biztax_amount(reserved_profit),
                dna=biztax_amount(dna_total),
                expected=biztax_amount(profit_plus_dna),
            )
        )
    fiscal_result = (
        profit_plus_dna
        - fiscal.car_benefit_dna
        - fiscal.liberalites_deduction
        - fiscal.investment_deduction
    ).quantize(_Q)

    form275u, form275u_needed, form275u_result = _form275u_section(conn, year, tax_return, blockers)
    sections = [
        reserves,
        dna,
        *_profit_sections(fiscal, profit_plus_dna, blockers),
        _losses_section(fiscal, fiscal_result),
        _rates_section(conn, year, tax_return, fiscal, notes),
        _size_section(conn, year, notes, blockers, linked_conn),
    ]
    sections.extend(form275u)

    fx = _fx_components(conn, exercise, year, blockers, notes, share_rule=write_down_rule)
    tabs = _tab_statuses(conn, year, exercise, form275u_needed, form275u_result)
    return FillSheet(
        year=year,
        assessment_year=year + 1,
        period_from=period_from,
        period_to=period_to,
        sections=tuple(sections),
        fx=fx,
        tabs=tabs,
        blockers=tuple(blockers),
        notes=tuple(notes),
    )


#: The left-hand column of the text sheet: what the filer does with the line.
_TYPE_TAG = "SAISIR"
_CHECK_TAG = "calculé"


def fill_sheet_text(sheet: FillSheet) -> str:
    """Plain-text rendering for the CLI: one code per line, ready to type."""
    out: list[str] = [
        f"BizTax — exercice d'imposition {sheet.assessment_year} "
        f"(période {sheet.period_from} → {sheet.period_to})",
        "Montants au format du site : 1234,56 (virgule décimale, sans séparateur de milliers).",
        f"  {_TYPE_TAG:<8} à taper sur le site.",
        f"  {_CHECK_TAG:<8} calculé par le site lui-même : ne rien taper, vérifier qu'il "
        "affiche ce montant.",
        "",
    ]
    if sheet.blockers:
        out.append("À RÉSOUDRE AVANT DÉPÔT")
        out.extend(f"  ! {b}" for b in sheet.blockers)
        out.append("")
    current_tab = None
    for section in sheet.sections:
        if section.tab != current_tab:
            out.append(f"=== Onglet {section.tab}")
            current_tab = section.tab
        out.append(f"--- {section.title}")
        for line in section.lines:
            marker = _CHECK_TAG if line.computed else _TYPE_TAG
            value = line.answer if line.answer is not None else line.amount_text
            if section.two_columns:
                value = f"début {line.start_text or '—':>14}   fin {line.amount_text or '—':>14}"
            elif not value:
                value = "(à compléter)"
            out.append(f"  {marker:<8} {line.code:<7} {value:>16}   {line.label}")
        if section.note:
            out.append(f"    ({section.note})")
    if sheet.fx:
        out.append("")
        out.append("--- Résultats de change inclus dans le résultat")
        for c in sheet.fx:
            out.append(f"  {c.effect_text:>14}  {c.label} [{c.accounts}]")
            out.append(f"                  → {c.treatment}")
    out.append("")
    out.append("--- Onglets")
    for t in sheet.tabs:
        out.append(f"  {t.tab:<34} {t.status:<22} {t.detail}")
    if sheet.notes:
        out.append("")
        out.append("--- Notes")
        out.extend(f"  - {n}" for n in sheet.notes)
    return "\n".join(out) + "\n"
