"""281.50 fee-fiches / 325.50 relevé (Belcotax) — compute pipeline + XML writer.

Three parts, mirroring the established export
pattern (``saft.py`` for single-file XML, ``biztax.py`` for the compute/write
split + filing-data persistence):

* :func:`compute_fiches` — pure compute over komptine's own ledger. Cash-paid
  basis (art. 57 CIR92: *sommes payées ou attribuées*), **excluding VAT** as
  cadre 3 of the slip asks: per canonical beneficiary, the signed sum of the
  year's bank payments whose journal **expense leg** hits a fee-nature
  account, less the VAT of the invoices those payments settle, floored at €0.
  A fee invoice booked unpaid at a closing date is paid on the supplier
  account: its payment counts in the year it is made, for the fee account of
  the closing entry (:func:`_settled_fees`).
  Payment-date FX (ECB daily rates in ``exchange_rates``; nearest on-or-before,
  then year-end fallback). Gates: nature, the art. 57 al. 3 exemption **per
  supply** (a payment linked to the invoice of an EEA-established payee is
  exempt, the same payee's other payments are not), €250 de-minimis on what
  is left (art. 30 §1 AR/CIR92). The box: 2.061 (fees) unless the
  beneficiary's override says 2.060 (commissions).
* :func:`write_belcotax_xml` — byte-valid Belcotax-on-web XML (stdlib
  ElementTree, no namespace, CRLF, integer cents, optional tags omitted,
  r8xxx/r9xxx control totals).
* :func:`seed_beneficiaries_from_belcotax_xml` — parse a previously filed
  Belcotax XML and prefill ``fiche_beneficiaries`` for entities matched by
  name/alias (case-insensitive; unmatched are reported, never guessed).

Beneficiary identity lives in ``fiche_beneficiaries`` — the
human-confirmed layer (person/company flag, name split, address, NIS country,
clean fiscal ID, dispense/code overrides). :func:`compute_fiches` tolerates a
missing table (``load_vat_deductibility_overrides``-style): enrichment is then
empty and every candidate lands in ``unresolved`` for confirmation.

The Belcotax XML carries beneficiary PII. Reachable via the CLI (``komptine export
fiches``) and via ``GET /export/fiches.xml`` + ``GET /export/releve-325-50.xlsx``
(api.py), both for superuser and user only (``_deny_fiches_pii_roles`` refuses the
``fiscaliste`` role).
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import xml.etree.ElementTree as ET
from bisect import bisect_right
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from komptine.branding import display_name
from komptine.db import Connection, OperationalError
from komptine.exceptions import KomptineError, ValidationError
from komptine.utils import decimal_or_zero as _d

# ---------------------------------------------------------------------------
# Constants — legal parameters and code tables
# ---------------------------------------------------------------------------

#: Art. 30 §1 AR/CIR92: no fiche needed when the beneficiary's yearly total
#: does not reach €250 (hors TVA). Unchanged 2024/2025.
DE_MINIMIS_EUR = Decimal("250.00")

#: The 281.50 box follows the nature of the sum, whoever is paid (cadre 3 of the form):
#: commissions paid to intermediaries go in 3a, fees in 3b.
CODE_COMMISSIONS = "2.060"  # Cadre 3a — commissions, courtages, ristournes commerciales
CODE_HONORAIRES = "2.061"  # Cadre 3b — honoraires ou vacations

#: Fee-nature accounts (the *journal expense leg*, never the 55x cash leg): the PCMN's
#: 603 « sous-traitances générales », the chart's 615 « sous-traitants » and 618, where
#: komptine's chart books the fees (``data/pcmn_accounts.csv``: 6180 honoraires
#: comptables … 6183 notaire). Not 613: komptine's chart and its deductibility tables
#: read 613x as frais de représentation (6131 réception, 6135 hôtels). A company whose
#: chart departs from this records its own accounts (:class:`FeeAccounts`).
FEE_ACCOUNT_PREFIXES: tuple[str, ...] = ("603", "615", "618")

#: Under those prefixes but never a fee: 6185, the chart's directors' remuneration, which
#: goes on a 281.20 (art. 57, 2° CIR92). A company that books fees there says so
#: (``fiche_fee_accounts``).
NON_FEE_ACCOUNT_PREFIXES: tuple[str, ...] = ("6185",)


@dataclass(frozen=True)
class FeeAccounts:
    """The company's exceptions to :data:`FEE_ACCOUNT_PREFIXES`, exact account codes.

    ``fee``: accounts outside 603, 615 and 618 that hold fees (a chart that books them
    under 613, say), the company setting ``fiche_fee_accounts``. ``non_fee``: accounts
    under those prefixes that hold none — a director's remuneration booked elsewhere than
    6185, which goes on a 281.20, not a 281.50 — the setting ``fiche_non_fee_accounts``.
    ``FeeAccounts()``: none recorded.
    """

    fee: frozenset[str] = frozenset()
    non_fee: frozenset[str] = frozenset()


#: EEA establishment for the art. 57 al. 3 dispense (2021 reform): EU-27 +
#: Norway / Iceland / Liechtenstein. 'EL' is the VAT-prefix alias for Greece.
#: GB left with Brexit, and CH never joined: both are outside.
EEA_COUNTRIES: frozenset[str] = frozenset(
    {
        "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR",
        "EL", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO",
        "SK", "SI", "ES", "SE", "NO", "IS", "LI",
    }
)  # fmt: skip

#: ISO 3166-1 alpha-2 → Belcotax/ONSS numeric country code ("landcode").
#: Source: "ANNEXE 1: LISTE DES CODES PAYS (ONSS) + CODE 0 POUR LA BELGIQUE",
#: Belcotax-on-web brochure année de revenus 2025 (SPF Finances). Belgium is
#: emitted as 0 per the filing convention (150 is also "Belgique" in the ONSS
#: list). Codes marked "confirm" have double numbering in the ONSS list or
#: diverge from past filings — re-check against Belcotax-on-web at upload.
ISO_TO_NIS: dict[str, int] = {
    "BE": 0,  # filing convention (v0028/a1016 use 0; ONSS list also has 150)
    "AL": 101,
    "AD": 102,
    "DE": 103,
    "AT": 105,
    "BG": 106,
    "CY": 107,
    "DK": 108,
    "ES": 109,
    "FI": 110,
    "FR": 111,
    "GB": 112,
    "LU": 113,
    "GR": 114,
    "EL": 114,  # VAT-prefix alias for Greece
    "HU": 115,  # confirm: ONSS list also has 138 "HONGRIE (REP)"
    "IE": 116,
    "IS": 117,
    "LI": 118,
    "MT": 119,
    "MC": 120,
    "NO": 121,
    "PL": 122,  # confirm: ONSS list also has 139 "POLOGNE"
    "PT": 123,
    "RO": 124,
    "SM": 125,
    "SE": 126,
    "CH": 127,
    "IT": 128,
    "NL": 129,
    "LV": 135,
    "EE": 136,
    "LT": 137,
    "CZ": 140,
    "SK": 141,
    "BY": 142,
    "UA": 143,
    "MD": 144,
    "RU": 145,
    "HR": 146,
    "SI": 147,
    "BA": 149,
    "ME": 151,
    "RS": 152,
    "XK": 153,
    "MK": 154,
    "GI": 180,
    "LK": 203,
    "TW": 204,
    "SG": 205,
    "KR": 206,
    "IN": 207,
    "ID": 208,
    "JP": 209,
    "MY": 212,
    "PH": 214,
    "CN": 218,
    "KZ": 225,
    "HK": 234,  # confirm: ONSS list also has 230 "CHINE HONG-KONG SAR"
    "TH": 235,
    "BD": 237,
    "AM": 249,
    "AZ": 250,
    "AF": 251,
    "SA": 252,
    "GE": 253,
    "IQ": 254,
    "IR": 255,
    "IL": 256,
    "JO": 257,
    "LB": 258,
    "PK": 259,
    "AE": 260,
    "TR": 262,
    "KW": 264,
    "OM": 266,
    "QA": 267,
    "BH": 268,
    "MU": 317,
    "NG": 322,
    "ZA": 325,
    "KE": 336,
    "EG": 352,
    "MA": 354,
    "TN": 357,
    "CA": 401,
    # Official ONSS list: 402 "ETATS-UNIS AMERIQUE" (399 is "MADERE"):
    # confirm at upload.
    "US": 402,
    "CR": 411,
    "MX": 416,
    "PA": 418,
    "BS": 425,
    "VG": 479,
    "BM": 485,
    "KY": 492,
    "AR": 511,
    "BO": 512,
    "BR": 513,
    "CL": 514,
    "CO": 515,
    "EC": 516,
    "PY": 517,
    "PE": 518,
    "UY": 519,
    "VE": 520,
    "AU": 611,
    "NZ": 613,
}

#: Reverse lookup (NIS → ISO). 0 and 150 both map to BE; the historical 399 is
#: mapped to US for seeding continuity with older filings.
NIS_TO_ISO: dict[int, str] = {}
for _iso, _nis in ISO_TO_NIS.items():
    NIS_TO_ISO.setdefault(_nis, _iso)
NIS_TO_ISO[150] = "BE"
NIS_TO_ISO[399] = "US"  # older filings; official ONSS 399 = Madeira

_INVOICE_DOC_TYPES = ("purchase_invoice", "credit_note_purchase_reversal")

_CENT = Decimal("0.01")


def is_fee_account(account_code: str, accounts: FeeAccounts) -> bool:
    """True iff *account_code* is a declarable fee-nature (honoraires) account.

    603x, 615x and 618x without 6185x, give or take the company's own *accounts*
    (:func:`fee_accounts`).
    """
    code = str(account_code)
    if code in accounts.non_fee:
        return False
    if code in accounts.fee:
        return True
    if code.startswith(NON_FEE_ACCOUNT_PREFIXES):
        return False
    return code.startswith(FEE_ACCOUNT_PREFIXES)


def parse_fee_accounts(key: str, text: str) -> frozenset[str]:
    """The account codes of the setting *key* (``fiche_fee_accounts`` or
    ``fiche_non_fee_accounts``), separated by commas.

    A fee account must be one the rule does not read as a fee (outside 603, 615 and 618,
    or the director's 6185), a non-fee account one that lies under those prefixes (outside,
    it is no fee anyway). 6185 stays accepted as a non-fee: books recorded it when the rule
    still read it as a fee.
    """
    codes = frozenset(part.strip() for part in text.split(",") if part.strip())
    if not codes:
        raise ValidationError(f"{key}: give at least one account code")
    if not all(code.isascii() and code.isdigit() for code in codes):
        raise ValidationError(f"{key} {text!r}: account codes, digits only, separated by commas")
    prefixes = ", ".join(FEE_ACCOUNT_PREFIXES)
    for code in sorted(codes):
        under = code.startswith(FEE_ACCOUNT_PREFIXES)
        if key == "fiche_fee_accounts" and under and not code.startswith(NON_FEE_ACCOUNT_PREFIXES):
            raise ValidationError(f"{key}: {code} is a fee account already ({prefixes})")
        if key == "fiche_non_fee_accounts" and not under:
            raise ValidationError(f"{key}: {code} is not a fee account anyway ({prefixes})")
    return codes


def fee_accounts(conn: Connection) -> FeeAccounts:
    """The company's :class:`FeeAccounts`, from its settings (none recorded: none)."""
    stored = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM company_info "
            "WHERE key IN ('fiche_fee_accounts', 'fiche_non_fee_accounts')"
        ).fetchall()
    }
    return FeeAccounts(
        fee=parse_fee_accounts("fiche_fee_accounts", stored["fiche_fee_accounts"])
        if "fiche_fee_accounts" in stored
        else frozenset(),
        non_fee=parse_fee_accounts("fiche_non_fee_accounts", stored["fiche_non_fee_accounts"])
        if "fiche_non_fee_accounts" in stored
        else frozenset(),
    )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BeneficiaryIdentity:
    """A row of ``fiche_beneficiaries`` — the human-confirmed identity layer."""

    entity_id: int
    is_individual: bool
    first_name: str | None
    last_name: str | None
    address: str | None
    city: str | None
    postcode: str | None
    nis_country_code: int | None
    fiscal_id: str | None
    fiscal_id_country: str | None
    dispense_override: int | None  # NULL auto / 1 dispensed / 0 fiche due
    fiche_code_override: str | None  # NULL convention / '2.060' / '2.061'
    notes: str | None

    def is_complete(self) -> bool:
        """Identity fields required to emit a Belcotax fiche."""
        return bool(self.last_name and self.address and self.city) and (
            self.nis_country_code is not None
        )


@dataclass
class Fiche:
    """One beneficiary candidate (declarable, dispensed, dropped or unresolved)."""

    name: str
    entity_ids: list[int]
    amount_eur: Decimal  # what the slip carries: excluding VAT, without the exempt part
    native_totals: dict[str, Decimal]  # per-currency signed cash paid, as it left the bank
    accounts: list[str]  # fee-nature accounts hit
    payments: int  # number of bank transactions
    fx_method: str  # 'eur_only' or +-joined {payment_date, nearest_prior, year_end}
    country_code: str | None  # ISO alpha-2 (establishment)
    code: str  # emitted box: '2.060' | '2.061'
    code_overridden: bool
    identity: BeneficiaryIdentity | None
    issues: list[str] = field(default_factory=list)
    #: The part of the year's payments left out as exempt: linked to an invoice of an
    #: EEA-established payee (art. 57 al. 3), excluding VAT.
    covered_eur: Decimal = Decimal("0.00")


@dataclass
class DispensedBeneficiary:
    """Passed the nature gate but no fiche due (art. 57 al. 3 or override)."""

    name: str
    entity_ids: list[int]
    amount_eur: Decimal
    country_code: str | None
    invoice_count: int
    reason: str


@dataclass
class BelowThresholdBeneficiary:
    """Passed the nature gate but under the €250 de-minimis (or net ≤ 0)."""

    name: str
    entity_ids: list[int]
    amount_eur: Decimal
    reason: str


@dataclass(frozen=True)
class FiledFiche:
    """One ``Fiche28150`` parsed from a filed Belcotax XML."""

    volgnummer: int
    name: str
    first_name: str | None
    address: str | None
    city: str | None
    postcode: str | None
    nis_country_code: int
    is_individual: bool
    fiscal_id: str | None
    amount_2060: Decimal
    amount_2061: Decimal
    amount_2062: Decimal
    amount_2063: Decimal
    amount_total: Decimal


@dataclass
class ReconciliationRow:
    """Per-beneficiary comparison of komptine's amount with the filed one."""

    name: str
    filed_eur: Decimal | None
    komptine_eur: Decimal | None
    delta_eur: Decimal | None
    komptine_status: (
        str  # fiche / unresolved / dispensed / below_threshold / missing / komptine_only
    )
    note: str = ""


@dataclass
class FichesResult:
    """Output of :func:`compute_fiches`."""

    year: int
    fiches: list[Fiche] = field(default_factory=list)
    dispensed: list[DispensedBeneficiary] = field(default_factory=list)
    below_threshold: list[BelowThresholdBeneficiary] = field(default_factory=list)
    unresolved: list[Fiche] = field(default_factory=list)
    reconciliation: list[ReconciliationRow] = field(default_factory=list)
    total_eur: Decimal = Decimal("0.00")
    code_convention: str = "all_2061"
    warnings: list[str] = field(default_factory=list)


@dataclass
class SeedReport:
    """Output of :func:`seed_beneficiaries_from_belcotax_xml`."""

    seeded: list[tuple[int, str]] = field(default_factory=list)
    skipped_existing: list[tuple[int, str]] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    ambiguous: list[tuple[str, list[int]]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _cents(amount: Decimal) -> int:
    """EUR Decimal → unsigned integer cents (Belcotax amount encoding)."""
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _sub(parent: ET.Element, tag: str, text: object) -> ET.Element:
    el = ET.SubElement(parent, tag)
    el.text = str(text)
    return el


def load_beneficiary_identities(conn: Connection) -> dict[int, BeneficiaryIdentity]:
    """Load ``fiche_beneficiaries``, tolerating a missing table (→ empty).

    Mirrors ``vat.load_vat_deductibility_overrides``: on a database without
    the table, enrichment is simply empty and every
    candidate lands in ``unresolved``.
    """
    try:
        rows = conn.execute(
            "SELECT entity_id, is_individual, first_name, last_name, address, city, "
            "postcode, nis_country_code, fiscal_id, fiscal_id_country, "
            "dispense_override, fiche_code_override, notes FROM fiche_beneficiaries"
        ).fetchall()
    except OperationalError:
        return {}
    out: dict[int, BeneficiaryIdentity] = {}
    for r in rows:
        out[r["entity_id"]] = BeneficiaryIdentity(
            entity_id=r["entity_id"],
            is_individual=bool(r["is_individual"]),
            first_name=r["first_name"],
            last_name=r["last_name"],
            address=r["address"],
            city=r["city"],
            postcode=r["postcode"],
            nis_country_code=r["nis_country_code"],
            fiscal_id=r["fiscal_id"],
            fiscal_id_country=r["fiscal_id_country"],
            dispense_override=r["dispense_override"],
            fiche_code_override=r["fiche_code_override"],
            notes=r["notes"],
        )
    return out


# ---------------------------------------------------------------------------
# Filing data (mirrors biztax_filing_data / bnb_filing_data)
# ---------------------------------------------------------------------------

_FILED_SECTION = "filed"


def load_fiches_filing_data(conn: Connection, year: int, section: str) -> dict | None:
    """Load one section of fiches filing data (or None)."""
    row = conn.execute(
        "SELECT data FROM fiches_filing_data WHERE year = ? AND section_key = ?",
        (year, section),
    ).fetchone()
    return json.loads(row["data"]) if row else None


def save_fiches_filing_data(conn: Connection, year: int, section: str, data: dict) -> None:
    """Save one section of fiches filing data. Caller commits.

    Guarded by :func:`check_fiches_not_filed`. The ``filed`` marker section is
    reserved — use :func:`mark_fiches_filed`.
    """
    if section == _FILED_SECTION:
        raise ValidationError("Section 'filed' is reserved; use mark_fiches_filed()")
    check_fiches_not_filed(conn, year)
    conn.execute(
        "INSERT INTO fiches_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, section, json.dumps(data)),
    )


def load_all_fiches_filing_data(conn: Connection, year: int) -> dict[str, dict]:
    """Load all sections of fiches filing data for a year."""
    rows = conn.execute(
        "SELECT section_key, data FROM fiches_filing_data WHERE year = ?",
        (year,),
    ).fetchall()
    return {r["section_key"]: json.loads(r["data"]) for r in rows}


def is_fiches_filed(conn: Connection, year: int) -> bool:
    """True iff the 325.50 relevé for *year* is marked filed."""
    data = load_fiches_filing_data(conn, year, _FILED_SECTION)
    return bool(data and data.get("filed_at"))


def check_fiches_not_filed(conn: Connection, year: int) -> None:
    """Raise if the fiches for *year* are marked filed (data locked)."""
    if is_fiches_filed(conn, year):
        raise KomptineError(
            f"Year {year} fiches 281.50 are marked filed — withdraw the filing "
            f"marker before modifying its data"
        )


def mark_fiches_filed(conn: Connection, year: int, reference: str | None = None) -> None:
    """Record the Belcotax-on-web deposit for *year*. Caller commits."""
    data = {"filed_at": _dt.date.today().isoformat(), "reference": reference}
    conn.execute(
        "INSERT INTO fiches_filing_data (year, section_key, data, updated_at) "
        "VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(year, section_key) DO UPDATE SET data = excluded.data, "
        "updated_at = excluded.updated_at",
        (year, _FILED_SECTION, json.dumps(data)),
    )


#: The identity a beneficiary row holds: what its audit row names, never the values.
_IDENTITY_FIELDS = (
    "first_name",
    "last_name",
    "address",
    "city",
    "postcode",
    "nis_country_code",
    "fiscal_id",
    "fiscal_id_country",
    "dispense_override",
    "fiche_code_override",
    "notes",
)


def delete_beneficiary(conn: Connection, entity_id: int, *, username: str, reason: str) -> None:
    """Delete one 281.50 beneficiary's identity (name, address, national number). Caller commits.

    Refused while the slips of a year marked filed name the beneficiary or dispense it: that
    filing rests on the identity. The audit row keeps who deleted it, when, why and which
    fields it held, never their values: an erasure that copied the national number into the
    audit trail would erase nothing.
    """
    from komptine.audit import log_audit

    if not username.strip():
        raise ValidationError("say who deletes the beneficiary (username)")
    if not reason.strip():
        raise ValidationError("say why the beneficiary is deleted (reason)")
    columns = ", ".join(_IDENTITY_FIELDS)
    row = conn.execute(
        f"SELECT {columns} FROM fiche_beneficiaries WHERE entity_id = ?", (entity_id,)
    ).fetchone()
    if row is None:
        raise ValidationError(f"entity {entity_id} has no 281.50 beneficiary identity")
    years = conn.execute(
        "SELECT year FROM fiches_filing_data WHERE section_key = ? ORDER BY year",
        (_FILED_SECTION,),
    ).fetchall()
    for year in (r["year"] for r in years):
        if not is_fiches_filed(conn, year):
            continue
        result = compute_fiches(conn, year)
        if any(entity_id in item.entity_ids for item in [*result.fiches, *result.dispensed]):
            raise KomptineError(
                f"entity {entity_id} is on the 281.50 slips of {year}, marked filed: that "
                "filing rests on its identity, which stays"
            )
    held = [name for name in _IDENTITY_FIELDS if row[name] is not None]
    conn.execute("DELETE FROM fiche_beneficiaries WHERE entity_id = ?", (entity_id,))
    log_audit(
        conn,
        username,
        "delete",
        "fiche_beneficiary",
        entity_id,
        changes={
            "identity": {"old": "held: " + (", ".join(held) or "nothing"), "new": None},
            "reason": {"old": None, "new": reason},
        },
    )


def _code_convention(conn: Connection, year: int) -> str:
    """The emitted-code convention: 'all_2061', the box of fees.

    A sum's box follows its nature, whoever is paid: fees (« honoraires ou
    vacations ») go in 2.061, commissions paid to intermediaries in 2.060, which a
    beneficiary gets from its ``fiche_code_override``. The 'strict'
    convention put every company in 2.060: it is refused for a year whose fiches
    are not filed, and a filed year keeps it, so its slips stay as filed.
    """
    try:
        data = load_fiches_filing_data(conn, year, "code_convention")
    except OperationalError:
        return "all_2061"
    if not data:
        return "all_2061"
    convention = data.get("convention", "all_2061")
    if convention == "strict":
        if is_fiches_filed(conn, year):
            return convention
        raise ValidationError(
            "The fiches convention 'strict' is read only for a year filed with it: the "
            "281.50 form keeps box 2.060 for commissions, and fees go in 2.061 whoever is "
            "paid. Save the year's code_convention as {'convention': "
            "'all_2061'}, and give a beneficiary paid commissions its "
            "fiche_code_override '2.060'."
        )
    if convention != "all_2061":
        raise ValidationError(f"Unknown fiches code_convention: {convention!r}")
    return convention


# ---------------------------------------------------------------------------
# FX — payment-date rates with graceful degradation
# ---------------------------------------------------------------------------


#: A nearest-on-or-before rate older than this many days means "no daily
#: series here" (e.g. 2024, where only year-end rates exist) — degrade to the
#: fiche-year year-end rate instead of a months-stale prior rate. A 1–3 day
#: gap is the normal ECB weekend/holiday case and stays payment-date-based.
_FX_STALE_DAYS = 7


class _RateBook:
    """Preloaded X→EUR rates; nearest on-or-before lookup, year-end fallback."""

    def __init__(self, conn: Connection, currencies: set[str], year: int) -> None:
        self.year = year
        self._series: dict[str, tuple[list[str], list[Decimal]]] = {}
        non_eur = sorted(c for c in currencies if c != "EUR")
        if not non_eur:
            return
        placeholders = ", ".join("?" for _ in non_eur)
        rows = conn.execute(
            f"SELECT from_currency, rate_date, rate FROM exchange_rates "  # noqa: S608
            f"WHERE to_currency = 'EUR' AND from_currency IN ({placeholders}) "
            f"AND rate_date <= ? ORDER BY from_currency, rate_date",
            (*non_eur, f"{year}-12-31"),
        ).fetchall()
        for r in rows:
            dates, rates = self._series.setdefault(r["from_currency"], ([], []))
            dates.append(r["rate_date"])
            rates.append(_d(r["rate"]))

    def convert(self, amount: Decimal, currency: str, tx_date: str) -> tuple[Decimal | None, str]:
        """(EUR amount quantized to cents, method) — method ∈ {eur, payment_date,
        nearest_prior, year_end, missing}. ``None`` amount iff no rate at all."""
        if currency == "EUR":
            return amount.quantize(_CENT), "eur"
        series = self._series.get(currency)
        if not series:
            return None, "missing"
        dates, rates = series
        day = tx_date[:10]
        year_end = f"{self.year}-12-31"
        idx = bisect_right(dates, day) - 1
        if idx >= 0 and dates[idx] == day:
            return (amount * rates[idx]).quantize(_CENT), "payment_date"
        if idx >= 0:
            gap = _dt.date.fromisoformat(day) - _dt.date.fromisoformat(dates[idx])
            if gap.days <= _FX_STALE_DAYS:
                return (amount * rates[idx]).quantize(_CENT), "nearest_prior"
        # No fresh on-or-before rate (no daily series, e.g. 2024): degrade to
        # the fiche-year year-end rate; a months-stale prior rate is last.
        if dates[-1] == year_end:
            return (amount * rates[-1]).quantize(_CENT), "year_end"
        if idx >= 0:
            return (amount * rates[idx]).quantize(_CENT), "nearest_prior"
        return None, "missing"


# ---------------------------------------------------------------------------
# Canonical beneficiary grouping (entity-merge awareness)
# ---------------------------------------------------------------------------


def _entity_groups(conn: Connection) -> tuple[dict[int, str], dict[int, list[int]]]:
    """Group duplicate entity rows that denote the same beneficiary.

    ``merge_entities`` physically re-points references, but *unmerged*
    duplicates still exist (e.g. a supplier paid via one entity id while the
    name-matching row is another). Deterministic, conservative linking:
    entities are grouped when their names match case-insensitively, or when
    one entity's name equals another entity's alias (aliases are globally
    unique, so alias↔alias collisions cannot occur).

    Returns ``(names, groups)`` where ``groups`` maps every entity id to the
    full member list of its group (including €0-paid duplicates, whose
    invoices still count as dispense evidence).
    """
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM entities").fetchall()}
    alias_owner: dict[str, int] = {}
    for r in conn.execute("SELECT entity_id, alias FROM entity_aliases").fetchall():
        alias_owner.setdefault(r["alias"].casefold(), r["entity_id"])

    parent: dict[int, int] = {eid: eid for eid in names}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_name: dict[str, int] = {}
    for eid, name in names.items():
        key = name.casefold()
        if key in by_name:
            union(by_name[key], eid)
        else:
            by_name[key] = eid
        if key in alias_owner:
            union(alias_owner[key], eid)

    groups: dict[int, list[int]] = {}
    members: dict[int, list[int]] = {}
    for eid in names:
        members.setdefault(find(eid), []).append(eid)
    for root_id, mem in members.items():
        mem.sort()
        for eid in mem:
            groups[eid] = mem
        groups[root_id] = mem
    return names, groups


# ---------------------------------------------------------------------------
# Compute pipeline
# ---------------------------------------------------------------------------

_FEE_LEGS_QUERY = """
SELECT bt.id AS tx_id, bt.tx_date, bt.amount, bt.currency, bt.entity_id,
       bt.counterparty_name, jel.account_code, jel.debit, jel.credit
FROM bank_transactions bt
JOIN journal_entries je ON je.bank_transaction_id = bt.id
JOIN journal_entry_lines jel ON jel.entry_id = je.id
WHERE substr(bt.tx_date, 1, 4) = ? AND jel.account_code NOT LIKE '55%'
ORDER BY bt.tx_date, bt.id
"""


def _invoice_coverage(
    conn: Connection, year: int
) -> dict[int, tuple[Decimal, Decimal, dict[str, Decimal], Decimal, Decimal]]:
    """Per bank payment of ``year``: how much of it invoices cover, and how much is VAT.

    ``tx_id: (covered, vat, invoices, earlier, earlier_vat)``, the fractions of the bank
    amount, ``invoices`` each invoice with the amount allocated to it; ``earlier`` and
    ``earlier_vat`` are the part of ``covered`` and ``vat`` allocated to documents dated
    before ``year`` (a refund of them is that year's).
    *covered* is the part allocated to invoices (the supplies « pour lesquelles une facture
    a été délivrée », art. 57 al. 3 CIR92); *vat* is the VAT inside that part, each
    allocation taking its invoice's own share of VAT. A payment linked to no invoice has
    neither: nothing shows its VAT, so its whole amount stands.
    """
    rows = conn.execute(
        "SELECT a.bank_transaction_id AS tx_id, a.allocated_amount, a.document_id, "
        "       bt.amount AS paid, d.vat_amount, d.amount_incl_vat, d.document_date "
        "FROM allocations a "
        "JOIN bank_transactions bt ON bt.id = a.bank_transaction_id "
        "JOIN documents d ON d.id = a.document_id "
        "WHERE substr(bt.tx_date, 1, 4) = ? AND d.is_void = 0 "
        "AND d.not_invoice_or_assimilated = 0 AND d.document_type IN (?, ?)",
        (str(year), *_INVOICE_DOC_TYPES),
    ).fetchall()
    sums: dict[int, list] = {}
    for r in rows:
        paid = abs(_d(r["paid"]))
        if not paid:
            continue
        allocated = abs(_d(r["allocated_amount"]))
        gross = abs(_d(r["amount_incl_vat"]))
        vat_share = abs(_d(r["vat_amount"])) / gross if gross else Decimal(0)
        entry = sums.setdefault(
            r["tx_id"], [Decimal(0), Decimal(0), {}, paid, Decimal(0), Decimal(0)]
        )
        entry[0] += allocated
        entry[1] += allocated * vat_share
        entry[2][r["document_id"]] = entry[2].get(r["document_id"], Decimal(0)) + allocated
        if str(r["document_date"] or "")[:4] < str(year):
            entry[4] += allocated
            entry[5] += allocated * vat_share
    coverage = {}
    for tx_id, (allocated, vat, invoices, paid, earlier, earlier_vat) in sums.items():
        covered = min(Decimal(1), allocated / paid)
        vat = min(covered, vat / paid)
        earlier = min(covered, earlier / paid)
        coverage[tx_id] = (covered, vat, invoices, earlier, min(vat, earlier_vat / paid))
    return coverage


def _settled_fees(
    conn: Connection, year: int, accounts: FeeAccounts
) -> tuple[list[dict], list[str]]:
    """The fee invoices booked unpaid at a closing date and settled in ``year``.

    Such an invoice is in the result of the year it was booked; the movement that
    pays it later is booked on the supplier account (``open_items.settle``) and has
    no fee line, so the payments' own entries never show it. The closing entry says
    what the invoice was for, the settlement what was paid and when: 281.50 is on
    what is paid (art. 57 CIR92), so the payment counts in the year it is made.

    Returns the payments — the movement, the amount it settled, the part of the
    closing entry that sits on fee accounts, the invoice's share of VAT — and one
    warning per fee invoice closed in ``year`` without a bank movement: a set-off or
    a payment in cash is a payment too, a loss is not, and nothing here tells which.
    """
    from komptine import open_items

    try:
        settlements = [
            s for s in open_items.list_settlements(conn) if s["settled_on"][:4] == str(year)
        ]
        if not settlements:
            return [], []
        items = {
            i.document_id: i
            for i in open_items.open_items(conn, include_settled=True)
            if i.document_type in _INVOICE_DOC_TYPES
        }
        wanted = sorted({s["document_id"] for s in settlements if s["document_id"] in items})
        if not wanted:
            return [], []
        entry_ids = sorted({e for d in wanted for e in items[d].entry_ids})
        marks = ",".join("?" * len(entry_ids))
        of_entry: dict[int, list] = {}
        for r in conn.execute(
            f"SELECT entry_id, account_code, debit, credit FROM journal_entry_lines "
            f"WHERE entry_id IN ({marks})",
            entry_ids,
        ).fetchall():
            of_entry.setdefault(r["entry_id"], []).append(r)
        marks = ",".join("?" * len(wanted))
        vat_share = {}
        for r in conn.execute(
            f"SELECT id, vat_amount, amount_incl_vat FROM documents WHERE id IN ({marks})", wanted
        ).fetchall():
            gross = abs(_d(r["amount_incl_vat"]))
            vat_share[r["id"]] = abs(_d(r["vat_amount"])) / gross if gross else Decimal(0)
    except OperationalError:  # a hand-built schema without open items: none to count
        return [], []

    payments, warnings = [], []
    for s in settlements:
        item = items.get(s["document_id"])
        if item is None:
            continue
        nature = [
            (r["account_code"], _d(r["debit"]) - _d(r["credit"]))
            for entry_id in item.entry_ids
            for r in of_entry.get(entry_id, ())
            if r["account_code"] != item.account_code
        ]
        fee = [(code, net) for code, net in nature if is_fee_account(code, accounts)]
        total = sum(net for _, net in nature)
        if not fee or not total:
            continue
        share = sum(net for _, net in fee) / total
        if s["bank_transaction_id"] is None:
            warnings.append(
                f"{item.counterparty}: {item.document_number}, a fee booked unpaid on"
                f" {item.booked_on}, was closed for {s['amount']} on {s['settled_on']}"
                f" without a bank movement ({s['reason']}) — a set-off or a payment in cash"
                " is a payment for the 281.50 and is NOT in the amounts here: add it by"
                " hand if that is what it was"
            )
            continue
        tx = conn.execute(
            "SELECT tx_date, currency, entity_id, counterparty_name FROM bank_transactions "
            "WHERE id = ?",
            (s["bank_transaction_id"],),
        ).fetchone()
        paid = _d(s["amount"]) * share
        payments.append(
            {
                "tx_id": s["bank_transaction_id"],
                "tx_date": tx["tx_date"],
                "currency": tx["currency"] or "EUR",
                "entity_id": tx["entity_id"] if tx["entity_id"] is not None else item.entity_id,
                "counterparty_name": tx["counterparty_name"] or item.counterparty,
                # Money out for an invoice, money back for a credit note.
                "contribution": paid if item.document_type == "purchase_invoice" else -paid,
                # What the settlement itself came to, fees or not.
                "settled": _d(s["amount"]),
                "vat": vat_share[item.document_id],
                "accounts": {code for code, _ in fee},
                "invoice": item.document_id,
            }
        )
    return payments, warnings


def compute_fiches(
    conn: Connection,
    year: int,
    *,
    filed_fiches: list[FiledFiche] | None = None,
) -> FichesResult:
    """Compute the 281.50 candidate set for *year* from komptine's own ledger.

    Pure read-only compute; see the module docstring for the pipeline. When
    *filed_fiches* is given (a parsed filed Belcotax XML), the per-beneficiary
    komptine-vs-filed ``reconciliation`` table is populated.
    """
    result = FichesResult(year=year)
    identities = load_beneficiary_identities(conn)
    if not identities:
        result.warnings.append(
            "no beneficiary identities (fiche_beneficiaries empty or missing) — "
            "all candidates are unresolved until identities are confirmed"
        )
    result.code_convention = _code_convention(conn, year)

    names, groups = _entity_groups(conn)

    # --- cash-paid basis, nature-gated on the journal expense leg -----------
    rows = conn.execute(_FEE_LEGS_QUERY, (str(year),)).fetchall()
    txs: dict[int, dict] = {}
    for r in rows:
        tx = txs.setdefault(
            r["tx_id"],
            {
                "tx_date": r["tx_date"],
                "amount": _d(r["amount"]),
                "currency": r["currency"] or "EUR",
                "entity_id": r["entity_id"],
                "counterparty_name": r["counterparty_name"],
                "legs": [],
            },
        )
        tx["legs"].append((r["account_code"], _d(r["debit"]) - _d(r["credit"])))

    # payments per beneficiary group root (and per anonymous counterparty)
    accounts = fee_accounts(conn)
    coverage = _invoice_coverage(conn, year)
    # The movements paired as a wash (``matching.create_offset``): a refund says what it
    # reverses for the amount it is paired for, and the date of the payment it returns.
    offsets: dict[int, list[tuple[Decimal, str, int]]] = {}
    for r in conn.execute(
        "SELECT o.bank_transaction_id AS a, o.offset_transaction_id AS b, o.amount,"
        " ta.tx_date AS a_date, tb.tx_date AS b_date FROM bank_transaction_offsets o"
        " JOIN bank_transactions ta ON ta.id = o.bank_transaction_id"
        " JOIN bank_transactions tb ON tb.id = o.offset_transaction_id"
    ).fetchall():
        amount = abs(_d(r["amount"]))
        offsets.setdefault(r["a"], []).append((amount, r["b_date"], r["b"]))
        offsets.setdefault(r["b"], []).append((amount, r["a_date"], r["a"]))
    # A pair ties a refund to a fee paid in the year only if that payment is one: booked on
    # a fee account. Paired with a movement imported and never booked, 500.00 back cut an
    # unrelated 600.00 fee to 100.00 with no warning.
    fee_txs = {
        tx_id
        for tx_id, tx in txs.items()
        if any(is_fee_account(code, accounts) for code, _ in tx["legs"])
    }
    paid: dict[object, dict] = {}
    for tx_id, tx in sorted(txs.items()):
        fee_legs = [(code, net) for code, net in tx["legs"] if is_fee_account(code, accounts)]
        if not fee_legs:
            continue
        fee_net = sum(net for _, net in fee_legs)
        nature_net = sum(net for _, net in tx["legs"])
        if fee_net == nature_net:
            contribution = -tx["amount"]  # signed bank amount: outflow → positive paid
        else:
            contribution = fee_net
            result.warnings.append(
                f"tx {tx_id} ({tx['tx_date']}): mixed-nature entry — using the "
                f"fee-leg portion {fee_net} {tx['currency']} of bank amount {tx['amount']}"
            )
        entity_id = tx["entity_id"]
        if entity_id is not None:
            key: object = groups[entity_id][0]
        else:
            key = f"?{(tx['counterparty_name'] or 'unknown counterparty').casefold()}"
        bucket = paid.setdefault(
            key,
            {
                "payments": [],
                "accounts": set(),
                "entity_ids": set(),
                "no_entity": [],
                "invoices": set(),
                "refunds": [],
                "untied_refunds": [],
            },
        )
        if entity_id is not None:
            bucket["entity_ids"].add(entity_id)
        else:
            bucket["no_entity"].append(tx_id)
        # Excluding VAT, and the part an invoice covers. A refund (negative) takes them
        # from the credit note or the invoice it is linked to: the VAT it returns is no
        # fee, and the supply it reverses was invoiced.
        covered, vat, invoices, earlier_doc, earlier_vat = coverage.get(
            tx_id, (Decimal(0), Decimal(0), {}, Decimal(0), Decimal(0))
        )
        tied = Decimal(1)
        if contribution < 0:
            # Money back nets only for what says which supply it reverses: the part its
            # credit notes or invoices are allocated, and the part paired with a payment of
            # the year. The rest, taken off the year's fees, cancelled unrelated fees: a
            # refund of an earlier year's supply (which the matcher cannot link to its
            # invoice, paid in full) took 500.00 off 600.00 paid without an invoice, and so
            # did 500.00 paired with a payment of 100.00 only. It is named in a warning.
            # A credit note or an invoice of an earlier year, or a payment of one, is that
            # year's supply: the refund is named for that year's slip, never taken off this
            # year's fees (a 2024 credit note refunded in 2025 cut 600.00 paid in 2025 to
            # 100.00 for a payee outside the exemption).
            bank = abs(tx["amount"])
            pairs = offsets.get(tx_id, ())
            this_year = sum(
                (a for a, day, other in pairs if day[:4] == str(year) and other in fee_txs),
                Decimal(0),
            )
            earlier = sum((a for a, day, _o in pairs if day[:4] < str(year)), Decimal(0))
            covered, vat = covered - earlier_doc, vat - earlier_vat
            tied = min(Decimal(1), covered + this_year / bank) if bank else Decimal(1)
            if tied < 1:
                untied = -contribution * (1 - tied)
                before = min(-contribution * earlier / bank, untied)
                documents = min(-contribution * earlier_doc, untied - before)
                years = sorted({day[:4] for _a, day, _o in pairs if day[:4] < str(year)})
                bucket["untied_refunds"].append(
                    (
                        tx_id,
                        tx["tx_date"],
                        tx["currency"],
                        -contribution,
                        untied,
                        before,
                        documents,
                        years,
                    )
                )
            bucket["invoices"].update(invoices)
            if invoices:
                bucket["refunds"].append(
                    (tx["tx_date"], contribution, abs(tx["amount"]), tx["currency"], invoices)
                )
            bucket["accounts"].update(code for code, _ in fee_legs)
            if tied <= 0:
                continue
        net = contribution * (tied - vat)
        covered_net = contribution * (covered - vat)
        bucket["payments"].append(
            (tx_id, tx["tx_date"], tx["currency"], contribution * tied, net, covered_net)
        )
        if contribution >= 0:
            bucket["invoices"].update(invoices)
            bucket["accounts"].update(code for code, _ in fee_legs)

    # A fee invoice booked unpaid at a closing date: its payment sits on the supplier
    # account, and counts here for what it settles, wholly linked to its invoice.
    settled_fees, not_by_bank = _settled_fees(conn, year, accounts)
    result.warnings.extend(not_by_bank)
    for fee in settled_fees:
        entity_id = fee["entity_id"]
        if entity_id is not None:
            key = groups[entity_id][0]
        else:
            key = f"?{(fee['counterparty_name'] or 'unknown counterparty').casefold()}"
        bucket = paid.setdefault(
            key,
            {
                "payments": [],
                "accounts": set(),
                "entity_ids": set(),
                "no_entity": [],
                "invoices": set(),
                "refunds": [],
                "untied_refunds": [],
            },
        )
        contribution = fee["contribution"]
        # Wholly linked to its invoice or credit note, either way.
        net = contribution * (1 - fee["vat"])
        covered_net = net
        bucket["payments"].append(
            (fee["tx_id"], fee["tx_date"], fee["currency"], contribution, net, covered_net)
        )
        bucket["invoices"].add(fee["invoice"])
        if contribution < 0:
            bucket["refunds"].append(
                (
                    fee["tx_date"],
                    contribution,
                    abs(fee["settled"]),
                    fee["currency"],
                    {fee["invoice"]: abs(fee["settled"])},
                )
            )
        bucket["accounts"].update(fee["accounts"])
        if entity_id is not None:
            bucket["entity_ids"].add(entity_id)
        else:
            bucket["no_entity"].append(fee["tx_id"])

    # The documents a refund reverses, by date: one of an earlier year is that year's supply.
    reversed_ids = sorted({d for b in paid.values() for *_r, docs in b["refunds"] for d in docs})
    reversed_dates: dict[str, str] = {}
    for start in range(0, len(reversed_ids), 400):
        batch = reversed_ids[start : start + 400]
        marks = ",".join("?" * len(batch))
        for r in conn.execute(
            f"SELECT id, document_date FROM documents WHERE id IN ({marks})", batch
        ).fetchall():
            reversed_dates[r["id"]] = r["document_date"] or ""

    # --- supporting evidence: invoices on file + establishment country ------
    year_invoices: dict[int, set[str]] = {}
    doc_countries: dict[int, str] = {}
    doc_rows = conn.execute(
        "SELECT id, entity_id, document_type, document_date, supplier_country_code "
        "FROM documents WHERE is_void = 0 AND not_invoice_or_assimilated = 0 "
        "AND entity_id IS NOT NULL AND document_type IN (?, ?) "
        "ORDER BY document_date",
        _INVOICE_DOC_TYPES,
    ).fetchall()
    for r in doc_rows:
        if r["document_date"][:4] == str(year):
            year_invoices.setdefault(r["entity_id"], set()).add(r["id"])
        if r["supplier_country_code"]:
            doc_countries[r["entity_id"]] = r["supplier_country_code"]  # latest wins

    vat_countries: dict[int, str] = {}
    for r in conn.execute(
        "SELECT entity_id, country_code FROM entity_vat_numbers "
        "WHERE country_code IS NOT NULL ORDER BY id"
    ).fetchall():
        cc = str(r["country_code"]).strip().upper()
        if len(cc) == 2 and cc.isalpha():
            vat_countries.setdefault(r["entity_id"], cc)

    rate_book = _RateBook(conn, {p[2] for b in paid.values() for p in b["payments"]}, year)

    # --- per-beneficiary gates ----------------------------------------------
    candidates: list[Fiche] = []
    for key in sorted(paid, key=str):
        bucket = paid[key]
        member_ids = sorted(bucket["entity_ids"])
        group = groups[member_ids[0]] if member_ids else []

        identity = None
        id_members = [eid for eid in group if eid in identities]
        if len(id_members) > 1:
            result.warnings.append(
                f"entities {id_members} are duplicates of one beneficiary but each "
                f"has a fiche_beneficiaries row — using entity {id_members[0]}"
            )
        if id_members:
            identity = identities[id_members[0]]

        if member_ids:
            rep_id = id_members[0] if id_members else member_ids[0]
            name = (identity.last_name if identity and identity.last_name else None) or names[
                rep_id
            ]
        else:
            name = str(key)[1:]  # anonymous counterparty key

        amount_eur = Decimal("0.00")  # the year's payments, excluding VAT
        covered_eur = Decimal("0.00")  # of which linked to an invoice
        native_totals: dict[str, Decimal] = {}
        methods: set[str] = set()
        for tx_id, tx_date, ccy, contribution, net, covered_net in bucket["payments"]:
            native_totals[ccy] = native_totals.get(ccy, Decimal(0)) + contribution
            eur, method = rate_book.convert(net, ccy, tx_date)
            if eur is None:
                result.warnings.append(
                    f"{name}: no {ccy}→EUR rate on or before {tx_date} and no "
                    f"{year} year-end rate — tx {tx_id} EXCLUDED from the total"
                )
                continue
            amount_eur += eur
            covered_eur += rate_book.convert(covered_net, ccy, tx_date)[0]
            if method != "eur":
                methods.add(method)
        fx_method = "+".join(sorted(methods)) if methods else "eur_only"

        # establishment country: confirmed identity > VAT number > document
        country: str | None = None
        if identity and identity.nis_country_code is not None:
            country = NIS_TO_ISO.get(identity.nis_country_code)
        if country is None:
            for eid in group:
                if eid in vat_countries:
                    country = vat_countries[eid]
                    break
        if country is None:
            for eid in group:
                if eid in doc_countries:
                    country = str(doc_countries[eid]).strip().upper()
                    break

        invoice_count = len(bucket["invoices"])  # the invoices its payments settle
        # The year's invoices on file, one by one: an invoice of another year that a payment
        # of this one settles (a refund of a 2024 credit note) is not one of them.
        on_file_ids = set().union(*(year_invoices.get(eid, set()) for eid in group))
        on_file = len(on_file_ids)

        cent = Decimal("0.01")
        for row in bucket["untied_refunds"]:
            tx_id, tx_date, ccy, total, untied, before, documents, years = row
            total, untied, before, documents = (
                x.quantize(cent) for x in (total, untied, before, documents)
            )
            rest = untied - before - documents  # the documents' part is named below
            if before >= cent:
                result.warnings.append(
                    f"{name}: {before} {ccy} refunded on {tx_date} (tx {tx_id}) returns a"
                    f" payment of {', '.join(years)} it is paired with: it is NOT taken off the"
                    f" fees of {year}; check the slip of {', '.join(years)}"
                )
            if rest >= cent:
                part = f"{rest} {ccy}" if rest == total else f"{rest} {ccy} of the {total} {ccy}"
                result.warnings.append(
                    f"{name}: {part} refunded on {tx_date} (tx {tx_id}) on fee accounts is"
                    f" linked to no credit note or invoice and offsets no payment of {year}: it"
                    " is NOT taken off the fees, as nothing says which supply it reverses, nor"
                    " of which year. Match it to the credit note it refunds (komptine match"
                    f" manual {tx_id} <document>), or pair it with the payment it returns"
                    f" (komptine bank offset {tx_id} <payment>)"
                )

        # A refund of a supply of an earlier year: that year's slip is the one to check,
        # for the part of the refund allocated to its invoices.
        for tx_date, contribution, refunded, ccy, docs in bucket["refunds"]:
            by_year: dict[int, list[str]] = {}
            for d in sorted(docs):
                day = reversed_dates.get(d, "")
                if day[:4].isdigit() and int(day[:4]) < year:
                    by_year.setdefault(int(day[:4]), []).append(d)
            if by_year:
                parts = "; ".join(
                    f"{sum((docs[d] for d in ids), Decimal(0)).quantize(Decimal('0.01'))} "
                    f"{ccy} on {', '.join(ids)} of {y}"
                    for y, ids in sorted(by_year.items())
                )
                which = "that year" if len(by_year) == 1 else "each of those years"
                # The bank refund is what its invoices were allocated; its fee part, what
                # the slips count (a refund also of other costs is not all fees).
                total = refunded.quantize(Decimal("0.01"))
                fees = (-contribution).quantize(Decimal("0.01"))
                part = f" ({fees} {ccy} of it on fee accounts)" if fees != total else ""
                result.warnings.append(
                    f"{name}: {total} {ccy} refunded on {tx_date}{part} reverses {parts}: "
                    f"check the slip of {which}"
                )

        if not bucket["payments"]:
            # Only refunds left out of the amounts, named above: nothing paid in the year, so
            # no line « net cash paid 0.00 » under the threshold either.
            continue

        # Exemption (art. 57 al. 3 CIR92): the supplies of an EEA-established payee for
        # which an invoice was issued, so payment by payment. The human's override
        # decides for the whole payee, either way. The invoiced and uninvoiced parts are
        # added up apart: a refund linked to an invoice or a credit note takes back from the
        # invoiced part only, never from the payments without an invoice (one reversing a
        # supply of an earlier year leaves this year's other payments whole).
        override = identity.dispense_override if identity else None
        exempt_eur = Decimal("0.00")
        reportable_eur = amount_eur
        if override is None and country in EEA_COUNTRIES:
            exempt_eur = max(covered_eur, Decimal("0.00"))
            reportable_eur = max(amount_eur - covered_eur, Decimal("0.00"))

        # negative floor (fiche amounts are never negative)
        if reportable_eur <= 0 and exempt_eur <= 0:
            result.below_threshold.append(
                BelowThresholdBeneficiary(
                    name=name,
                    entity_ids=member_ids,
                    amount_eur=max(amount_eur, Decimal("0.00")),
                    reason=f"net cash paid {amount_eur} EUR ≤ 0 (floored at 0)",
                )
            )
            continue
        if override is None and country in EEA_COUNTRIES and reportable_eur and on_file:
            unlinked = len(on_file_ids - bucket["invoices"])
            if unlinked > 0:
                result.warnings.append(
                    f"{name}: {unlinked} invoice(s) of {year} on file are linked to no payment "
                    f"— the art. 57 al. 3 exemption covers a payment linked to its invoice; "
                    f"match them, or the {reportable_eur} EUR without an invoice go on a fiche"
                )

        # €250 de-minimis on what would go on the fiche (art. 30 §1 AR/CIR92)
        if override != 1 and not exempt_eur and reportable_eur < DE_MINIMIS_EUR:
            result.below_threshold.append(
                BelowThresholdBeneficiary(
                    name=name,
                    entity_ids=member_ids,
                    amount_eur=reportable_eur,
                    reason="below €250 de-minimis (art. 30 §1 AR/CIR92)",
                )
            )
            continue
        if override == 1:
            result.dispensed.append(
                DispensedBeneficiary(
                    name=name,
                    entity_ids=member_ids,
                    amount_eur=amount_eur,
                    country_code=country,
                    invoice_count=invoice_count,
                    reason="dispense_override = 1 (human-confirmed)",
                )
            )
            continue
        if exempt_eur and reportable_eur < DE_MINIMIS_EUR:
            rest = (
                f"; {reportable_eur} EUR without an invoice, under the €250 de-minimis"
                if reportable_eur
                else ""
            )
            result.dispensed.append(
                DispensedBeneficiary(
                    name=name,
                    entity_ids=member_ids,
                    amount_eur=exempt_eur + reportable_eur,
                    country_code=country,
                    invoice_count=invoice_count,
                    reason=(
                        f"EEA-established ({country}), payments linked to {invoice_count} "
                        f"invoice(s) (art. 57 al. 3 CIR92){rest}"
                    ),
                )
            )
            continue

        # The box: the beneficiary's override (2.060 for commissions), else 2.061.
        code_overridden = bool(identity and identity.fiche_code_override)
        if identity and identity.fiche_code_override:
            code = identity.fiche_code_override
        elif result.code_convention == "strict":
            # A filed year keeps the convention it was filed with.
            is_company = identity is not None and not identity.is_individual
            code = CODE_COMMISSIONS if is_company else CODE_HONORAIRES
        else:
            code = CODE_HONORAIRES

        issues: list[str] = []
        if not member_ids:
            issues.append("no entity on bank transaction(s)")
        if identity is None:
            issues.append("no confirmed identity (fiche_beneficiaries)")
        elif not identity.is_complete():
            issues.append("identity incomplete (need last_name, address, city, NIS country)")

        candidates.append(
            Fiche(
                name=name,
                entity_ids=member_ids,
                amount_eur=reportable_eur,
                covered_eur=exempt_eur,
                native_totals=native_totals,
                accounts=sorted(bucket["accounts"]),
                payments=len(bucket["payments"]),
                fx_method=fx_method,
                country_code=country,
                code=code,
                code_overridden=code_overridden,
                identity=identity,
                issues=issues,
            )
        )

    candidates.sort(key=lambda f: (-f.amount_eur, f.name.casefold()))
    for fiche in candidates:
        if fiche.issues:
            result.unresolved.append(fiche)
        else:
            result.fiches.append(fiche)
    result.total_eur = sum(
        (f.amount_eur for f in [*result.fiches, *result.unresolved]), Decimal("0.00")
    )

    if filed_fiches is not None:
        result.reconciliation = _reconcile_with_filed(result, filed_fiches)
    return result


def _reconcile_with_filed(
    result: FichesResult, filed_fiches: list[FiledFiche]
) -> list[ReconciliationRow]:
    """Match filed beneficiaries to computed candidates by name (deterministic)."""
    computed: list[tuple[str, Decimal, str]] = []  # (name, eur, status)
    for f in result.fiches:
        computed.append((f.name, f.amount_eur, "fiche"))
    for f in result.unresolved:
        computed.append((f.name, f.amount_eur, "unresolved"))
    for dsp in result.dispensed:
        computed.append((dsp.name, dsp.amount_eur, "dispensed"))
    for bt in result.below_threshold:
        computed.append((bt.name, bt.amount_eur, "below_threshold"))

    def _norm(s: str) -> str:
        s = re.sub(r"\s*\(.*?\)\s*", " ", s)  # drop parentheticals
        return re.sub(r"\s+", " ", s).strip().casefold()

    rows: list[ReconciliationRow] = []
    used: set[int] = set()
    for filed in sorted(filed_fiches, key=lambda f: f.volgnummer):
        fname = _norm(filed.name)
        match_idx = None
        for i, (cname, _, _) in enumerate(computed):
            if i not in used and _norm(cname) == fname:
                match_idx = i
                break
        if match_idx is None:  # containment either way (e.g. 'Alpha' vs 'Alpha Ltd')
            hits = [
                i
                for i, (cname, _, _) in enumerate(computed)
                if i not in used and (fname in _norm(cname) or _norm(cname) in fname)
            ]
            if len(hits) == 1:
                match_idx = hits[0]
        if match_idx is None:
            rows.append(
                ReconciliationRow(
                    name=filed.name,
                    filed_eur=filed.amount_total,
                    komptine_eur=None,
                    delta_eur=None,
                    komptine_status="missing",
                    note=f"no {display_name()} candidate matched by name",
                )
            )
            continue
        used.add(match_idx)
        cname, ceur, status = computed[match_idx]
        rows.append(
            ReconciliationRow(
                name=filed.name,
                filed_eur=filed.amount_total,
                komptine_eur=ceur,
                delta_eur=(ceur - filed.amount_total).quantize(_CENT),
                komptine_status=status,
                note=f"matched {display_name()} candidate '{cname}'"
                if _norm(cname) != fname
                else "",
            )
        )
    for i, (cname, ceur, status) in enumerate(computed):
        if i not in used and status in ("fiche", "unresolved"):
            rows.append(
                ReconciliationRow(
                    name=cname,
                    filed_eur=None,
                    komptine_eur=ceur,
                    delta_eur=None,
                    komptine_status="komptine_only",
                    note=f"declarable in {display_name()} but absent from the filed relevé",
                )
            )
    return rows


# ---------------------------------------------------------------------------
# Belcotax XML — parser (filed reference / seeding) and byte-valid writer
# ---------------------------------------------------------------------------


def _text(el: ET.Element, tag: str) -> str | None:
    child = el.find(tag)
    return child.text if child is not None else None


def _req(el: ET.Element, tag: str) -> str:
    value = _text(el, tag)
    if value is None:
        raise ValidationError(f"Belcotax XML: missing required element {tag}")
    return value


def parse_belcotax_xml(path: str | Path) -> list[FiledFiche]:
    """Parse the ``Fiche28150`` records of a filed Belcotax XML."""
    root = ET.parse(path).getroot()
    fiches: list[FiledFiche] = []
    for el in root.iter("Fiche28150"):
        fiches.append(
            FiledFiche(
                volgnummer=int(_req(el, "f2009_volgnummer")),
                name=_req(el, "f2013_naam"),
                first_name=_text(el, "f2114_voornamen"),
                address=_text(el, "f2015_adres"),
                city=_text(el, "f2017_gemeente"),
                postcode=_text(el, "f2112_buitenlandspostnummer"),
                nis_country_code=int(_req(el, "f2018_landwoonplaats")),
                is_individual=_req(el, "f50_2030_aardpersoon") == "1",
                fiscal_id=_text(el, "f50_2109_fiscaalidentificat"),
                amount_2060=Decimal(_req(el, "f50_2060_commissies")) / 100,
                amount_2061=Decimal(_req(el, "f50_2061_erelonenofvacatie")) / 100,
                amount_2062=Decimal(_req(el, "f50_2062_voordelenaardbedrag")) / 100,
                amount_2063=Decimal(_req(el, "f50_2063_kosten")) / 100,
                amount_total=Decimal(_req(el, "f50_2064_totaal")) / 100,
            )
        )
    return fiches


def seed_beneficiaries_from_belcotax_xml(conn: Connection, path: str | Path) -> SeedReport:
    """Prefill ``fiche_beneficiaries`` from a previously filed Belcotax XML.

    Carries last year's confirmed identities (address, NIS country, fiscal ID,
    person/company flag) forward. Entities are matched by exact
    case-insensitive name/alias (a trailing parenthetical is also tried, e.g.
    "Alpha Solutions Gmbh (JEAN EXEMPLE)" → "Alpha Solutions Gmbh");
    unmatched or ambiguous names are reported, never guessed. Existing rows
    are never overwritten. Caller commits.
    """
    report = SeedReport()
    filed = parse_belcotax_xml(path)
    identities = load_beneficiary_identities(conn)

    lookup: dict[str, set[int]] = {}
    for r in conn.execute("SELECT id, name FROM entities").fetchall():
        lookup.setdefault(r["name"].casefold(), set()).add(r["id"])
    for r in conn.execute("SELECT entity_id, alias FROM entity_aliases").fetchall():
        lookup.setdefault(r["alias"].casefold(), set()).add(r["entity_id"])

    for fiche in filed:
        keys = [fiche.name.casefold()]
        stripped = re.sub(r"\s*\(.*?\)\s*$", "", fiche.name).strip()
        if stripped and stripped.casefold() not in keys:
            keys.append(stripped.casefold())
        matches: set[int] = set()
        for key in keys:
            if key in lookup:
                matches = lookup[key]
                break
        if not matches:
            report.unmatched.append(fiche.name)
            continue
        if len(matches) > 1:
            report.ambiguous.append((fiche.name, sorted(matches)))
            continue
        entity_id = next(iter(matches))
        if entity_id in identities:
            report.skipped_existing.append((entity_id, fiche.name))
            continue
        conn.execute(
            "INSERT INTO fiche_beneficiaries (entity_id, is_individual, first_name, "
            "last_name, address, city, postcode, nis_country_code, fiscal_id, "
            "fiscal_id_country, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                entity_id,
                1 if fiche.is_individual else 0,
                fiche.first_name,
                fiche.name,
                fiche.address,
                fiche.city,
                fiche.postcode,
                fiche.nis_country_code,
                fiche.fiscal_id,
                NIS_TO_ISO.get(fiche.nis_country_code),
                "seeded from a filed relevé, confirm",
            ),
        )
        identities[entity_id] = BeneficiaryIdentity(  # guard duplicate names in-file
            entity_id=entity_id,
            is_individual=fiche.is_individual,
            first_name=fiche.first_name,
            last_name=fiche.name,
            address=fiche.address,
            city=fiche.city,
            postcode=fiche.postcode,
            nis_country_code=fiche.nis_country_code,
            fiscal_id=fiche.fiscal_id,
            fiscal_id_country=NIS_TO_ISO.get(fiche.nis_country_code),
            dispense_override=None,
            fiche_code_override=None,
            notes="seeded from a filed relevé, confirm",
        )
        report.seeded.append((entity_id, fiche.name))
    return report


_KBO_RE = re.compile(r"^\d{10}$")

#: Filer keys required by the Belcotax envelope (v0014..v0024 / a10xx).
_FILER_REQUIRED = (
    "name",
    "address",
    "postcode",
    "city",
    "phone",
    "contact_person",
    "email",
    "enterprise_number",
)


def write_belcotax_xml(
    result: FichesResult,
    filing_data: dict[str, dict],
    path: str | Path,
    *,
    filer: dict[str, str],
) -> list[str]:
    """Write the byte-valid Belcotax-on-web XML for ``result.fiches``.

    Element order is XSD-significant and mirrors a filed reference deposit:
    UTF-8 (no BOM), CRLF line endings, 2-space indent, single-quoted XML
    declaration, amounts as unsigned integer cents, optional tags omitted
    (never emitted empty). Control-total invariants: per fiche 2064 =
    2060+2061+2062+2063 and 2059 = 2×2064; r8010 = N+2; r8011 = N(N+1)/2;
    r8012 = Σ2059; r9010 = 3; r9011 = r8010+2; r9012 = r8011; r9013 = r8012.

    *filing_data* may carry a ``filer`` section overriding the *filer* dict.
    Returns warnings (e.g. unresolved candidates not on any fiche).
    """
    warnings: list[str] = []
    filer = {**filer, **filing_data.get("filer", {})}
    missing = [k for k in _FILER_REQUIRED if not filer.get(k)]
    if missing:
        raise ValidationError(f"Belcotax filer identification incomplete: missing {missing}")
    kbo = str(filer["enterprise_number"])
    if not _KBO_RE.match(kbo):
        raise ValidationError(f"enterprise_number must be 10 digits (KBO), got {kbo!r}")
    language = str(filer.get("language", "2"))
    creation_date = filer.get("creation_date") or _dt.date.today().strftime("%d-%m-%Y")

    if not result.fiches:
        raise ValidationError("No emittable fiches (all candidates unresolved or excluded)")
    incomplete = [
        f.name for f in result.fiches if f.identity is None or not f.identity.is_complete()
    ]
    if incomplete:
        raise ValidationError(
            f"Fiches with incomplete beneficiary identity: {incomplete} — confirm "
            f"them in fiche_beneficiaries before export"
        )
    if result.unresolved:
        warnings.append(
            f"{len(result.unresolved)} unresolved candidate(s) are NOT on any fiche: "
            + ", ".join(f.name for f in result.unresolved)
        )

    year = result.year
    root = ET.Element("Verzendingen")
    verzending = ET.SubElement(root, "Verzending")
    _sub(verzending, "v0002_inkomstenjaar", year)
    _sub(verzending, "v0010_bestandtype", "BELCOTAX")
    _sub(verzending, "v0011_aanmaakdatum", creation_date)
    _sub(verzending, "v0014_naam", filer["name"])
    _sub(verzending, "v0015_adres", filer["address"])
    _sub(verzending, "v0016_postcode", filer["postcode"])
    _sub(verzending, "v0017_gemeente", filer["city"])
    _sub(verzending, "v0018_telefoonnummer", filer["phone"])
    _sub(verzending, "v0021_contactpersoon", filer["contact_person"])
    _sub(verzending, "v0022_taalcode", language)
    _sub(verzending, "v0023_emailadres", filer["email"])
    _sub(verzending, "v0024_nationaalnr", kbo)
    _sub(verzending, "v0025_typeenvoi", "0")
    _sub(verzending, "v0028_landwoonplaats", "0")

    aangiften = ET.SubElement(verzending, "Aangiften")
    aangifte = ET.SubElement(aangiften, "Aangifte")
    _sub(aangifte, "a1002_inkomstenjaar", year)
    _sub(aangifte, "a1005_registratienummer", kbo)
    _sub(aangifte, "a1011_naamnl1", filer["name"])
    _sub(aangifte, "a1013_adresnl", filer["address"])
    _sub(aangifte, "a1014_postcodebelgisch", filer["postcode"])
    _sub(aangifte, "a1015_gemeente", filer["city"])
    _sub(aangifte, "a1016_landwoonplaats", "0")
    _sub(aangifte, "a1020_taalcode", language)

    opgaven = ET.SubElement(aangifte, "Opgaven")
    opgave = ET.SubElement(opgaven, "Opgave32550")

    fiches = sorted(result.fiches, key=lambda f: (-f.amount_eur, f.name.casefold()))
    sum_2059 = 0
    for i, fiche in enumerate(fiches, start=1):
        identity = fiche.identity
        cents = _cents(fiche.amount_eur)
        c2060 = cents if fiche.code == CODE_COMMISSIONS else 0
        c2061 = cents if fiche.code == CODE_HONORAIRES else 0
        c2062 = 0
        c2063 = 0
        c2064 = c2060 + c2061 + c2062 + c2063
        c2059 = 2 * c2064
        sum_2059 += c2059

        el = ET.SubElement(opgave, "Fiche28150")
        _sub(el, "f2002_inkomstenjaar", year)
        _sub(el, "f2005_registratienummer", kbo)
        _sub(el, "f2008_typefiche", "28150")
        _sub(el, "f2009_volgnummer", i)
        _sub(el, "f2013_naam", identity.last_name)
        _sub(el, "f2015_adres", identity.address)
        _sub(el, "f2017_gemeente", identity.city)
        _sub(el, "f2018_landwoonplaats", identity.nis_country_code)
        _sub(el, "f2027_taalcode", language)
        _sub(el, "f2028_typetraitement", "0")
        _sub(el, "f2029_enkelopgave325", "0")
        _sub(el, "f2112_buitenlandspostnummer", identity.postcode or "0000")
        if identity.is_individual and identity.first_name:
            _sub(el, "f2114_voornamen", identity.first_name)
        _sub(el, "f50_2030_aardpersoon", "1" if identity.is_individual else "2")
        _sub(el, "f50_2031_nihil", "0")
        _sub(el, "f50_2059_totaalcontrole", c2059)
        _sub(el, "f50_2060_commissies", c2060)
        _sub(el, "f50_2061_erelonenofvacatie", c2061)
        _sub(el, "f50_2062_voordelenaardbedrag", c2062)
        _sub(el, "f50_2063_kosten", c2063)
        _sub(el, "f50_2064_totaal", c2064)
        if identity.fiscal_id:
            _sub(el, "f50_2109_fiscaalidentificat", identity.fiscal_id)

    n = len(fiches)
    r8010 = n + 2
    r8011 = n * (n + 1) // 2
    _sub(aangifte, "r8002_inkomstenjaar", year)
    _sub(aangifte, "r8005_registratienummer", kbo)
    _sub(aangifte, "r8010_aantalrecords", r8010)
    _sub(aangifte, "r8011_controletotaal", r8011)
    _sub(aangifte, "r8012_controletotaal", sum_2059)

    _sub(verzending, "r9002_inkomstenjaar", year)
    _sub(verzending, "r9010_aantallogbestanden", "3")
    _sub(verzending, "r9011_totaalaantalrecords", r8010 + 2)
    _sub(verzending, "r9012_controletotaal", r8011)
    _sub(verzending, "r9013_controletotaal", sum_2059)

    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    text = "<?xml version='1.0' encoding='UTF-8'?>\n" + body
    Path(path).write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    return warnings


def _filer_from_company_info(conn: Connection, warnings: list[str]) -> dict[str, str]:
    from komptine.company import enterprise_number_of

    ci = {
        r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM company_info").fetchall()
    }
    # The company's enterprise number, or its VAT number's digits when that is all
    # there is — a company without a VAT number files 281.50 slips too.
    enterprise = (
        enterprise_number_of(
            {"enterprise_number": ci.get("enterprise_number"), "vat_number": ci.get("vat_number")}
        )
        or ""
    )
    contact = " ".join(x for x in (ci.get("contact_first"), ci.get("contact_last")) if x)
    filer = {
        "name": ci.get("name", ""),
        "address": ci.get("address_street", ""),
        "postcode": ci.get("address_postal", ""),
        "city": ci.get("address_city", ""),
        "phone": ci.get("contact_phone", ""),
        "contact_person": contact,
        "email": ci.get("contact_email", ""),
        "enterprise_number": enterprise,
    }
    if not all(filer.values()):
        warnings.append(
            "company_info incomplete for the Belcotax envelope — set the missing "
            "keys or provide a 'filer' section in fiches_filing_data"
        )
    return filer


def write_fiches_xml(
    conn: Connection, path: str | Path, year: int, *, allow_filed: bool = False
) -> FichesResult:
    """Convenience wrapper: compute, then write the Belcotax XML for *year*.

    Mirrors ``write_saft_xml``. Filer identity comes from ``company_info``,
    overridable via the ``filer`` section of ``fiches_filing_data``.

    Refuses to emit a deposit file for an income year already marked filed
    (``mark_fiches_filed``) unless ``allow_filed`` is set: a fresh emission
    for a filed year risks a duplicate/contradictory Belcotax sending — and
    when the year was filed OUTSIDE komptine the regenerated file would not even
    match the deposited one. An Export page left on a filed year must not hand
    out a new deposit XML for it.
    """
    if not allow_filed and is_fiches_filed(conn, year):
        raise ValidationError(
            f"Fiches 281.50 for income year {year} are already marked filed - "
            "a new deposit XML would duplicate or contradict the existing "
            "Belcotax sending. Use allow_filed (CLI: --allow-filed) only for "
            "a deliberate corrective re-emission."
        )
    result = compute_fiches(conn, year)
    filing_data = load_all_fiches_filing_data(conn, year)
    filer = _filer_from_company_info(conn, result.warnings)
    result.warnings.extend(write_belcotax_xml(result, filing_data, path, filer=filer))
    return result
