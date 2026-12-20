"""Deterministic UBL 2.0 e-invoice parser + batch importer.

An accountant's software can export one **UBL 2.0** XML per purchase pièce (e.g.
its purchase journal 600), which then sits among the company's unparsed files.
They are machine-readable, so they are ingested with **zero Anthropic cost**:

    <Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" ...>
      <cbc:ID>12345678</cbc:ID>
      <cbc:IssueDate>2024-01-31</cbc:IssueDate>
      <cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>
      <cac:AccountingSupplierParty>...KBO/VAT...name...</cac:AccountingSupplierParty>
      <cac:TaxTotal>/<cac:TaxSubtotal>...<cac:LegalMonetaryTotal>...

:func:`parse_ubl_invoice` turns the bytes into a docparse-compatible ``parsed``
dict (the exact shape :func:`komptine.documents.create_document_from_parsed`
consumes), or routes the file to a **review list** — never silently discarding
(fiches posture). :func:`import_ubl_batch` enumerates the unparsed XML files,
parses each, composite-pre-dedups against existing documents, and — unless
``dry_run`` — creates the komptine document via ``create_document_from_parsed``
with ``use_llm_fallback=False`` (no LLM, exact VAT/alias entity match only).

Purchases only: every document it creates is a ``purchase_invoice``. An e-invoice the
company issued itself — its own VAT or enterprise number, or its own name, as the
seller, as on its Peppol sales — goes to the review list with that reason, in a dry
run as with ``--apply``: read as a purchase, its output VAT would be deducted. So the
batch refuses to run while the company has neither a name nor a number recorded. A
purchase whose buyer is the company is addressed to the company's own entity; the
seller's VAT number is read from its tax scheme first (Peppol's seller VAT).

Design notes: see ``design/documents-and-files.md``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from komptine.branding import display_name
from komptine.utils import compute_composite_hash, normalize_vat_number

logger = logging.getLogger("komptine.ubl")

# --- UBL namespaces -------------------------------------------------------

_CBC = "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
_CAC = "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
_NS = {"cbc": _CBC, "cac": _CAC}

# The journal-600 pièces are purchases; a purchase VAT line's base classifies
# into 81 (goods) / 82 (services) / 83 (capital goods) by NATURE — which UBL
# does not carry. The default is 82 (services), the usual nature of such purchase
# pièces. Every doc whose grid was defaulted is flagged in the run report so the
# split is an explicit decision, never a silent one.
DEFAULT_PURCHASE_GRID = "82"

# Belgian reclaimable rates (percent form). Non-Belgian rates are zeroed and
# folded into the base (foreign-VAT rule — see CLAUDE.md / design/vat.md).
_BELGIAN_RATES = frozenset({Decimal("6"), Decimal("12"), Decimal("21")})

# Supplier names an accountant's export uses as placeholders around a non-invoice
# (expense claims, unknown vendors). A document with one of these as the
# "supplier" has no real counterparty → review, never create.
_PLACEHOLDER_SUPPLIERS = frozenset(
    {
        "dcl",  # déclaration de créance — an employee expense claim, not a vendor
        "onbekend",
        "onbekende leverancier",
        "fournisseur inconnu",
        "onbekende leverancier / fournisseur inconnu",
        "leverancier onbekend",
        "unknown",
        "unknown supplier",
    }
)

# Reconciliation tolerance between Σ(base + vat) and the payable total.
_RECON_TOL = Decimal("0.02")


# --- small helpers --------------------------------------------------------


def _text(el: ET.Element | None) -> str | None:
    """Stripped element text, or None for missing/blank."""
    if el is None or el.text is None:
        return None
    t = el.text.strip()
    return t or None


def _dec(s: str | None) -> Decimal | None:
    """Parse a decimal string, or None if absent/unparseable."""
    if s is None:
        return None
    try:
        return Decimal(str(s).strip())
    except (InvalidOperation, ValueError):
        return None


def is_belgian_enterprise_number(raw: str | None) -> bool:
    """True iff *raw* is a structurally valid Belgian enterprise (KBO) number.

    A KBO number is 10 digits (a 9-digit form is the same number without its
    leading zero); it starts with 0 or 1, and the last two digits are the
    modulo-97 check of the first eight. An accountant's export can tag EVERY
    supplier's identifier ``schemeAgencyName="KBO"`` — a foreign supplier's
    9-digit number too — so this check, not the scheme attribute, decides
    whether the number can seed a Belgian VAT match.
    """
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 9:
        d = "0" + d
    if len(d) != 10:
        return False
    if d[0] not in "01":
        return False
    try:
        base, check = int(d[:8]), int(d[8:])
    except ValueError:
        return False
    return (97 - (base % 97)) == check


def looks_like_person_name(s: str | None) -> bool:
    """Heuristic: does *s* read as a person's name rather than a document number?

    The stub pièces carry a person in ``cbc:ID`` (e.g. "Jean Exemple",
    "MARIE EXEMPLE") where a real invoice carries a number. Document numbers
    almost always contain a digit or a separator; a bare run of 2-4 alphabetic
    words is a name.
    """
    if not s:
        return False
    s = s.strip()
    if any(c.isdigit() for c in s):
        return False
    words = s.split()
    if not (2 <= len(words) <= 4):
        return False
    return all(w.replace("-", "").replace(".", "").replace("'", "").isalpha() for w in words)


# --- parse result ---------------------------------------------------------


@dataclass
class UblResult:
    """Outcome of parsing one UBL file.

    ``status`` is ``"ok"`` (``parsed`` is a docparse-compatible dict ready for
    ``create_document_from_parsed``) or ``"review"`` (``parsed`` is None and
    ``review_reasons`` is non-empty). ``flags`` carry non-blocking notes that
    the run report surfaces (grid defaulted, foreign VAT zeroed, no VAT id, …).
    """

    status: str
    review_reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    parsed: dict | None = None
    supplier_name: str | None = None
    document_number: str | None = None
    document_date: str | None = None
    amount_incl_vat: str | None = None
    currency: str = "EUR"
    supplier_vat: str | None = None
    document_type: str = "purchase_invoice"
    #: Every identifier the supplier party carries (Peppol endpoint, party id, legal
    #: entity's and tax scheme's company id), as written: the batch reads in them
    #: whether the company itself issued the invoice.
    supplier_ids: list[str] = field(default_factory=list)
    #: The buyer (``AccountingCustomerParty``): its name and identifiers, as written. The
    #: batch reads in them whether the invoice is addressed to the company.
    buyer_name: str | None = None
    buyer_ids: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _party_name(party: ET.Element) -> str | None:
    """A party's trading name, else its registered legal name (Peppol's mandatory one)."""
    return _text(party.find(".//cac:PartyName/cbc:Name", _NS)) or _text(
        party.find(".//cac:PartyLegalEntity/cbc:RegistrationName", _NS)
    )


def _extract_supplier(root: ET.Element) -> tuple[str | None, str | None, str | None]:
    """Return (name, raw KBO/company id, country code) for the supplier party."""
    party = root.find(".//cac:AccountingSupplierParty", _NS)
    if party is None:
        return None, None, None
    name = _party_name(party)
    kbo = _text(party.find(".//cac:PartyIdentification/cbc:ID", _NS))
    if kbo is None:
        kbo = _text(party.find(".//cac:PartyLegalEntity/cbc:CompanyID", _NS))
    country = _text(party.find(".//cac:PostalAddress/cac:Country/cbc:IdentificationCode", _NS))
    return name, kbo, country


_PARTY_ID_PATHS = (
    ".//cbc:EndpointID",
    ".//cac:PartyIdentification/cbc:ID",
    ".//cac:PartyLegalEntity/cbc:CompanyID",
    ".//cac:PartyTaxScheme/cbc:CompanyID",
)


def _party_ids(root: ET.Element, role: str) -> list[str]:
    """Every identifier of the *role* party (``AccountingSupplierParty`` or
    ``AccountingCustomerParty``), in document order of the paths above."""
    party = root.find(f".//cac:{role}", _NS)
    if party is None:
        return []
    found = (_text(el) for path in _PARTY_ID_PATHS for el in party.findall(path, _NS))
    return [value for value in found if value]


def _supplier_ids(root: ET.Element) -> list[str]:
    """Every identifier of the supplier party."""
    return _party_ids(root, "AccountingSupplierParty")


def _checked_vat(raw: str | None) -> str | None:
    """*raw* as a VAT number with its state's prefix (``BE0123456749``), or None.

    A tax scheme's company id names its state: a Belgian number must pass the mod-97
    check, another state's is taken as written (two letters, then 2 to 12 characters).
    """
    from komptine.utils import VatNumber

    number = VatNumber.parse(raw)
    if number is None or number.country is None:
        return None
    if not re.fullmatch(r"[A-Z]{2}[0-9A-Z+*]{2,12}", number.normalized):
        return None
    if number.country == "BE" and not is_belgian_enterprise_number(number.digits_only):
        return None
    return number.normalized


def _supplier_tax_vat(root: ET.Element) -> tuple[str | None, str | None]:
    """(the VAT number, the raw id) of the supplier's tax scheme (Peppol's seller VAT).

    The first ``PartyTaxScheme`` whose scheme is VAT (or says none) and whose company id
    is a VAT number; (None, the first raw id) when none is.
    """
    party = root.find(".//cac:AccountingSupplierParty", _NS)
    if party is None:
        return None, None
    first_raw = None
    for scheme in party.findall(".//cac:PartyTaxScheme", _NS):
        raw = _text(scheme.find("cbc:CompanyID", _NS))
        kind = _text(scheme.find("cac:TaxScheme/cbc:ID", _NS))
        if raw is None or (kind is not None and kind.upper() != "VAT"):
            continue
        first_raw = first_raw or raw
        vat = _checked_vat(raw)
        if vat is not None:
            return vat, raw
    return None, first_raw


def _inferred_rate(base: Decimal, vat: Decimal) -> Decimal | None:
    """The one Belgian rate whose product on ``base``, rounded to the cent, is ``vat``.

    A subtotal's VAT is its base times the rate rounded to two decimals (EN 16931
    BR-CO-17), so an exact product would refuse most genuine invoices. ``None`` when no
    rate or more than one does (on a 0.10 base, 6 % and 12 % both give 0.01): a guessed
    rate would claim VAT the invoice may not carry.
    """
    cent = Decimal("0.01")
    matches = [r for r in _BELGIAN_RATES if (base * r / 100).quantize(cent, ROUND_HALF_UP) == vat]
    return matches[0] if len(matches) == 1 else None


def _build_vat_lines(
    root: ET.Element,
    *,
    default_grid: str,
) -> tuple[list[dict], list[str]]:
    """Derive komptine VAT lines from the UBL TaxSubtotals.

    Returns ``(vat_lines, flags)``. Each line is
    ``{vat_rate, base_amount, vat_amount, vat_grid_code}`` with a fractional
    rate string ("0.21"/"0.12"/"0.06"/"0"). Non-Belgian rates are zeroed and
    folded into the base (foreign-VAT rule); the goods/services grid nature is
    defaulted (flagged). Zero VAT + zero base lines are dropped.
    """
    lines: list[dict] = []
    flags: list[str] = []
    grid_defaulted = False
    subtotals = root.findall(".//cac:TaxSubtotal", _NS)
    for sub in subtotals:
        base = _dec(_text(sub.find("cbc:TaxableAmount", _NS)))
        vat = _dec(_text(sub.find("cbc:TaxAmount", _NS)))
        pct = _dec(_text(sub.find(".//cbc:Percent", _NS)))
        if base is None:
            base = Decimal("0")
        if vat is None:
            vat = Decimal("0")
        if base == 0 and vat == 0:
            continue  # empty line, nothing to classify

        rate: Decimal | None = None
        if pct is not None:
            if pct in _BELGIAN_RATES:
                rate = pct
            elif pct == 0:
                rate = Decimal("0")
            else:
                rate = None  # explicit but non-Belgian → foreign
        else:
            # No percent given: infer from the amounts.
            if vat == 0:
                rate = Decimal("0")
            elif base != 0:
                rate = _inferred_rate(base, vat)

        if rate is None:
            # Foreign / undeterminable VAT: not reclaimable. Fold the tax into
            # the base so the total is preserved, zero the rate.
            if vat != 0 and pct is None:
                flags.append(
                    f"VAT rate not stated and no unique Belgian rate for VAT {vat} on {base}: "
                    "zeroed (not reclaimable)"
                )
            elif vat != 0:
                flags.append(f"non-Belgian VAT {vat} on base {base} zeroed (not reclaimable)")
            base = base + vat
            vat = Decimal("0")
            rate = Decimal("0")

        grid_defaulted = True
        lines.append(
            {
                "vat_rate": str((rate / 100).normalize()) if rate != 0 else "0",
                "base_amount": str(base),
                "vat_amount": str(vat),
                "vat_grid_code": default_grid,
            }
        )

    if grid_defaulted:
        flags.append(
            f"purchase VAT grid defaulted to {default_grid} (goods/services nature not in UBL)"
        )
    return lines, flags


def parse_ubl_invoice(
    data: bytes,
    *,
    default_purchase_grid: str = DEFAULT_PURCHASE_GRID,
) -> UblResult:
    """Parse one UBL 2.0 invoice/credit-note into a :class:`UblResult`.

    Pure function — no I/O. Routes to the review list (``status="review"``)
    rather than creating a document when the pièce is a stub or structurally
    unusable; otherwise returns a docparse-compatible ``parsed`` dict.
    """
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        return UblResult(status="review", review_reasons=[f"malformed XML: {exc}"])

    tag = root.tag.split("}")[-1]
    if tag not in ("Invoice", "CreditNote"):
        return UblResult(status="review", review_reasons=[f"unexpected root element <{tag}>"])

    type_code = _text(root.find("cbc:InvoiceTypeCode", _NS)) or _text(
        root.find("cbc:CreditNoteTypeCode", _NS)
    )
    doc_number = _text(root.find("cbc:ID", _NS))
    doc_date = _text(root.find("cbc:IssueDate", _NS))
    supplier_name, kbo_raw, country = _extract_supplier(root)

    payable = root.find(".//cac:LegalMonetaryTotal/cbc:PayableAmount", _NS)
    tax_incl = root.find(".//cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount", _NS)
    total_el = payable if payable is not None else tax_incl
    currency = (
        (total_el.get("currencyID") if total_el is not None else None)
        or _text(root.find("cbc:DocumentCurrencyCode", _NS))
        or "EUR"
    )
    payable_amount = _dec(_text(payable))
    if payable_amount is None:
        payable_amount = _dec(_text(tax_incl))

    reasons: list[str] = []
    flags: list[str] = []

    # --- review gating -----------------------------------------------------
    if type_code == "381" or tag == "CreditNote":
        # A 381 in an accountant's export can be a net-positive "credit note"
        # with mixed +/- lines. Direction/sign needs a human — never guess.
        reasons.append("source-marked credit note (type 381) — verify sign/direction")
    if not doc_date:
        reasons.append("IssueDate missing")
    if payable_amount is None:
        reasons.append("no monetary total")
    elif payable_amount <= 0:
        reasons.append(f"payable amount {payable_amount} ≤ 0")
    if looks_like_person_name(doc_number):
        reasons.append(
            f"document number {doc_number!r} looks like a person (likely expense-claim stub)"
        )
    if not supplier_name or supplier_name.strip().lower() in _PLACEHOLDER_SUPPLIERS:
        reasons.append(
            f"unidentifiable supplier ({supplier_name!r})"
            if supplier_name
            else "supplier name missing"
        )

    vat_lines, vat_flags = _build_vat_lines(root, default_grid=default_purchase_grid)
    flags.extend(vat_flags)
    if not vat_lines:
        reasons.append("no usable VAT breakdown (no TaxSubtotal lines)")

    # --- reconciliation ----------------------------------------------------
    if vat_lines and payable_amount is not None:
        line_total = sum(Decimal(vl["base_amount"]) + Decimal(vl["vat_amount"]) for vl in vat_lines)
        if abs(line_total - payable_amount) > _RECON_TOL:
            reasons.append(
                f"totals do not reconcile (Σlines {line_total} vs payable {payable_amount})"
            )

    # --- supplier VAT ------------------------------------------------------
    # Peppol puts the seller's VAT number, with its state's prefix, on its tax scheme: it
    # comes first. Without one, a checksum-valid Belgian enterprise number of a party
    # whose address is Belgian or absent; anything else resolves by name.
    supplier_vat = None
    supplier_country = country
    tax_vat, tax_raw = _supplier_tax_vat(root)
    if tax_vat is not None:
        supplier_vat = tax_vat  # create_document_from_parsed stores its digits, learns its state
        supplier_country = country or {"EL": "GR"}.get(tax_vat[:2], tax_vat[:2])
    elif kbo_raw and is_belgian_enterprise_number(kbo_raw) and country in (None, "BE"):
        supplier_vat = normalize_vat_number(kbo_raw)
        supplier_country = "BE"
    elif kbo_raw:
        flags.append(f"supplier id {kbo_raw!r} not a valid Belgian VAT — resolved by name")
    elif not tax_raw:
        flags.append("no supplier VAT id — resolved by name")
    if tax_vat is None and tax_raw:
        by_name = "" if supplier_vat else " — resolved by name"
        flags.append(f"supplier tax-scheme id {tax_raw!r} is not a VAT number{by_name}")

    if currency != "EUR":
        flags.append(f"foreign currency {currency}")

    doc_type = "purchase_invoice"
    supplier_ids = _supplier_ids(root)
    buyer = root.find(".//cac:AccountingCustomerParty", _NS)
    buyer_name = _party_name(buyer) if buyer is not None else None
    buyer_ids = _party_ids(root, "AccountingCustomerParty")

    if reasons:
        return UblResult(
            status="review",
            review_reasons=reasons,
            flags=flags,
            supplier_name=supplier_name,
            document_number=doc_number,
            document_date=doc_date,
            amount_incl_vat=str(payable_amount) if payable_amount is not None else None,
            currency=currency,
            supplier_vat=supplier_vat,
            document_type=doc_type,
            supplier_ids=supplier_ids,
            buyer_name=buyer_name,
            buyer_ids=buyer_ids,
        )

    parsed = {
        "document_type": doc_type,
        "supplier_or_customer": supplier_name,
        "document_number": doc_number,
        "document_date": doc_date,
        "amount_incl_vat": str(payable_amount),
        "currency": currency,
        "supplier_vat": supplier_vat,
        "supplier_country_code": supplier_country,
        "vat_lines": vat_lines,
        "description": _text(root.find("cbc:Note", _NS)),
    }
    return UblResult(
        status="ok",
        review_reasons=[],
        flags=flags,
        parsed=parsed,
        supplier_name=supplier_name,
        document_number=doc_number,
        document_date=doc_date,
        amount_incl_vat=str(payable_amount),
        currency=currency,
        supplier_vat=supplier_vat,
        document_type=doc_type,
        supplier_ids=supplier_ids,
        buyer_name=buyer_name,
        buyer_ids=buyer_ids,
    )


# --- batch importer -------------------------------------------------------


@dataclass
class UblFileOutcome:
    """Per-file result of a batch run."""

    file_id: str
    filename: str
    status: str  # created | planned | duplicate | review | error
    supplier: str | None = None
    document_number: str | None = None
    document_date: str | None = None
    amount: str | None = None
    currency: str = "EUR"
    entity_name: str | None = None
    entity_created: bool | None = None
    duplicate_of: str | None = None
    review_reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    error: str | None = None
    #: The buyer is the company: the document is addressed to its own entity, not left
    #: on the pending-addressee queue.
    addressed_to_company: bool = False


@dataclass
class UblBatchResult:
    dry_run: bool
    outcomes: list[UblFileOutcome]

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def to_company(self) -> int:
        """Created (or planned) documents whose buyer is the company."""
        return sum(
            1
            for o in self.outcomes
            if o.status in ("created", "planned") and o.addressed_to_company
        )

    def count(self, status: str) -> int:
        return sum(1 for o in self.outcomes if o.status == status)

    @property
    def created(self) -> int:
        # In dry-run the would-create outcomes are "planned".
        return self.count("created") + self.count("planned")

    @property
    def duplicates(self) -> int:
        return self.count("duplicate")

    @property
    def review(self) -> int:
        return self.count("review")

    @property
    def errors(self) -> int:
        return self.count("error")


def _unparsed_xml_files(conn) -> list[tuple[str, str]]:
    """The stored XML files not read into a document, whatever media type they were stored with.

    ``komptine doc ingest`` stores an e-invoice as ``application/xml``, but ``komptine file upload``
    and the API store the type the client gives: ``mimetypes`` guesses ``text/xml`` on Windows,
    and a client may give none. So both XML types count, and so does a name ending in ``.xml``
    (SQLite's LIKE ignores ASCII case).
    """
    rows = conn.execute(
        "SELECT df.id, df.filename FROM document_files df "
        "LEFT JOIN documents d ON d.id = df.id "
        "WHERE (df.content_type IN ('application/xml', 'text/xml') OR df.filename LIKE '%.xml') "
        "AND d.id IS NULL AND COALESCE(df.skip_parse, 0) = 0 "
        "ORDER BY df.filename"
    ).fetchall()
    return [(r["id"], r["filename"]) for r in rows]


def _existing_composites(conn) -> set[str]:
    return {
        r["composite_hash"]
        for r in conn.execute(
            "SELECT composite_hash FROM documents WHERE is_void = 0 AND composite_hash IS NOT NULL"
        ).fetchall()
    }


def _load_entity_maps(conn) -> tuple[dict[str, str], dict[str, str]]:
    """Preload (alias→name, VAT-core→name) maps for fast dry-run resolution.

    One pass over the entity tables instead of a remote round-trip per file —
    mirrors the resolution ``create_document_from_parsed`` does (VAT exact match
    first, then case-insensitive alias).
    """
    from komptine.utils import VatNumber

    alias_map = {
        r["alias"].strip().lower(): r["name"]
        for r in conn.execute(
            "SELECT ea.alias, e.name FROM entity_aliases ea JOIN entities e ON e.id = ea.entity_id"
        ).fetchall()
    }
    vat_map: dict[str, str] = {}
    for r in conn.execute(
        "SELECT ev.vat_number, e.name FROM entity_vat_numbers ev "
        "JOIN entities e ON e.id = ev.entity_id"
    ).fetchall():
        vn = VatNumber.parse(r["vat_number"])
        if vn is not None:
            vat_map[vn.core] = r["name"]
    return alias_map, vat_map


def _resolve_entity_readonly(
    supplier: str,
    supplier_vat: str | None,
    alias_map: dict[str, str],
    vat_map: dict[str, str],
) -> tuple[str, bool]:
    """Resolve (entity name, would_create_new) from preloaded maps — no I/O."""
    from komptine.utils import VatNumber

    if supplier_vat:
        vn = VatNumber.parse(supplier_vat)
        if vn is not None and vn.core in vat_map:
            return vat_map[vn.core], False
    hit = alias_map.get(supplier.strip().lower())
    if hit:
        return hit, False
    return supplier, True  # would create a new entity by name


@dataclass(frozen=True)
class _OwnCompany:
    """How an e-invoice names the company itself as its seller."""

    numbers: frozenset[str]  # VatNumber cores of its VAT and enterprise numbers
    names: frozenset[str]  # lowercased: its recorded name, its own entity's name and aliases


def _own_company(conn) -> _OwnCompany:
    """The company's numbers and names: company_info, and its own entity's VAT numbers,
    name and aliases."""
    from komptine.company import enterprise_number_of, load_company
    from komptine.entities import own_entity_id
    from komptine.utils import VatNumber

    settings = load_company(conn)
    raw_numbers = [settings["vat_number"], enterprise_number_of(settings)]
    names = [settings["name"]]
    own = own_entity_id(conn)
    if own is not None:
        names.append(conn.execute("SELECT name FROM entities WHERE id = ?", (own,)).fetchone()[0])
        names += [
            r["alias"]
            for r in conn.execute("SELECT alias FROM entity_aliases WHERE entity_id = ?", (own,))
        ]
        raw_numbers += [
            r["vat_number"]
            for r in conn.execute(
                "SELECT vat_number FROM entity_vat_numbers WHERE entity_id = ?", (own,)
            )
        ]
    parsed = (VatNumber.parse(raw) for raw in raw_numbers)
    return _OwnCompany(
        numbers=frozenset(number.core for number in parsed if number is not None),
        names=frozenset(name.strip().lower() for name in names if name and name.strip()),
    )


def _names_the_company(ids: list[str], name: str | None, own: _OwnCompany) -> str | None:
    """The identifier, else the name, by which a party is the company itself, or None."""
    from komptine.utils import VatNumber

    found = next((raw for raw in ids if VatNumber.parse(raw).core in own.numbers), None)
    if found is None and (name or "").strip().lower() in own.names:
        found = name
    return found


def _issued_by_company(res: UblResult, own: _OwnCompany) -> str | None:
    """Why the company itself issued this e-invoice — its own number or name as the seller —
    or None. Such an invoice is a sale: read as a purchase, its output VAT is deducted."""
    seller = _names_the_company(res.supplier_ids, res.supplier_name, own)
    if seller is None:
        return None
    return (
        f"issued by the company itself (the seller is {seller}): a sale, which this batch never"
        " reads as a purchase — read it as a sale_invoice and record it with `komptine doc"
        " record` (playbook 04)"
    )


def import_ubl_batch(
    conn_factory: Callable[[], object],
    *,
    dry_run: bool = True,
    limit: int | None = None,
    default_purchase_grid: str = DEFAULT_PURCHASE_GRID,
    use_llm_entity_match: bool = False,
) -> UblBatchResult:
    """Ingest the unparsed UBL XML pièces — parsing is always LLM-free.

    Enumerates the stored XML files (``application/xml`` or ``text/xml``, or named
    ``.xml``) with no ``documents`` row, ``skip_parse=0``; downloads the bytes; parses
    each via :func:`parse_ubl_invoice`; composite-pre-dedups against existing
    live documents; and, unless ``dry_run``, creates the document through
    :func:`komptine.documents.create_document_from_parsed`.

    Entity resolution is exact VAT/alias by default (``use_llm_entity_match=False``
    → ``use_llm_fallback=False``): a supplier with no exact match creates a new
    entity by name. With ``use_llm_entity_match=True`` the fuzzy match runs — with
    the model ``KOMPTINE_ENTITY_LLM`` names, none by default (see
    :func:`komptine.entities._resolve_entity_llm_backend`) — matching variant-named
    suppliers to existing entities instead of creating duplicates. Nothing is
    ever silently discarded: review-list items and per-doc flags are all returned.
    An e-invoice the company issued (:func:`_issued_by_company`) is a sale: it goes
    to the review list, never in as a purchase. One whose buyer is the company (its
    number or name, as for the seller) is addressed to the company's own entity, so it
    never waits on the pending-addressee queue; any other buyer leaves it there.

    Raises:
        ValidationError: The company has neither a name nor a number recorded: the
            batch could not tell its own sales from its suppliers' invoices.
    """
    from komptine import storage
    from komptine.documents import ParseAndCreateError, create_document_from_parsed
    from komptine.entities import own_entity_id
    from komptine.exceptions import ValidationError

    conn = conn_factory()
    try:
        files = _unparsed_xml_files(conn)
        existing = _existing_composites(conn)
        alias_map, vat_map = _load_entity_maps(conn) if dry_run else ({}, {})
        own = _own_company(conn)
        own_entity = own_entity_id(conn)
    finally:
        conn.close()
    if not own.numbers and not own.names:
        raise ValidationError(
            "Record the company first (`komptine company set --name … --vat-number …`): "
            "without its name or numbers the UBL batch cannot tell the company's own "
            "e-invoices — its sales — from its suppliers' invoices"
        )
    if limit is not None:
        files = files[:limit]

    seen_composites: set[str] = set()
    outcomes: list[UblFileOutcome] = []

    for file_id, filename in files:
        try:
            data, _, _ = storage.download_file(file_id)
        except Exception as exc:  # noqa: BLE001 — report, never abort the batch
            outcomes.append(UblFileOutcome(file_id, filename, "error", error=f"download: {exc}"))
            continue

        res = parse_ubl_invoice(data, default_purchase_grid=default_purchase_grid)
        base = UblFileOutcome(
            file_id=file_id,
            filename=filename,
            status=res.status,
            supplier=res.supplier_name,
            document_number=res.document_number,
            document_date=res.document_date,
            amount=res.amount_incl_vat,
            currency=res.currency,
            review_reasons=res.review_reasons,
            flags=res.flags,
        )
        own_sale = _issued_by_company(res, own)
        if own_sale is not None:  # never created as a purchase, in a dry run as in --apply
            base.status = "review"
            base.review_reasons = [own_sale, *res.review_reasons]
        if base.status == "review":
            outcomes.append(base)
            continue

        parsed = res.parsed
        composite = compute_composite_hash(
            parsed["supplier_or_customer"],
            parsed["document_number"] or file_id,
            parsed["document_date"],
        )
        if composite in existing or composite in seen_composites:
            base.status = "duplicate"
            base.review_reasons = [
                f"already in {display_name()}"
                if composite in existing
                else "repeat within this run"
            ]
            outcomes.append(base)
            continue
        seen_composites.add(composite)
        to_company = own_entity is not None and (
            _names_the_company(res.buyer_ids, res.buyer_name, own) is not None
        )
        base.addressed_to_company = to_company

        if dry_run:
            entity_name, will_create = _resolve_entity_readonly(
                parsed["supplier_or_customer"],
                parsed["supplier_vat"],
                alias_map,
                vat_map,
            )
            base.status = "planned"
            base.entity_name = entity_name
            base.entity_created = will_create
            outcomes.append(base)
            continue

        try:
            result = create_document_from_parsed(
                conn_factory,
                file_id,
                parsed,
                filename,
                use_llm_fallback=use_llm_entity_match,
                addressee_entity_id=own_entity if to_company else None,
            )
        except (ParseAndCreateError, Exception) as exc:  # noqa: BLE001
            base.status = "error"
            base.error = str(exc)
            outcomes.append(base)
            continue

        base.status = "created"
        base.entity_name = result["entity_name"]
        base.entity_created = result["entity_created"]
        base.duplicate_of = result.get("duplicate_of")
        outcomes.append(base)

    return UblBatchResult(dry_run=dry_run, outcomes=outcomes)
