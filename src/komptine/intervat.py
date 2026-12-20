"""The Intervat XML files of a company whose VAT returns komptine prepares.

komptine never files anything: it writes the file the human uploads in Intervat (MyMinfin).
Every file is validated against the official SPF Finances schemas vendored in
``schemas/intervat`` (see its ``SOURCES.md``) before it is handed out — offline, nothing
is fetched. Rendering is deterministic (no timestamp): the same books give the same
bytes, and each return file handed out is stored once by its SHA-256 with what it
declares (``vat_filing.export_return``), so the filing is recorded from the very file
uploaded, never from a re-render.
"""

from __future__ import annotations

import datetime
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from pathlib import Path

from komptine.branding import display_name, name_slug
from komptine.db import Connection
from komptine.exceptions import ValidationError

SCHEMAS_DIR = Path(__file__).parent / "schemas" / "intervat"
VAT_SCHEMA = "NewTVA-in_v0_9.xsd"
LISTING_SCHEMA = "NewLK-in_v0_9.xsd"
INTRA_SCHEMA = "NewICO-in_v0_9.xsd"

VAT_NS = "http://www.minfin.fgov.be/VATConsignment"
LISTING_NS = "http://www.minfin.fgov.be/ClientListingConsignment"
INTRA_NS = "http://www.minfin.fgov.be/IntraConsignment"
COMMON_NS = "http://www.minfin.fgov.be/InputCommon"

_ZERO = Decimal("0")
_PHONE = re.compile(r"(\+)?[0-9 \-]{0,20}")
_EMAIL = re.compile(r"[^@]+@[^.]+\..+")


@cache
def _schema(name: str):
    import xmlschema

    return xmlschema.XMLSchema(str((SCHEMAS_DIR / name).resolve()), allow="sandbox")


def validate(xml: bytes, schema: str) -> None:
    """Raise ``ValidationError`` unless ``xml`` is valid against the official ``schema``."""
    import xmlschema

    # The file itself may reach nothing: no schema location, no entity, no include.
    instance = xmlschema.XMLResource(xml.decode("utf-8"), allow="none")
    errors = list(_schema(schema).iter_errors(instance))
    if errors:
        details = "; ".join(f"{e.path}: {e.reason}" for e in errors[:5])
        raise ValidationError(f"the file does not match the Intervat schema {schema}: {details}")


def _q(namespace: str, tag: str) -> str:
    return f"{{{namespace}}}{tag}"


def _serialise(root: ET.Element, prefix: str, namespace: str) -> bytes:
    ET.register_namespace("", COMMON_NS)
    ET.register_namespace(prefix, namespace)  # ElementTree reserves ns0, ns1, …
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


@dataclass(frozen=True)
class Declarant:
    """The company as the Intervat files name it (``company_info``)."""

    vat_digits: str
    name: str | None
    street: str | None
    postcode: str | None
    city: str | None
    country: str | None
    email: str | None
    phone: str | None


def declarant(conn: Connection) -> Declarant:
    """The declarant from the company settings; its Belgian VAT number is required."""
    from komptine.company import load_company
    from komptine.vat_listings import belgian_vat_number

    settings = load_company(conn)
    number = belgian_vat_number(settings["vat_number"])
    if number is None:
        raise ValidationError(
            "the company's Belgian VAT number is missing or fails its check:"
            " `komptine company set --vat-number BE0…`"
        )
    email = settings["contact_email"]
    phone = settings["contact_phone"]
    country = (settings["address_country"] or "").upper() or None
    return Declarant(
        vat_digits=number[2:],
        name=(settings["name"] or "")[:200] or None,
        street=(settings["address_street"] or "")[:200] or None,
        postcode=(settings["address_postal"] or "")[:15] or None,
        city=(settings["address_city"] or "")[:184] or None,
        country=country if country and re.fullmatch(r"[A-Z]{2}", country) else None,
        email=email if email and _EMAIL.fullmatch(email) else None,
        phone=phone if phone and _PHONE.fullmatch(phone) else None,
    )


def _declarant_element(parent: ET.Element, namespace: str, who: Declarant) -> None:
    element = ET.SubElement(parent, _q(namespace, "Declarant"))
    ET.SubElement(element, _q(COMMON_NS, "VATNumber")).text = who.vat_digits
    for tag, value in (
        ("Name", who.name),
        ("Street", who.street),
        ("PostCode", who.postcode),
        ("City", who.city),
        ("CountryCode", who.country),
        ("EmailAddress", who.email),
        ("Phone", who.phone),
    ):
        if value:
            ET.SubElement(element, _q(COMMON_NS, tag)).text = value


@dataclass(frozen=True)
class RenderInfo:
    """The choices a rendered return carries, recorded with the filing."""

    balance_grid: str
    restitution: bool
    client_listing_nihil: bool
    #: Q4: who said whether the client listing is nil — "komptine" (its listing decided) or
    #: "human" (komptine held part of the year); None in the other quarters.
    client_listing_nihil_by: str | None


def _client_listing_nihil(conn: Connection, year: int, answer: bool | None) -> tuple[bool, str]:
    """Whether the last return of ``year`` ticks « client listing nil », and who said so.

    Never a guess. Nil only when the listing has nobody to list and no blocker in the
    sales komptine holds: a blocker (a number failing its check, several numbers, a
    co-contractor sale without one) could hide a customer, so it blocks the export. When
    komptine's returns cover the year from a later quarter only, komptine holds part of the
    year's sales and cannot know: the human's ``answer`` is required. An answer that
    contradicts komptine's listing is refused.
    """
    from komptine.vat_filing import filing_mode
    from komptine.vat_listings import client_listing

    listing = client_listing(conn, year)
    found = listing.content_blockers
    if found:
        raise ValidationError(
            f"the {year} client listing has {len(found)} blocker(s): the last return"
            " of the year says whether the listing is nil — resolve them first"
            f" (`komptine vat client-listing --year {year}`)"
        )
    if listing.clients:
        if answer is True:
            raise ValidationError(
                f"{display_name()} lists {len(listing.clients)} client(s) for {year}: the listing"
                " is not nil"
            )
        return False, "komptine"
    if listing.before_komptine is not None:
        if answer is None:
            raise ValidationError(
                f"{display_name()} holds the {year} sales from {filing_mode(conn).start_label}"
                " only: say"
                f" whether the {year} client listing is nil, counting the sales before"
                " (--client-listing-nihil yes|no)"
            )
        return answer, "human"
    if answer is False:
        raise ValidationError(
            f"{display_name()} holds every {year} sale and finds nobody to list: the listing is nil"
            " (a sale"
            " missing from the books is entered first)"
        )
    return True, "komptine"


#: The schema's DeclarantReference_Type: a token of 14 characters at most.
_DECLARANT_REFERENCE_MAX = 14


def _declarant_reference(period: str) -> str:
    """The file's own reference: the display name's slug and the period (``komptine2026Q3``),
    the slug cut so that the whole fits the schema's 14 characters."""
    return name_slug()[: _DECLARANT_REFERENCE_MAX - len(period)] + period


def render_vat_return(
    conn: Connection, prepared, *, refund: bool | None, client_listing_nihil: bool | None
) -> tuple[bytes, RenderInfo]:
    """The periodic return as the Intervat XML, validated against the official schema.

    ``prepared`` is a :class:`komptine.vat_filing.PreparedReturn` without blockers. A
    balance in favour of the company (72) needs the human's choice: ``refund`` True asks
    for it, False leaves it on the provision account. The last return of the year says
    whether the client listing is nil (:func:`_client_listing_nihil`); when komptine cannot
    know, ``client_listing_nihil`` is the human's answer. Neither is ever guessed.
    """
    if prepared.blockers:
        raise ValidationError(
            f"{prepared.year}-Q{prepared.quarter} has blockers: resolve them before exporting"
        )
    grids = prepared.grids
    balance_grid = "72" if grids["72"] > _ZERO else "71"
    if balance_grid == "72" and refund is None:
        raise ValidationError(
            f"the return ends with {grids['72']} in favour of the company (72): say whether to"
            " ask for its refund (--refund yes) or leave it on the provision account (--refund no)"
        )
    restitution = balance_grid == "72" and bool(refund)
    nihil, nihil_by = False, None
    if prepared.quarter == 4:
        nihil, nihil_by = _client_listing_nihil(conn, prepared.year, client_listing_nihil)
    elif client_listing_nihil is not None:
        raise ValidationError(
            "only the last return of the year (Q4) says whether the client listing is nil"
        )
    who = declarant(conn)

    root = ET.Element(_q(VAT_NS, "VATConsignment"), {"VATDeclarationsNbr": "1"})
    declaration = ET.SubElement(
        root,
        _q(VAT_NS, "VATDeclaration"),
        {
            "SequenceNumber": "1",
            "DeclarantReference": _declarant_reference(f"{prepared.year}Q{prepared.quarter}"),
        },
    )
    _declarant_element(declaration, VAT_NS, who)
    period = ET.SubElement(declaration, _q(VAT_NS, "Period"))
    ET.SubElement(period, _q(VAT_NS, "Quarter")).text = str(prepared.quarter)
    ET.SubElement(period, _q(VAT_NS, "Year")).text = str(prepared.year)
    data = ET.SubElement(declaration, _q(VAT_NS, "Data"))
    for grid, amount in sorted(grids.items(), key=lambda item: int(item[0])):
        if grid in ("71", "72"):
            continue
        if amount < _ZERO:
            raise ValidationError(f"grid {grid} is negative ({amount}): no return can carry it")
        if amount:
            ET.SubElement(
                data, _q(VAT_NS, "Amount"), {"GridNumber": str(int(grid))}
            ).text = f"{amount:.2f}"
    ET.SubElement(
        data, _q(VAT_NS, "Amount"), {"GridNumber": balance_grid}
    ).text = f"{grids[balance_grid]:.2f}"
    ET.SubElement(declaration, _q(VAT_NS, "ClientListingNihil")).text = "YES" if nihil else "NO"
    ET.SubElement(declaration, _q(VAT_NS, "Ask"), {"Restitution": "YES" if restitution else "NO"})
    xml = _serialise(root, "vat", VAT_NS)
    validate(xml, VAT_SCHEMA)
    return xml, RenderInfo(
        balance_grid=balance_grid,
        restitution=restitution,
        client_listing_nihil=nihil,
        client_listing_nihil_by=nihil_by,
    )


def render_client_listing(conn: Connection, listing, *, today: datetime.date) -> bytes:
    """The annual client listing as the Intervat XML, validated against the official schema.

    ``listing`` is a :class:`komptine.vat_listings.ClientListing` without blockers, of a
    year that is over on ``today``: komptine never hands out a listing it knows incomplete
    (``vat_listings.LISTING_INCOMPLETE`` is a blocker). With nobody to list no listing
    is filed: the last return of the year says so instead — unless that return was filed
    saying a listing follows (« client listing nil »: NO) by komptine's own listing, and
    then the listing is the empty one.
    """
    from komptine.vat_listings import first_day_after, listing_number_digits, period_over

    if not period_over(listing.year, 4, today):
        raise ValidationError(
            f"{listing.year} is not over: its client listing can be exported from"
            f" {first_day_after(listing.year, 4)}"
        )
    if listing.blockers:
        raise ValidationError(
            f"the {listing.year} client listing has blockers: resolve them before exporting"
        )
    if not listing.file_due:
        raise ValidationError(
            f"nobody to list for {listing.year}: no listing is filed, the last return of the"
            " year ticks « client listing nil »"
        )
    who = declarant(conn)
    root = ET.Element(_q(LISTING_NS, "ClientListingConsignment"), {"ClientListingsNbr": "1"})
    body = ET.SubElement(
        root,
        _q(LISTING_NS, "ClientListing"),
        {
            "SequenceNumber": "1",
            "ClientsNbr": str(len(listing.clients)),
            "DeclarantReference": _declarant_reference(str(listing.year)),
            "TurnOverSum": f"{listing.turnover:.2f}",
            "VATAmountSum": f"{listing.vat:.2f}",
        },
    )
    _declarant_element(body, LISTING_NS, who)
    ET.SubElement(body, _q(LISTING_NS, "Period")).text = str(listing.year)
    for n, client in enumerate(listing.clients, 1):
        element = ET.SubElement(body, _q(LISTING_NS, "Client"), {"SequenceNumber": str(n)})
        ET.SubElement(
            element, _q(LISTING_NS, "CompanyVATNumber"), {"issuedBy": "BE"}
        ).text = listing_number_digits(client.vat_number)
        ET.SubElement(element, _q(LISTING_NS, "TurnOver")).text = f"{client.turnover:.2f}"
        ET.SubElement(element, _q(LISTING_NS, "VATAmount")).text = f"{client.vat:.2f}"
    xml = _serialise(root, "lk", LISTING_NS)
    validate(xml, LISTING_SCHEMA)
    return xml


def render_intra_listing(conn: Connection, listing, *, today: datetime.date) -> bytes:
    """The quarter's intra-Community listing as the Intervat XML, validated.

    ``listing`` is a :class:`komptine.vat_listings.IntraListing` without blockers, of a
    quarter that is over on ``today``. Without an intra-Community supply no listing is
    filed; a customer whose supplies and credit notes cancel out is listed at 0.00.
    """
    from komptine.vat_listings import first_day_after, period_over

    period_label = f"{listing.year}-Q{listing.quarter}"
    if not period_over(listing.year, listing.quarter, today):
        raise ValidationError(
            f"{period_label} is not over: its intra-Community listing can be exported from"
            f" {first_day_after(listing.year, listing.quarter)}"
        )
    if listing.blockers:
        raise ValidationError(
            f"the {period_label} intra-Community listing has blockers: resolve them first"
        )
    if not listing.clients:
        raise ValidationError(f"no intra-Community supply in {period_label}: no listing is filed")
    who = declarant(conn)
    root = ET.Element(_q(INTRA_NS, "IntraConsignment"), {"IntraListingsNbr": "1"})
    body = ET.SubElement(
        root,
        _q(INTRA_NS, "IntraListing"),
        {
            "SequenceNumber": "1",
            "ClientsNbr": str(len(listing.clients)),
            "DeclarantReference": _declarant_reference(f"{listing.year}Q{listing.quarter}"),
            "AmountSum": f"{listing.amount:.2f}",
        },
    )
    _declarant_element(body, INTRA_NS, who)
    period = ET.SubElement(body, _q(INTRA_NS, "Period"))
    ET.SubElement(period, _q(INTRA_NS, "Quarter")).text = str(listing.quarter)
    ET.SubElement(period, _q(INTRA_NS, "Year")).text = str(listing.year)
    for n, client in enumerate(listing.clients, 1):
        element = ET.SubElement(body, _q(INTRA_NS, "IntraClient"), {"SequenceNumber": str(n)})
        ET.SubElement(
            element, _q(INTRA_NS, "CompanyVATNumber"), {"issuedBy": client.country}
        ).text = client.vat_number
        ET.SubElement(element, _q(INTRA_NS, "Code")).text = client.code
        ET.SubElement(element, _q(INTRA_NS, "Amount")).text = f"{client.amount:.2f}"
    xml = _serialise(root, "ico", INTRA_NS)
    validate(xml, INTRA_SCHEMA)
    return xml
