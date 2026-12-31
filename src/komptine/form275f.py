"""Form 275F — declaration of payments to tax-haven jurisdictions (total ≥ €100,000).

Belgian art. 307 §1/2 + 198 §1 10° CIR92: a company must declare, on form 275F
filed **with** its ISoc/VenB return, every payment (direct or indirect) made to a
person, permanent establishment or bank account located in a State that is either

* on the EU list of non-cooperative jurisdictions, or
* a State without taxation or with a low nominal corporate tax (nominal CIT
  < 10 % or none) per the Belgian Royal Decree (art. 179 AR/CIR92).

The declaration is due only when **the total of all such payments** in the
taxable period, every beneficiary and every listed State together, *reaches*
€100,000: "la totalité des paiements effectués au cours de la période imposable
atteint un montant minimum de 100 000 euros" (art. 307 §1/2, quoted in circular
2021/C/112, points 3.1-3.4; a total of exactly €100,000 is declarable). Once it
is due, every such payment is listed, line by line, however small. Undeclared
such payments become non-deductible (art. 198 §1 10° CIR92).

Not modelled: from AJ 2024 (loi du 28.12.2023) the total also counts the
deferred payments to those States booked as debts in the period; komptine counts
bank payments only.

This module mirrors the ``fiches.py`` / ``biztax.py`` compute pattern:

* :func:`compute_275f` — pure read-only compute over komptine's own ledger. Per
  beneficiary that is resident in a **listed** tax-haven jurisdiction, the sum
  of the calendar year's **outgoing** bank payments (``amount < 0``), converted
  to EUR at **payment-date FX** (the ``fiches`` ``_RateBook`` approach: exact
  tx-date rate → ≤7-day nearest-prior → year-end fallback; ``fx_method`` per
  line). When the beneficiaries' total is **≥ €100,000**, all of them are
  *declarable*; otherwise all land in *below_threshold*.
* Filing-data trio (:func:`load_275f_filing_data` / :func:`save_275f_filing_data`
  / :func:`load_all_275f_filing_data`) + filed guard, mirroring the fiches / bnb
  accessors.

**Jurisdiction lists are ANNUAL.** :data:`LISTED_JURISDICTIONS` seeds a
starting set (the EU non-cooperative list + the AR no/low-tax
states) but is NOT a guarantee of completeness for any given
income year — both the EU Annex I list and the AR list are revised regularly.
The tax adviser must re-validate the applicable list per taxable period; the
compute returns the basis it used (``jurisdictions``) so a human can confirm.

Scope resolution: an entity is in scope iff its **confirmed** jurisdiction
(``form_275f_beneficiaries.jurisdiction_code``) is in
:data:`LISTED_JURISDICTIONS`. Entities without a confirmed jurisdiction, or in a
non-listed jurisdiction, are out of scope. The table is tolerated absent
(``load_vat_deductibility_overrides``-style): a database without it simply
has empty scope — no crash.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape as esc

from komptine.company import require_corporate
from komptine.db import Connection, OperationalError
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import require_calendar_year
from komptine.fiches import _RateBook  # payment-date FX: exact → nearest-prior → year-end
from komptine.i18n import M_
from komptine.utils import decimal_or_zero as _d

# ---------------------------------------------------------------------------
# Legal parameters and jurisdiction basis
# ---------------------------------------------------------------------------

#: art. 307 §1/2 CIR92 threshold, on the total of all in-scope payments of the
#: taxable period: the declaration is due when that total "atteint un montant
#: minimum de 100 000 euros", so €100,000.00 exactly is declarable (``>=``).
DEFAULT_THRESHOLD = Decimal("100000")

#: Listed tax-haven jurisdictions (ISO 3166-1 alpha-2) that put a beneficiary in
#: the art. 307 §1/2 scope. Two legal bases, unioned:
#:
#: (a) EU list of non-cooperative jurisdictions (Annex I, "black list"). The set
#:     below reflects the list as it has stood across recent revisions (it is
#:     revised twice a year — RE-VALIDATE per income year).
#: (b) AR/CIR92 art. 179 States with no or low (< 10 %) nominal corporate tax.
#:
#: This is a starting seed, NOT a completeness guarantee. Keep it explicit so
#: a human can confirm/extend it against the official lists at filing time.
#: The third basis of art. 307 §1/2, the States the OECD Global Forum rates as not
#: exchanging information on request, is not seeded: check it at filing time too.
LISTED_JURISDICTIONS: dict[str, str] = {
    # --- AR/CIR92 art. 179: no or low (< 10 %) nominal corporate tax ---------
    "AE": M_("United Arab Emirates (no/low CIT — AR/CIR92 art. 179)"),
    "BH": M_("Bahrain (no/low CIT — AR/CIR92 art. 179)"),
    "BM": M_("Bermuda (0 % CIT — AR/CIR92 art. 179)"),
    "BS": M_("Bahamas (no CIT — AR/CIR92 art. 179 + EU Annex I)"),
    "JE": M_("Jersey (no/low CIT — AR/CIR92 art. 179)"),
    "GG": M_("Guernsey (no/low CIT — AR/CIR92 art. 179)"),
    "IM": M_("Isle of Man (no/low CIT — AR/CIR92 art. 179)"),
    "KY": M_("Cayman Islands (no CIT — AR/CIR92 art. 179)"),
    "VG": M_("British Virgin Islands (no CIT — AR/CIR92 art. 179)"),
    "MH": M_("Marshall Islands (no CIT — AR/CIR92 art. 179 + EU Annex I)"),
    "MC": M_("Monaco (no CIT on most activity — AR/CIR92 art. 179)"),
    "TC": M_("Turks and Caicos (no CIT — AR/CIR92 art. 179)"),
    "AI": M_("Anguilla (no CIT — AR/CIR92 art. 179 + EU Annex I)"),
    "VU": M_("Vanuatu (no CIT — AR/CIR92 art. 179)"),
    "WF": M_("Wallis and Futuna (no CIT — AR/CIR92 art. 179)"),
    "FM": M_("Micronesia (AR/CIR92 art. 179)"),
    "ME": M_("Montenegro (AR/CIR92 art. 179)"),
    "NR": M_("Nauru (AR/CIR92 art. 179)"),
    "UZ": M_("Uzbekistan (AR/CIR92 art. 179)"),
    "PN": M_("Pitcairn Islands (AR/CIR92 art. 179)"),
    "BL": M_("Saint Barthélemy (AR/CIR92 art. 179)"),
    "SO": M_("Somalia (AR/CIR92 art. 179)"),
    "TM": M_("Turkmenistan (AR/CIR92 art. 179)"),
    "PW": M_("Palau (AR/CIR92 art. 179 + EU Annex I)"),
    # --- EU list of non-cooperative jurisdictions (Annex I) ------------------
    "AS": M_("American Samoa (EU Annex I)"),
    "FJ": M_("Fiji (EU Annex I)"),
    "GU": M_("Guam (EU Annex I)"),
    "PA": M_("Panama (EU Annex I)"),
    "RU": M_("Russia (EU Annex I)"),
    "WS": M_("Samoa (EU Annex I)"),
    "TT": M_("Trinidad and Tobago (EU Annex I)"),
    "VI": M_("US Virgin Islands (EU Annex I)"),
}

#: The art. 179 AR/CIR92 list as the royal decree of 1 March 2016 left it: thirty
#: jurisdictions, seven of them emirates of the United Arab Emirates (Abu Dhabi, Ajman,
#: Dubai, Fujairah, Ras al Khaimah, Sharjah, Umm al Quwain), so twenty-four codes.
ART_179_JURISDICTIONS: frozenset[str] = frozenset(
    {
        "AE", "AI", "BS", "BH", "BM", "VG", "KY", "GG", "JE", "IM", "MH", "FM",
        "MC", "ME", "NR", "UZ", "PW", "PN", "BL", "SO", "TM", "TC", "VU", "WF",
    }
)  # fmt: skip

#: Short official FR country name (as printed in the État column of the paper
#: Relevé 275 F) for each LISTED_JURISDICTIONS ISO-2 code. The verbose
#: :data:`LISTED_JURISDICTIONS` label carries the legal basis for the dashboard;
#: the paper form wants the plain country name. Falls back to the ISO code when
#: a code has no mapping (a human then fixes the label before filing).
OFFICIAL_JURISDICTION_NAMES_FR: dict[str, str] = {
    "AE": "Émirats arabes unis",
    "BH": "Bahreïn",
    "BM": "Bermudes",
    "BS": "Bahamas",
    "JE": "Jersey",
    "GG": "Guernesey",
    "IM": "Île de Man",
    "KY": "Îles Caïmans",
    "VG": "Îles Vierges britanniques",
    "MH": "Îles Marshall",
    "MC": "Monaco",
    "TC": "Îles Turques-et-Caïques",
    "AI": "Anguilla",
    "VU": "Vanuatu",
    "WF": "Wallis-et-Futuna",
    "FM": "Micronésie",
    "ME": "Monténégro",
    "NR": "Nauru",
    "UZ": "Ouzbékistan",
    "PN": "Îles Pitcairn",
    "BL": "Saint-Barthélemy",
    "SO": "Somalie",
    "TM": "Turkménistan",
    "AS": "Samoa américaines",
    "FJ": "Fidji",
    "GU": "Guam",
    "PW": "Palaos",
    "PA": "Panama",
    "RU": "Russie",
    "WS": "Samoa",
    "TT": "Trinité-et-Tobago",
    "VI": "Îles Vierges américaines",
}


def official_jurisdiction_name_fr(jurisdiction_code: str | None) -> str:
    """Short official FR country name for the État column (fallback: the code)."""
    if not jurisdiction_code:
        return ""
    code = jurisdiction_code.strip().upper()
    return OFFICIAL_JURISDICTION_NAMES_FR.get(code, code)


_CENT = Decimal("0.01")


def is_listed_jurisdiction(jurisdiction_code: str | None) -> bool:
    """True iff *jurisdiction_code* is a listed art. 307 §1/2 tax haven."""
    if not jurisdiction_code:
        return False
    return jurisdiction_code.strip().upper() in LISTED_JURISDICTIONS


# ---------------------------------------------------------------------------
# Dataclasses (frozen where they are pure value objects)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Beneficiary275F:
    """A row of ``form_275f_beneficiaries`` — the confirmed identity layer."""

    entity_id: int
    jurisdiction_code: str | None
    beneficiary_name: str | None
    address: str | None
    nature: str | None
    notes: str | None


@dataclass(frozen=True)
class Payment275F:
    """One outgoing bank payment contributing to a beneficiary's total."""

    tx_id: int
    tx_date: str
    currency: str
    amount_native: Decimal  # positive outflow, in tx currency
    amount_eur: Decimal  # converted at payment-date FX
    fx_method: str  # eur / payment_date / nearest_prior / year_end / missing


@dataclass(frozen=True)
class JurisdictionBasis:
    """One listed jurisdiction, for the report's basis footnote."""

    code: str
    description: str


@dataclass
class Line275F:
    """One beneficiary: aggregated outgoing payments to a listed jurisdiction."""

    entity_id: int
    name: str
    jurisdiction_code: str
    jurisdiction_label: str
    nature: str | None
    address: str | None
    amount_eur: Decimal
    native_totals: dict[str, Decimal]  # per-currency signed total (positive = paid out)
    payment_count: int
    fx_method: str  # '+'-joined set of the per-payment methods used
    declarable: bool
    payments: list[Payment275F] = field(default_factory=list)


@dataclass
class Form275FResult:
    """Output of :func:`compute_275f`."""

    year: int
    threshold: Decimal
    declarable: list[Line275F] = field(default_factory=list)
    below_threshold: list[Line275F] = field(default_factory=list)
    jurisdictions: list[JurisdictionBasis] = field(default_factory=list)
    total_declarable_eur: Decimal = Decimal("0.00")
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Confirmed-beneficiary layer (tolerates a missing table)
# ---------------------------------------------------------------------------


def load_form275f_beneficiaries(conn: Connection) -> dict[int, Beneficiary275F]:
    """Load ``form_275f_beneficiaries``, tolerating a missing table (→ empty).

    Mirrors ``vat.load_vat_deductibility_overrides`` /
    ``fiches.load_beneficiary_identities``: on a database without the table,
    the scope is simply empty — no crash.
    """
    try:
        rows = conn.execute(
            "SELECT entity_id, jurisdiction_code, beneficiary_name, address, "
            "nature, notes FROM form_275f_beneficiaries"
        ).fetchall()
    except OperationalError:
        return {}
    out: dict[int, Beneficiary275F] = {}
    for r in rows:
        out[r["entity_id"]] = Beneficiary275F(
            entity_id=r["entity_id"],
            jurisdiction_code=r["jurisdiction_code"],
            beneficiary_name=r["beneficiary_name"],
            address=r["address"],
            nature=r["nature"],
            notes=r["notes"],
        )
    return out


# ---------------------------------------------------------------------------
# Filing data (mirrors fiches_filing_data / biztax_filing_data / bnb_filing_data)
# ---------------------------------------------------------------------------

_FILED_SECTION = "filed"


def _require_275f(conn: Connection) -> None:
    """Refuse what komptine makes no 275F for: a sole proprietor, and a financial year that
    does not close on 31 December. Computing and recording ask the same."""
    require_corporate(conn)
    require_calendar_year(conn, "the 275F form")


def load_275f_filing_data(conn: Connection, year: int, section: str) -> dict | None:
    """Load one section of 275F filing data (or None)."""
    row = conn.execute(
        "SELECT data FROM form_275f_data WHERE year = ? AND section_key = ?",
        (year, section),
    ).fetchone()
    return json.loads(row["data"]) if row else None


def save_275f_filing_data(conn: Connection, year: int, section: str, data: dict) -> None:
    """Save one section of 275F filing data. Caller commits.

    Guarded by :func:`check_275f_not_filed`. The ``filed`` marker section is
    reserved — use :func:`mark_275f_filed`.
    """
    if section == _FILED_SECTION:
        raise ValidationError("Section 'filed' is reserved; use mark_275f_filed()")
    check_275f_not_filed(conn, year)
    conn.execute(
        "INSERT INTO form_275f_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, section, json.dumps(data)),
    )


def load_all_275f_filing_data(conn: Connection, year: int) -> dict[str, dict]:
    """Load all sections of 275F filing data for a year."""
    rows = conn.execute(
        "SELECT section_key, data FROM form_275f_data WHERE year = ?",
        (year,),
    ).fetchall()
    return {r["section_key"]: json.loads(r["data"]) for r in rows}


def is_275f_filed(conn: Connection, year: int) -> bool:
    """True iff the 275F for *year* is marked filed."""
    data = load_275f_filing_data(conn, year, _FILED_SECTION)
    return bool(data and data.get("filed_at"))


def check_275f_not_filed(conn: Connection, year: int) -> None:
    """Raise if the 275F for *year* is marked filed (data locked), or not made here."""
    _require_275f(conn)
    if is_275f_filed(conn, year):
        raise KomptineError(
            f"Year {year} form 275F is marked filed — withdraw the filing "
            f"marker before modifying its data"
        )


def mark_275f_filed(conn: Connection, year: int, reference: str | None = None) -> None:
    """Record the 275F filing for *year*. Caller commits."""
    _require_275f(conn)
    data = {"filed_at": _dt.date.today().isoformat(), "reference": reference}
    conn.execute(
        "INSERT INTO form_275f_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, _FILED_SECTION, json.dumps(data)),
    )


# ---------------------------------------------------------------------------
# Per-payment nature overrides (form_275f_data section "payment_natures")
#
# A beneficiary can have payments of different natures (e.g. a service fee
# and a royalty to the same counterparty). The paper
# Relevé 275 F prints one row PER PAYMENT with a Nature column, so the nature
# must be resolvable per payment. Resolution for a payment line:
#   payment_natures[str(tx_id)]  →  the beneficiary's nature  →  ""
# ---------------------------------------------------------------------------

_PAYMENT_NATURES_SECTION = "payment_natures"


def load_payment_natures(conn: Connection, year: int) -> dict[str, str]:
    """Load the per-payment nature overrides for *year* (``{tx_id: nature}``).

    Keys are the string form of ``bank_transactions.id``. Returns an empty dict
    when no overrides have been set.
    """
    data = load_275f_filing_data(conn, year, _PAYMENT_NATURES_SECTION)
    if not data:
        return {}
    return {str(k): str(v) for k, v in data.items()}


def set_payment_nature(conn: Connection, year: int, tx_id: int, nature: str) -> None:
    """Set (or clear) the per-payment nature override for *tx_id* in *year*.

    An empty/whitespace-only *nature* removes the override (falls back to the
    beneficiary nature at resolution time). Guarded by
    :func:`check_275f_not_filed`. Caller commits.
    """
    check_275f_not_filed(conn, year)
    data = load_275f_filing_data(conn, year, _PAYMENT_NATURES_SECTION) or {}
    key = str(tx_id)
    if nature and nature.strip():
        data[key] = nature.strip()
    else:
        data.pop(key, None)
    save_275f_filing_data(conn, year, _PAYMENT_NATURES_SECTION, data)


def resolve_payment_nature(
    payment_natures: dict[str, str], tx_id: int, beneficiary_nature: str | None
) -> str:
    """Resolve a payment's nature: override → beneficiary nature → ""."""
    override = payment_natures.get(str(tx_id))
    if override and override.strip():
        return override.strip()
    if beneficiary_nature and beneficiary_nature.strip():
        return beneficiary_nature.strip()
    return ""


# ---------------------------------------------------------------------------
# Compute pipeline
# ---------------------------------------------------------------------------

_OUTGOING_QUERY = """
SELECT bt.id AS tx_id, bt.tx_date, bt.amount, bt.currency, bt.entity_id
FROM bank_transactions bt
WHERE substr(bt.tx_date, 1, 4) = ? AND bt.entity_id IS NOT NULL
  AND CAST(bt.amount AS REAL) < 0
ORDER BY bt.tx_date, bt.id
"""


def compute_275f(
    conn: Connection,
    year: int,
) -> Form275FResult:
    """Compute the form 275F candidate set for *year* from komptine's own ledger.

    Pure read-only. For the calendar *year*, sums **outgoing** payments
    (``bank_transactions.amount < 0``) per beneficiary entity whose CONFIRMED
    jurisdiction (``form_275f_beneficiaries.jurisdiction_code``) is in
    :data:`LISTED_JURISDICTIONS`, converted to EUR at payment-date FX (the
    ``fiches`` ``_RateBook``: exact tx-date rate → ≤7-day nearest-prior →
    year-end fallback). When the total over all those beneficiaries is
    at least €100,000, every one of them is *declarable*;
    otherwise every one is *below_threshold*. See the module docstring for the
    legal basis and the annual-list caveat.
    """
    _require_275f(conn)
    result = Form275FResult(year=year, threshold=DEFAULT_THRESHOLD)
    result.jurisdictions = [
        JurisdictionBasis(code=code, description=desc)
        for code, desc in sorted(LISTED_JURISDICTIONS.items())
    ]

    beneficiaries = load_form275f_beneficiaries(conn)
    if not beneficiaries:
        result.warnings.append(
            M_(
                "no confirmed 275F beneficiaries (form_275f_beneficiaries empty or "
                "missing) — nothing in scope until jurisdictions are confirmed"
            )
        )
        return result

    # In-scope entity ids = those with a confirmed, LISTED jurisdiction.
    in_scope = {
        eid: b for eid, b in beneficiaries.items() if is_listed_jurisdiction(b.jurisdiction_code)
    }
    if not in_scope:
        result.warnings.append(
            M_(
                "confirmed beneficiaries exist but none is in a listed tax-haven "
                "jurisdiction — nothing in scope for the year"
            )
        )
        return result

    entity_names = {
        r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entities").fetchall()
    }

    # --- outgoing payments per in-scope beneficiary -------------------------
    rows = conn.execute(_OUTGOING_QUERY, (str(year),)).fetchall()
    per_entity: dict[int, list[tuple[int, str, str, Decimal]]] = {}
    currencies: set[str] = set()
    for r in rows:
        eid = r["entity_id"]
        if eid not in in_scope:
            continue
        currency = r["currency"] or "EUR"
        paid = -_d(r["amount"])  # outflow (amount < 0) → positive amount paid
        per_entity.setdefault(eid, []).append((r["tx_id"], r["tx_date"], currency, paid))
        currencies.add(currency)

    rate_book = _RateBook(conn, currencies, year)

    lines: list[Line275F] = []
    for eid, benef in sorted(in_scope.items()):
        payments = per_entity.get(eid, [])
        if not payments:
            continue  # in scope but no outgoing payment this year
        code = benef.jurisdiction_code.strip().upper()
        name = (benef.beneficiary_name or entity_names.get(eid) or f"entity {eid}").strip()

        amount_eur = Decimal("0.00")
        native_totals: dict[str, Decimal] = {}
        methods: set[str] = set()
        payment_objs: list[Payment275F] = []
        for tx_id, tx_date, currency, paid in payments:
            native_totals[currency] = native_totals.get(currency, Decimal(0)) + paid
            eur, method = rate_book.convert(paid, currency, tx_date)
            if eur is None:
                result.warnings.append(
                    M_(
                        "{name}: no {currency}→EUR rate on or before {tx_date} and no "
                        "{year} year-end rate — tx {tx_id} EXCLUDED from the total",
                        name=name,
                        currency=currency,
                        tx_date=tx_date,
                        year=year,
                        tx_id=tx_id,
                    )
                )
                eur = Decimal("0.00")
            else:
                amount_eur += eur
                if method != "eur":
                    methods.add(method)
            payment_objs.append(
                Payment275F(
                    tx_id=tx_id,
                    tx_date=tx_date,
                    currency=currency,
                    amount_native=paid,
                    amount_eur=eur,
                    fx_method=method,
                )
            )
        amount_eur = amount_eur.quantize(_CENT)
        fx_method = "+".join(sorted(methods)) if methods else "eur_only"

        lines.append(
            Line275F(
                entity_id=eid,
                name=name,
                jurisdiction_code=code,
                jurisdiction_label=LISTED_JURISDICTIONS[code],
                nature=benef.nature,
                address=benef.address,
                amount_eur=amount_eur,
                native_totals=native_totals,
                payment_count=len(payment_objs),
                fx_method=fx_method,
                declarable=False,
                payments=payment_objs,
            )
        )

    # The threshold is on the total of every in-scope payment: reached, every
    # beneficiary is declared, however small its share; missed, none is.
    total = sum((ln.amount_eur for ln in lines), Decimal("0.00"))
    due = total >= DEFAULT_THRESHOLD
    lines.sort(key=lambda ln: (-ln.amount_eur, ln.name.casefold()))
    for ln in lines:
        ln.declarable = due
    if due:
        result.declarable = lines
        result.total_declarable_eur = total
    else:
        result.below_threshold = lines
    return result


# ---------------------------------------------------------------------------
# Official Relevé 275 F PDF (reportlab) — one row per payment
# ---------------------------------------------------------------------------


def company_275f_info(conn: Connection) -> dict[str, str]:
    """Company identity for the Relevé 275 F header, read from ``company_info``.

    Returns ``name`` (dénomination), ``address`` (one-line street/postcode/city/
    country) and ``enterprise_number`` (KBO/BCE — from ``enterprise_number`` or
    derived from a ``BE…`` ``vat_number``). Missing keys become empty strings;
    the PDF writer decides what is mandatory.
    """
    ci = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM company_info").fetchall()}
    enterprise = (ci.get("enterprise_number") or "").strip()
    if not enterprise:
        vat = (ci.get("vat_number") or "").replace(".", "").replace(" ", "")
        enterprise = vat[2:] if vat[:2].isalpha() else vat
    address = ", ".join(
        part
        for part in (
            ci.get("address_street"),
            " ".join(x for x in (ci.get("address_postal"), ci.get("address_city")) if x),
            ci.get("address_country"),
        )
        if part and part.strip()
    )
    return {
        "name": (ci.get("name") or "").strip(),
        "address": address,
        "enterprise_number": enterprise,
    }


def _fr_amount(value: object) -> str:
    """French-formatted money: 1.234.567,89 (thousands '.', decimal ',')."""
    s = f"{Decimal(str(value)):,.2f}"
    return s.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def _fr_date(iso_date: str) -> str:
    """ISO ``YYYY-MM-DD`` → French ``DD/MM/YYYY``."""
    parts = iso_date.split("-")
    if len(parts) == 3:
        return f"{parts[2]}/{parts[1]}/{parts[0]}"
    return iso_date


def write_form275f_pdf(
    result: Form275FResult,
    filing_data: dict[str, dict],
    path: str | Path,
    *,
    company: dict[str, str],
    year: int,
) -> None:
    """Write the official **Relevé 275 F** (page 1) PDF from *result.declarable*.

    Reproduces the paper form faithfully (landscape A4, platypus Table): the SPF
    Finances header, the dénomination / numéro d'entreprise / exercice
    d'imposition block, the art. 307 §1/2 title paragraph, then a 6-column table
    **Nature | Date | État | Destinataire du paiement | Adresse du destinataire |
    Paiement exprimé en euros** with **one row per payment** (the form requires
    each payment declared separately), sorted by beneficiary then date, and a
    TOTAL row.

    Belgian conventions: exercice d'imposition = income *year* + 1; accounting
    period 01/01–31/12; amounts French-formatted; dates
    DD/MM/YYYY; État uses the short official FR country name
    (:func:`official_jurisdiction_name_fr`). Per-payment nature is resolved from
    the ``payment_natures`` section of *filing_data* (override → beneficiary
    nature → "").

    Refuses (raises :class:`ValidationError`) — mirroring the fiches "never emit
    incomplete" posture — when the declaration is **empty** or when any
    declarable beneficiary is **missing an address** (the "Adresse du
    destinataire" is a mandatory form column).
    """
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    if not result.declarable:
        raise ValidationError(
            f"Form 275F for {year}: no declarable beneficiary (nothing above the "
            f"{result.threshold} € threshold) — nothing to emit."
        )
    missing_address = [ln.name for ln in result.declarable if not (ln.address or "").strip()]
    if missing_address:
        raise ValidationError(
            "Form 275F: the 'Adresse du destinataire' column is mandatory but "
            "these declarable beneficiaries have no confirmed address: "
            + ", ".join(missing_address)
            + " — set form_275f_beneficiaries.address before emitting the PDF."
        )

    ex_imp = year + 1
    period_from = f"01/01/{year}"
    period_to = f"31/12/{year}"
    payment_natures = filing_data.get(_PAYMENT_NATURES_SECTION, {})
    if not isinstance(payment_natures, dict):
        payment_natures = {}
    payment_natures = {str(k): str(v) for k, v in payment_natures.items()}

    name = (company.get("name") or "").strip()
    address = (company.get("address") or "").strip()
    enterprise_number = (company.get("enterprise_number") or "").strip()
    denomination = f"{name} — {address}" if address else name

    styles = getSampleStyleSheet()
    small = ParagraphStyle(
        "small", parent=styles["Normal"], fontName="Helvetica", fontSize=7.5, leading=9
    )
    cell = ParagraphStyle("cell", parent=small, fontSize=7)
    hdr = ParagraphStyle(
        "hdr", parent=small, fontName="Helvetica-Bold", fontSize=7.5, alignment=TA_CENTER
    )
    right = ParagraphStyle("right", parent=cell, alignment=2)
    title = ParagraphStyle("title", parent=small, fontSize=9)
    foot = ParagraphStyle("foot", parent=small, fontSize=6.5)

    doc = SimpleDocTemplate(
        str(path),
        pagesize=landscape(A4),
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
    )
    story: list = []
    story.append(Paragraph("<b>Relevé 275 F</b> &nbsp;|&nbsp; 1/1", title))
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            "<b>Service Public Fédéral FINANCES</b> — Administration générale de la Fiscalité",
            small,
        )
    )
    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph(f"Dénomination : <b>{esc(denomination)}</b>", small))
    story.append(Paragraph(f"Numéro d'entreprise : <b>{esc(enterprise_number)}</b>", small))
    story.append(
        Paragraph(
            f"EXERCICE D'IMPOSITION <b>{ex_imp}</b> (Exercice comptable du "
            f"{period_from} au {period_to})",
            small,
        )
    )
    story.append(Spacer(1, 3 * mm))
    story.append(
        Paragraph(
            "Déclaration des paiements effectués vers des états qui n'appliquent pas "
            "substantiellement ou effectivement le standard de l'OCDE d'échange d'informations "
            "ou vers des états à fiscalité inexistante ou peu élevée ou vers des états repris "
            "sur la liste de l'UE des juridictions non coopératives "
            "(art. 307, §1er/2, CIR 92 ; art. 179 AR/CIR 92).",
            small,
        )
    )
    story.append(Spacer(1, 4 * mm))

    columns = (
        "Nature",
        "Date",
        "État",
        "Destinataire du paiement",
        "Adresse du destinataire du paiement",
        "Paiement exprimé en euros",
    )
    data: list = [[Paragraph(h, hdr) for h in columns]]
    total = Decimal("0.00")
    for benef in result.declarable:
        etat = official_jurisdiction_name_fr(benef.jurisdiction_code)
        addr = (benef.address or "").strip()
        for pay in sorted(benef.payments, key=lambda p: (p.tx_date, p.tx_id)):
            nature = resolve_payment_nature(payment_natures, pay.tx_id, benef.nature)
            data.append(
                [
                    Paragraph(esc(nature), cell),
                    Paragraph(_fr_date(pay.tx_date), cell),
                    Paragraph(esc(etat), cell),
                    Paragraph(esc(benef.name), cell),
                    Paragraph(esc(addr), cell),
                    Paragraph(_fr_amount(pay.amount_eur), right),
                ]
            )
            total += Decimal(str(pay.amount_eur))
    data.append(
        [Paragraph("", cell)] * 4
        + [
            Paragraph("<b>TOTAL</b>", right),
            Paragraph(f"<b>{_fr_amount(total)}</b>", right),
        ]
    )

    table = Table(
        data,
        colWidths=[46 * mm, 20 * mm, 22 * mm, 45 * mm, 80 * mm, 32 * mm],
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.Color(0.9, 0.9, 0.9)),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("SPAN", (0, -1), (3, -1)),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            "<i>Montants en EUR (paiements en devise convertis au cours de référence "
            "du jour du paiement). Chaque paiement est déclaré séparément.</i>",
            foot,
        )
    )
    doc.build(story)


def write_form275f_pdf_file(conn: Connection, path: str | Path, year: int) -> None:
    """Convenience wrapper: compute + company_info + write the Relevé 275 F PDF.

    Mirrors ``fiches.write_fiches_xml`` / ``saft.write_saft_xml``: reads the
    company identity from ``company_info`` (:func:`company_275f_info`), computes
    the declaration (:func:`compute_275f`), loads the filing data (for the
    per-payment nature overrides) and writes the official PDF to *path*. Raises
    :class:`ValidationError` for an empty declaration or a missing address.
    """
    result = compute_275f(conn, year)
    filing_data = load_all_275f_filing_data(conn, year)
    company = company_275f_info(conn)
    write_form275f_pdf(result, filing_data, path, company=company, year=year)
