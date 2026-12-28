"""The VAT listings of a company whose returns komptine prepares (``komptine.vat_filing``).

* The **annual listing of Belgian VAT-registered customers** (listing clients /
  klantenlisting): every customer with a Belgian VAT number invoiced more than €250
  excluding VAT in the year, credit notes on those operations netted, due by 31 March.
  When nobody is listed, the last return of the year ticks « client listing nil » instead.
* The **intra-Community listing** of a quarter (relevé intracommunautaire / opgave van de
  intracommunautaire handelingen): per customer identified for VAT in another member
  state, the goods (code L, grid 46) and the services (code S, grid 44) supplied, credit
  notes (48) netted, due with the return. Monthly once the goods exceed €50,000 in a
  quarter: komptine does not prepare monthly listings, and says so.

Built from the same documents and placement as the return, so the listings and the
returns cannot disagree. A listing's file is written once its period is over.

The member state of a customer's VAT number is the number's own prefix, else the country
recorded with the same number on a customer (``entity_vat_numbers.country_code``) — never
the document's ``supplier_country_code``, which is the customer's address: every import
path stores ``documents.supplier_vat`` without its prefix (``VatNumber.canonical``).
"""

from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal

from komptine.branding import display_name
from komptine.db import Connection
from komptine.i18n import M_
from komptine.utils import VatNumber
from komptine.vat import _quarter_dates
from komptine.vat_filing import (
    SALE_TYPES,
    ZERO_RATE_SALE_GRIDS,
    Issue,
    _declared,
    _documents,
    _eur_rate,
    _intra_homes,
    _quarter_label,
    _quarter_of,
    due_date,
    filing_mode,
    filing_of,
    nihil_answered_by,
)

#: Customers invoiced more than this (excluding VAT) in the year are listed.
CLIENT_LISTING_THRESHOLD = Decimal("250")
#: Base grids of the operations the client listing counts (Belgian taxable supplies,
#: co-contracting and the special regimes); credit notes on them are in 49.
_LISTED_SALE_GRIDS = ("00", "01", "02", "03", "45")
#: Intra-Community supplies of goods above this in a quarter, or in one of the four
#: quarters before it, make the intra-Community listing monthly.
INTRA_MONTHLY_THRESHOLD = Decimal("50000")
#: The intra-Community listing's code for each sale grid: L goods, S services.
_INTRA_CODES = {"46": "L", "44": "S"}
#: The return's grids the intra-Community listing is made of.
_INTRA_GRIDS = ("44", "46", "48")
#: The other member states' VAT number formats (VIES), without the country prefix. XI is
#: Northern Ireland, for goods only. Formats only: no check digit is verified.
_EU_VAT_FORMATS = {
    "AT": r"U\d{8}",
    "BG": r"\d{9,10}",
    "CY": r"\d{8}[A-Z]",
    "CZ": r"\d{8,10}",
    "DE": r"\d{9}",
    "DK": r"\d{8}",
    "EE": r"\d{9}",
    "EL": r"\d{9}",
    "ES": r"[A-Z0-9]\d{7}[A-Z0-9]",
    "FI": r"\d{8}",
    "FR": r"[A-HJ-NP-Z0-9]{2}\d{9}",
    "HR": r"\d{11}",
    "HU": r"\d{8}",
    "IE": r"\d{7}[A-W][A-IW]?|\d[A-Z+*]\d{5}[A-W]",
    "IT": r"\d{11}",
    "LT": r"\d{9}|\d{12}",
    "LU": r"\d{8}",
    "LV": r"\d{11}",
    "MT": r"\d{8}",
    "NL": r"\d{9}B\d{2}",
    "PL": r"\d{10}",
    "PT": r"\d{9}",
    "RO": r"[1-9]\d{1,9}",
    "SE": r"\d{10}01",
    "SI": r"\d{8}",
    "SK": r"\d{10}",
    "XI": r"\d{9}|\d{12}|GD\d{3}|HA\d{3}",
}
#: ISO country codes whose VAT prefix differs.
_VAT_PREFIX = {"GR": "EL"}
_ZERO = Decimal("0")


def period_over(year: int, quarter: int, today: datetime.date) -> bool:
    """True once the quarter's last day has passed: its listing can be written."""
    return _quarter_dates(year, quarter)[1] < today.isoformat()


def first_day_after(year: int, quarter: int) -> str:
    """The day after the quarter's last: the first day its listing can be written."""
    last = datetime.date.fromisoformat(_quarter_dates(year, quarter)[1])
    return (last + datetime.timedelta(days=1)).isoformat()


def belgian_vat_number(raw: str | None, issued_by: str | None = None) -> str | None:
    """``BE`` + 10 digits when ``raw`` is a Belgian VAT number with a valid check, else None.

    ``issued_by`` is the state recorded with the number when ``raw`` has no prefix (see
    the module's docstring); a number of no known state is Belgian if it passes the check.
    """
    if not raw:
        return None
    number = VatNumber(raw)
    prefix = number.country or (issued_by or "").upper() or None
    digits = number.digits_only
    if prefix not in (None, "BE") or not digits.isdigit():
        return None
    if len(digits) == 9:
        digits = "0" + digits
    if len(digits) != 10 or digits[0] not in "01":
        return None
    if 97 - int(digits[:8]) % 97 != int(digits[8:]):
        return None
    return "BE" + digits


def eu_vat_number(raw: str | None, issued_by: str | None = None) -> tuple[str, str] | None:
    """(member state, number without its prefix) for another member state's VAT number.

    The state is the number's own prefix, else ``issued_by``: the country recorded with
    the number itself, never a document's address. None when the number is Belgian,
    outside the EU, of no known state, or not in its state's format.
    """
    if not raw:
        return None
    number = VatNumber(raw)
    prefix = number.country or (issued_by or "").upper() or None
    prefix = _VAT_PREFIX.get(prefix, prefix)
    pattern = _EU_VAT_FORMATS.get(prefix or "")
    if pattern is None:
        return None
    body = number.digits_only if number.country else number.normalized
    if not re.fullmatch(pattern, body):
        return None
    return prefix, body


@dataclass
class ListedClient:
    vat_number: str
    turnover: Decimal = _ZERO
    vat: Decimal = _ZERO
    documents: list[str] = field(default_factory=list)


#: The blocker of a listing komptine knows to be incomplete: the year's sales before komptine's
#: first quarter are not in komptine. It stops the listing's file, never the Q4 return, whose
#: « client listing nil » answer is then the human's (see ``ClientListing.content_blockers``).
LISTING_INCOMPLETE = "client_listing_incomplete"


@dataclass
class ClientListing:
    """The year's listing: the clients above the threshold, and what could not be listed."""

    year: int
    clients: list[ListedClient]
    blockers: list[Issue]
    warnings: list[Issue]
    due_date: str
    #: What the filed Q4 return answered to « client listing nil »; None until it is filed.
    filed_nihil: bool | None
    #: The days of the year whose sales komptine's returns do not cover (first, last), when
    #: the mode started after the year's first quarter and the company existed before it
    #: (:func:`sales_before_komptine`).
    before_komptine: tuple[str, str] | None

    @property
    def turnover(self) -> Decimal:
        return sum((c.turnover for c in self.clients), _ZERO)

    @property
    def vat(self) -> Decimal:
        return sum((c.vat for c in self.clients), _ZERO)

    @property
    def file_due(self) -> bool:
        """A listing is to be filed: customers to list, or Q4 was filed saying one follows."""
        return bool(self.clients) or self.filed_nihil is False

    @property
    def content_blockers(self) -> list[Issue]:
        """The blockers in the sales komptine holds: they could hide a customer.

        The last return of the year never says « nil » over them. Not the sales komptine
        does not hold (:data:`LISTING_INCOMPLETE`): for those, the human answers.
        """
        return [b for b in self.blockers if b.code != LISTING_INCOMPLETE]


def sales_before_komptine(conn: Connection, year: int) -> tuple[str, str] | None:
    """The days of ``year`` whose sales komptine's returns do not cover: (first, last).

    From 1 January — or the company's constitution date when it is recorded and later —
    to the day before the mode's first quarter. None when komptine's returns cover the whole
    year: the mode started in the year's first quarter or before, or the company was
    constituted on or after the first day of komptine's first quarter. None too without the
    mode (no listing is komptine's then).
    """
    from komptine.biztax import load_constitution_date

    mode = filing_mode(conn)
    if mode is None or mode.start <= (year, 1):
        return None
    if mode.start > (year, 4):
        last = f"{year}-12-31"
    else:
        begins = datetime.date.fromisoformat(_quarter_dates(*mode.start)[0])
        last = (begins - datetime.timedelta(days=1)).isoformat()
    first = f"{year}-01-01"
    constituted = load_constitution_date(conn)
    if constituted is not None and constituted > first:
        if constituted > last:
            return None  # the company did not exist before komptine's first quarter
        first = constituted
    return first, last


def _sales_held(conn: Connection, first: str, last: str) -> bool:
    """Whether komptine holds any sale of the company dated from ``first`` to ``last``."""
    row = conn.execute(
        "SELECT 1 FROM documents d WHERE d.document_type IN (?, ?)"
        " AND d.document_date >= ? AND d.document_date <= ?"
        " AND d.is_void = 0 AND d.not_invoice_or_assimilated = 0"
        " AND d.addressee_entity_id = (SELECT CAST(value AS INTEGER) FROM company_info"
        " WHERE key = 'own_entity_id') LIMIT 1",
        (*SALE_TYPES, first, last),
    ).fetchone()
    return row is not None


def _incompleteness(
    conn: Connection,
    year: int,
    before: tuple[str, str],
    listed: list[ListedClient],
    filed_nihil: bool | None,
) -> Issue | None:
    """Why komptine knows the year's listing to be incomplete, or None.

    komptine never hands out a listing it knows to be incomplete. Its returns cover the year
    from its first quarter only (``before`` is the rest). When it holds no sale of those
    days, any listing to file would miss their customers. When it holds some, komptine counts
    them; but when the Q4 return said a listing follows and komptine lists nobody, that
    answer was the human's (komptine asked: its listing was empty) — made of sales komptine
    does not hold. Only when komptine gave that NO itself (it listed a customer then, and a
    document changed since) is the listing to file the empty one.
    """
    start = filing_mode(conn).start_label
    first, last = before
    file_due = bool(listed) or filed_nihil is False
    announced = filed_nihil is False and not listed
    by = nihil_answered_by(conn, year) if announced else None
    answer = M_(
        "The {year}-Q4 return said a listing follows (« client listing nil »: NO) and"
        " {product}'s"
        " own sales list nobody",
        year=year,
        product=display_name(),
    )
    if file_due and not _sales_held(conn, first, last):
        message = M_(
            "{product} prepares the VAT returns from {start} and holds no sale of {first}"
            " to"
            " {last}: the {year} listing would miss their customers. Enter those sales in"
            " {product} (the returns filed for them stay as filed), or make the {year}"
            " listing"
            " outside {product}",
            product=display_name(),
            start=start,
            first=first,
            last=last,
            year=year,
        )
        if first == f"{year}-01-01":
            message = M_(
                "{message} (if the company was constituted after {first}, record its constitution"
                " date: {command})",
                message=message,
                first=first,
                command="`komptine biztax set-constitution-date YYYY-MM-DD --basis …"
                " --username <you>`",
            )
        if announced and by == "human":
            message = M_(
                "{message}. {answer}: the listing announced is made of those sales only",
                message=message,
                answer=answer,
            )
        return Issue(LISTING_INCOMPLETE, message)
    if announced and by != "komptine":
        why = (
            M_(
                "that answer came from sales {product} does not hold, before {start}",
                product=display_name(),
                start=start,
            )
            if by == "human"
            else M_(
                "{product} cannot tell whether that answer came from sales before"
                " {start} or from a document changed since",
                product=display_name(),
                start=start,
            )
        )
        return Issue(
            LISTING_INCOMPLETE,
            M_(
                "{answer}: {why}. Enter the missing sales of {first} to {last}, or make the"
                " {year} listing outside {product}",
                answer=answer,
                why=why,
                first=first,
                last=last,
                year=year,
                product=display_name(),
            ),
        )
    return None


@dataclass(frozen=True)
class _Customer:
    """A document's customer as the listings see it."""

    #: ``documents.supplier_vat`` (the other party's number), stored without its prefix.
    number: str | None
    #: The state that issued it: its own prefix, else the country recorded with it.
    state: str | None
    entity_id: int | None


def _customers(conn: Connection, document_ids: list[str]) -> dict[str, _Customer]:
    """For each document: its customer's VAT number, the state that issued it, its entity."""
    if not document_ids:
        return {}
    marks = ",".join("?" * len(document_ids))
    rows = conn.execute(
        f"SELECT id, supplier_vat, entity_id FROM documents WHERE id IN ({marks})",
        document_ids,
    ).fetchall()
    numbers = {r["id"]: VatNumber.parse(r["supplier_vat"]) for r in rows}
    recorded = _recorded_states(
        conn, [n.core for n in numbers.values() if n is not None and not n.country]
    )
    result = {}
    for r in rows:
        number = numbers[r["id"]]
        state = None
        if number is not None:
            state = number.country or recorded.get(number.core)
        result[r["id"]] = _Customer(
            number=None if number is None else r["supplier_vat"],
            state=state,
            entity_id=r["entity_id"],
        )
    return result


def _recorded_states(conn: Connection, cores: list[str]) -> dict[str, str]:
    """The country recorded with each number on a customer (``entity_vat_numbers``)."""
    cores = sorted(set(cores))
    if not cores:
        return {}
    marks = ",".join("?" * len(cores))
    return {
        r["vat_number"]: r["country_code"].strip().upper()
        for r in conn.execute(
            "SELECT vat_number, country_code FROM entity_vat_numbers"
            f" WHERE vat_number IN ({marks}) AND TRIM(COALESCE(country_code, '')) != ''",
            cores,
        )
    }


def _entity_rows(conn: Connection, entity_id: int | None) -> list:
    """The customer's own VAT numbers and the country recorded with each."""
    if entity_id is None:
        return []
    return conn.execute(
        "SELECT vat_number, country_code FROM entity_vat_numbers WHERE entity_id = ?",
        (entity_id,),
    ).fetchall()


def _entity_numbers(conn: Connection, entity_id: int | None, parse) -> list:
    """The entity's VAT numbers that ``parse`` accepts, without repetition."""
    found = set()
    for r in _entity_rows(conn, entity_id):
        number = parse(r["vat_number"], r["country_code"])
        if number:
            found.add(number)
    return sorted(found)


def _sales(docs) -> tuple[list[str], set[str]]:
    """(the counted sale documents in date order, every sale document of the range)."""
    sales = {doc_id for doc_id, kind in docs.selected.items() if kind in SALE_TYPES}
    counted = [d for d in docs.selected if d in sales and d in docs.contributions]
    return counted, sales


def _line_grids(conn: Connection, line_ids: list[int]) -> dict[int, str]:
    """The grid of each document VAT line: a credit note's lines keep their operation's."""
    if not line_ids:
        return {}
    marks = ",".join("?" * len(line_ids))
    return {
        r["id"]: r["vat_grid_code"]
        for r in conn.execute(
            f"SELECT id, vat_grid_code FROM document_vat_lines WHERE id IN ({marks})", line_ids
        )
    }


def client_listing(conn: Connection, year: int) -> ClientListing:
    """The annual client listing of ``year`` (invoice basis, credit notes netted).

    When komptine's returns cover the year from a later quarter only, the listing counts the
    year's sales that are in komptine, and is blocked when komptine knows it incomplete
    (:func:`_incompleteness`): komptine never hands out such a listing.
    """
    docs = _documents(conn, f"{year}-01-01", f"{year}-12-31")
    sale_ids, sales = _sales(docs)
    customers = _customers(conn, sale_ids)
    line_grids = _line_grids(
        conn,
        [c.line_id for d in sale_ids for c in docs.contributions[d] if c.grid in ("49", "64")],
    )
    blockers = [b for b in docs.blockers if b.document_id is None or b.document_id in sales]
    warnings: list[Issue] = []
    clients: dict[str, ListedClient] = {}
    for doc_id in sale_ids:
        turnover = _ZERO
        vat = _ZERO
        for c in docs.contributions[doc_id]:
            if c.grid in _LISTED_SALE_GRIDS:
                turnover += c.amount
            elif c.grid == "54":
                vat += c.amount
            elif c.grid in ("49", "64") and line_grids[c.line_id] in _LISTED_SALE_GRIDS:
                # A credit note on an operation the listing counts. One on an export or
                # another exempt operation (47) is in 49 too: its operation is not listed.
                if c.grid == "49":
                    turnover -= c.amount
                else:
                    vat -= c.amount
        if not turnover and not vat:
            continue  # exports, intra-Community supplies: not in this listing
        customer = customers[doc_id]
        number = belgian_vat_number(customer.number, customer.state)
        if number is None and customer.number and customer.state in (None, "BE"):
            problem = M_(
                "the customer's VAT number {number} fails its check: correct it",
                number=repr(customer.number),
            )
            if customer.state is None:
                problem = M_(
                    "the customer's VAT number {number} fails the Belgian check and"
                    " no other state is recorded with it: correct it, or record it with its"
                    " country prefix on the customer",
                    number=repr(customer.number),
                )
            blockers.append(Issue("client_vat_number", problem, doc_id))
            continue
        if number is None:
            candidates = _entity_numbers(conn, customer.entity_id, belgian_vat_number)
            if len(candidates) == 1:
                number = candidates[0]
            elif len(candidates) > 1:
                blockers.append(
                    Issue(
                        "client_vat_number",
                        M_(
                            "the customer has several Belgian VAT numbers: put the right one on"
                            " the document"
                        ),
                        doc_id,
                    )
                )
                continue
        if number is None:
            if any(c.grid == "45" for c in docs.contributions[doc_id]):
                blockers.append(
                    Issue(
                        "client_vat_number",
                        M_("a co-contractor sale (45) without the customer's Belgian VAT number"),
                        doc_id,
                    )
                )
            continue  # a private customer: not listed
        client = clients.setdefault(number, ListedClient(vat_number=number))
        client.turnover += turnover
        client.vat += vat
        client.documents.append(doc_id)
    listed = [
        c
        for c in sorted(clients.values(), key=lambda c: c.vat_number)
        if c.turnover > CLIENT_LISTING_THRESHOLD
    ]
    q4 = filing_of(conn, year, 4)
    filed_nihil = None if q4 is None else q4.client_listing_nihil
    before = sales_before_komptine(conn, year)
    incomplete = None
    if before is not None:
        incomplete = _incompleteness(conn, year, before, listed, filed_nihil)
        if incomplete is not None:
            blockers.append(incomplete)
        else:
            warnings.append(
                Issue(
                    "listing_before_start",
                    M_(
                        "{product} prepares the returns from {start}:"
                        " the"
                        " listing counts the sales of {first} to {last} that are in"
                        " {product}, check that they are complete",
                        product=display_name(),
                        start=filing_mode(conn).start_label,
                        first=before[0],
                        last=before[1],
                    ),
                )
            )
    if filed_nihil is True and listed:
        warnings.append(
            Issue(
                "client_listing_nil_yes",
                M_(
                    "the {year}-Q4 return was filed with « client listing nil »: YES, but"
                    " {count} customer(s) are now above €250 (a document added or changed"
                    " since): file this listing all the same, the filed answer cannot change",
                    year=year,
                    count=len(listed),
                ),
            )
        )
    if filed_nihil is False and not listed and incomplete is None:
        warnings.append(
            Issue(
                "client_listing_nil_no",
                M_(
                    "the {year}-Q4 return was filed with « client listing nil »: NO, and nobody is"
                    " to be listed any more (a document changed since): the listing to file is"
                    " the empty one",
                    year=year,
                ),
            )
        )
    return ClientListing(
        year=year,
        clients=listed,
        blockers=blockers,
        warnings=warnings,
        due_date=f"{year + 1}-03-31",
        filed_nihil=filed_nihil,
        before_komptine=before,
    )


def listing_number_digits(number: str) -> str:
    """The 10 digits of ``BE0123456749``, as the Intervat files want them."""
    match = re.fullmatch(r"BE(\d{10})", number)
    if not match:
        raise ValueError(f"not a Belgian VAT number: {number!r}")
    return match.group(1)


@dataclass
class IntraClient:
    """One line of the intra-Community listing: a customer and a kind of supply."""

    country: str
    vat_number: str  # without the country prefix, as the listing wants it
    code: str  # L goods, S services (T, triangular, is not modelled)
    amount: Decimal = _ZERO
    documents: list[str] = field(default_factory=list)


@dataclass
class IntraListing:
    """The quarter's intra-Community listing, and what could not be listed."""

    year: int
    quarter: int
    clients: list[IntraClient]
    blockers: list[Issue]
    warnings: list[Issue]
    due_date: str

    @property
    def amount(self) -> Decimal:
        return sum((c.amount for c in self.clients), _ZERO)


def _quarters_before(year: int, quarter: int, count: int) -> list[tuple[int, int]]:
    result = []
    for _ in range(count):
        year, quarter = (year, quarter - 1) if quarter > 1 else (year - 1, 4)
        result.append((year, quarter))
    return result


def _intra_amounts(docs, doc_id: str, line_grids: dict[int, str]) -> dict[str, Decimal]:
    """What a sale document puts in the listing, per code: credit notes (48) negative."""
    amounts: dict[str, Decimal] = {}
    for c in docs.contributions[doc_id]:
        if c.grid in _INTRA_CODES:
            code, amount = _INTRA_CODES[c.grid], c.amount
        elif c.grid == "48":
            code, amount = _INTRA_CODES[line_grids[c.line_id]], -c.amount
        else:
            continue
        amounts[code] = amounts.get(code, _ZERO) + amount
    return amounts


def _intra_grids(contributions) -> dict[str, Decimal]:
    """What a document puts in 44, 46 and 48, without the empty grids."""
    sums: dict[str, Decimal] = {}
    for c in contributions:
        if c.grid in _INTRA_GRIDS:
            sums[c.grid] = sums.get(c.grid, _ZERO) + c.amount
    return {g: a for g, a in sums.items() if a}


def _grids_text(grids: dict[str, Decimal]) -> str:
    return ", ".join(f"{g} {a}" for g, a in sorted(grids.items())) or M_("nothing")


@dataclass(frozen=True)
class _Blocked:
    """A sale document the listing cannot count, and its blockers."""

    document_type: str
    document_date: str
    currency: str | None
    issues: list[Issue]


def _blocked_sales(conn: Connection, docs, sales: set[str]) -> dict[str, _Blocked]:
    """The range's sale documents that are blocked, by id."""
    issues: dict[str, list[Issue]] = {}
    for b in docs.blockers:
        if b.document_id in sales:
            issues.setdefault(b.document_id, []).append(b)
    if not issues:
        return {}
    marks = ",".join("?" * len(issues))
    return {
        r["id"]: _Blocked(r["document_type"], r["document_date"], r["currency"], issues[r["id"]])
        for r in conn.execute(
            "SELECT id, document_type, document_date, currency FROM documents"
            f" WHERE id IN ({marks})",
            list(issues),
        )
    }


def _possible_goods(conn: Connection, blocked: dict[str, _Blocked]) -> dict[str, Decimal | None]:
    """What each blocked sale could put in the goods of its quarter (``_goods_of``)."""
    if not blocked:
        return {}
    marks = ",".join("?" * len(blocked))
    lines: dict[str, list] = {doc_id: [] for doc_id in blocked}
    for line in conn.execute(
        "SELECT document_id, vat_rate, base_amount, vat_grid_code FROM document_vat_lines"
        f" WHERE document_id IN ({marks})",
        list(blocked),
    ):
        lines[line["document_id"]].append(line)
    return {doc_id: _goods_of(conn, doc, lines[doc_id]) for doc_id, doc in blocked.items()}


def _goods_of(conn: Connection, doc: _Blocked, lines: list) -> Decimal | None:
    """A blocked sale's lines on 46, in EUR — or None when it cannot be told.

    It cannot be told for a document without lines, with a line without a grid or
    negative, with a 0 % line outside the 0 % sale grids (goods on the wrong grid, it may
    be), or in a currency without a usable exchange rate.
    """
    from komptine.vat import NON_VAT_GRIDS

    if not lines:
        return None
    goods = _ZERO
    for line in lines:
        grid = line["vat_grid_code"]
        base = Decimal(str(line["base_amount"]))
        if grid is None or base < _ZERO:
            return None
        if grid == "46":
            goods += base
        elif Decimal(str(line["vat_rate"])) == _ZERO and grid not in (
            *ZERO_RATE_SALE_GRIDS,
            *NON_VAT_GRIDS,
        ):
            return None
    if not goods:
        return _ZERO
    rate, _problem = _eur_rate(conn, doc.currency or "EUR", doc.document_date)
    return None if rate is None else goods * rate


def _monthly_test(
    goods: dict[tuple[int, int], Decimal],
    blocked: dict[str, _Blocked],
    possible: dict[str, Decimal | None],
    window: list[tuple[int, int]],
) -> list[Issue]:
    """The €50,000 test of the monthly listing, over the quarter and the four before it.

    A quarter's goods are above the threshold even with all its blocked credit notes
    counted, or below it even with all its blocked supplies counted; otherwise its
    blocked sales decide it, and they block the listing (the quarter's own already do).
    """
    deciding: dict[tuple[int, int], list[str]] = {}
    for doc_id, doc in blocked.items():
        if possible[doc_id] is None or possible[doc_id]:
            deciding.setdefault(_quarter_of(doc.document_date), []).append(doc_id)
    undecided = []
    for y, q in window:
        counted = goods.get((y, q), _ZERO)
        low = high = counted
        open_low = open_high = False
        for doc_id in deciding.get((y, q), []):
            amount = possible[doc_id]
            credit = blocked[doc_id].document_type != "sale_invoice"
            if amount is None and credit:
                open_low = True
            elif amount is None:
                open_high = True
            elif credit:
                low -= amount
            else:
                high += amount
        if not open_low and low > INTRA_MONTHLY_THRESHOLD:
            return [
                Issue(
                    "intra_monthly",
                    M_(
                        "the intra-Community supplies of goods of {quarter} exceed €50,000"
                        " ({amount}): the listing is monthly from then on, which {product}"
                        " does not prepare",
                        quarter=f"{y}-Q{q}",
                        amount=counted,
                        product=display_name(),
                    ),
                )
            ]
        if open_high or high > INTRA_MONTHLY_THRESHOLD:
            undecided.append((y, q))
    issues = []
    for y, q in undecided:
        if (y, q) == window[0]:
            continue  # the quarter's own blocked sales are its listing's blockers already
        for doc_id in deciding[(y, q)]:
            codes = ", ".join(sorted({i.code for i in blocked[doc_id].issues}))
            issues.append(
                Issue(
                    "intra_monthly_test",
                    M_(
                        "a sale of {quarter} is blocked ({codes}): it may carry intra-Community"
                        " goods, and the goods of {quarter} decide whether the listing is monthly"
                        " (above €50,000 a quarter): resolve it first",
                        quarter=f"{y}-Q{q}",
                        codes=codes,
                    ),
                    doc_id,
                )
            )
    return issues


def _intra_customer(conn: Connection, customer: _Customer) -> tuple[tuple[str, str] | None, str]:
    """The customer's (member state, number) for the intra-Community listing, or why not."""
    if customer.number:
        if customer.state is None:
            if belgian_vat_number(customer.number):
                return None, M_(
                    "no member state is recorded with the customer's VAT number"
                    " {number}, it passes the Belgian check: documents keep a number without its"
                    " prefix and the address does not say which state issued it; record the"
                    " number with its prefix on the customer (e.g. {example})",
                    number=repr(customer.number),
                    example="FR12345678901",
                )
            return None, M_(
                "no member state is recorded with the customer's VAT number"
                " {number}: documents keep a number without its prefix and"
                " the address does not say which state issued it; record the number with its"
                " prefix on the customer (e.g. {example})",
                number=repr(customer.number),
                example="FR12345678901",
            )
        if customer.state == "BE":
            return None, M_("a Belgian customer: an intra-Community supply is to another state")
        found = eu_vat_number(customer.number, customer.state)
        if found is None:
            return None, M_(
                "the customer's VAT number {number} is not in the format of another"
                " member state: correct it on the document",
                number=repr(customer.number),
            )
        return found, ""
    # No number on the document: the customer's only number of another member state.
    rows = _entity_rows(conn, customer.entity_id)
    found_all = sorted({eu_vat_number(r["vat_number"], r["country_code"]) for r in rows} - {None})
    if len(found_all) == 1:
        return found_all[0], ""
    if found_all:
        return None, M_(
            "the customer has several VAT numbers of other member states: put the right one on"
            " the document"
        )
    if any(not VatNumber(r["vat_number"]).country and not r["country_code"] for r in rows):
        return None, M_(
            "no member state is recorded with the customer's VAT number: record the number"
            " with its prefix on the customer (e.g. {example})",
            example="FR12345678901",
        )
    if any(belgian_vat_number(r["vat_number"], r["country_code"]) for r in rows):
        return None, M_("a Belgian customer: an intra-Community supply is to another state")
    return None, M_("the customer's VAT number is missing: put it on the document")


def _moved_out(conn: Connection, document_ids: list[str], start: str, end: str) -> dict[str, str]:
    """Of these documents, those still live but dated outside ``start``–``end``: their date."""
    if not document_ids:
        return {}
    marks = ",".join("?" * len(document_ids))
    return {
        r["id"]: r["document_date"]
        for r in conn.execute(
            "SELECT id, document_date FROM documents WHERE id IN"
            f" ({marks}) AND is_void = 0 AND not_invoice_or_assimilated = 0",
            document_ids,
        )
        if not start <= r["document_date"] <= end
    }


def _filed_listing_changes(
    conn: Connection,
    filing_id: int,
    start: str,
    end: str,
    now: dict[str, dict[str, Decimal]],
    blocked: set[str],
) -> list[Issue]:
    """The documents whose 44/46/48 differ from what the quarter's filed return placed.

    The listing was filed with that return, from the same documents. Each document the
    return placed in 44, 46 or 48 is followed by its id: changed, voided, or now dated in
    another quarter (where it is not listed again), the filed listing needs a correction
    in Intervat; so does a document of the quarter added since (a late one).
    """
    declared: dict[str, dict[str, Decimal]] = {}
    for r in conn.execute(
        "SELECT source_id, grid, amount FROM vat_filing_lines WHERE filing_id = ?"
        " AND kind = 'placed' AND source = 'document' AND grid IN ('44', '46', '48')",
        (filing_id,),
    ):
        per_doc = declared.setdefault(r["source_id"], {})
        per_doc[r["grid"]] = per_doc.get(r["grid"], _ZERO) + Decimal(r["amount"])
    moved = _moved_out(conn, [d for d in declared if d not in now and d not in blocked], start, end)
    issues = []
    for doc_id in sorted(set(declared) | set(now)):
        if doc_id in blocked:
            continue  # its blocker says why: nothing is compared blindly
        before = {g: a for g, a in declared.get(doc_id, {}).items() if a}
        if doc_id in moved:
            issues.append(
                Issue(
                    "intra_listing_correction",
                    M_(
                        "the return filed for this quarter declared {before} for this"
                        " document, now dated {date}: it is not listed again there; the"
                        " listing filed with that return needs a correction in Intervat (a"
                        " correcting period), if it is not made yet; {product} does not prepare"
                        " corrections",
                        before=_grids_text(before),
                        date=moved[doc_id],
                        product=display_name(),
                    ),
                    doc_id,
                )
            )
            continue
        after = now.get(doc_id, {})
        if before != after:
            issues.append(
                Issue(
                    "intra_listing_correction",
                    M_(
                        "the return filed for this quarter declared {before} for this"
                        " document, it now gives {after}: the listing filed with that"
                        " return needs a correction in Intervat (a correcting period), if it is not"
                        " made yet; {product} does not prepare corrections",
                        before=_grids_text(before),
                        after=_grids_text(after),
                        product=display_name(),
                    ),
                    doc_id,
                )
            )
    return issues


def intra_listing(conn: Connection, year: int, quarter: int) -> IntraListing:
    """The intra-Community listing of ``year``-Q``quarter`` (invoice basis, notes netted)."""
    start, end = _quarter_dates(year, quarter)
    window = [(year, quarter), *_quarters_before(year, quarter, 4)]
    docs = _documents(conn, _quarter_dates(*window[-1])[0], end)  # the monthly test
    sale_ids, sales = _sales(docs)
    line_grids = _line_grids(
        conn,
        [c.line_id for d in sale_ids for c in docs.contributions[d] if c.grid == "48"],
    )
    in_quarter = [d for d in sale_ids if docs.dates[d] >= start]
    filed = filing_of(conn, year, quarter)
    warnings: list[Issue] = []
    # A supply is in the listing of the return that declared it, followed by its id: one
    # re-dated into this quarter after another return declared it is not listed again.
    homes = _intra_homes(conn)
    if filed is None:
        earlier, _ = _declared(conn, (year, quarter))
        again = [d for d in in_quarter if d in earlier]
        for doc_id in again:
            if _intra_grids(docs.contributions[doc_id]):
                home = homes.get(doc_id)
                if home:
                    message = M_(
                        "declared by the {home} return and listing, now dated"
                        " {date}: not listed again here; correct the listing"
                        " that holds it in Intervat (a correcting period), if it is not made"
                        " yet; {product} does not prepare corrections",
                        home=_quarter_label(home),
                        date=docs.dates[doc_id],
                        product=display_name(),
                    )
                else:
                    message = M_(
                        "declared by an earlier return and listing, now dated"
                        " {date}: not listed again here; correct the listing"
                        " that holds it in Intervat (a correcting period), if it is not made"
                        " yet; {product} does not prepare corrections",
                        date=docs.dates[doc_id],
                        product=display_name(),
                    )
                warnings.append(Issue("intra_listing_correction", message, doc_id))
    else:
        again = [d for d in in_quarter if d in homes and homes[d] != (year, quarter)]
    in_quarter = [d for d in in_quarter if d not in again]
    customers = _customers(conn, in_quarter)
    blocked = _blocked_sales(conn, docs, sales)
    blockers = [
        b
        for b in docs.blockers
        if b.document_id is None
        or (b.document_id in blocked and blocked[b.document_id].document_date >= start)
    ]

    goods: dict[tuple[int, int], Decimal] = {}
    for doc_id in sale_ids:
        amount = _intra_amounts(docs, doc_id, line_grids).get("L", _ZERO)
        if amount:
            key = _quarter_of(docs.dates[doc_id])
            goods[key] = goods.get(key, _ZERO) + amount
    blockers += _monthly_test(goods, blocked, _possible_goods(conn, blocked), window)
    mode = filing_mode(conn)
    before_start = sorted(q for q in window[1:] if mode is not None and q < mode.start)
    if before_start:
        labels = ", ".join(f"{y}-Q{q}" for y, q in before_start)
        warnings.append(
            Issue(
                "listing_before_start",
                M_(
                    "{product} prepares the returns from {start}: the €50,000 test"
                    " of the"
                    " monthly listing counts the goods of {quarters} that are in {product}, check"
                    " that"
                    " they are complete",
                    product=display_name(),
                    start=mode.start_label,
                    quarters=labels,
                ),
            )
        )

    clients: dict[tuple[str, str, str], IntraClient] = {}
    for doc_id in in_quarter:
        amounts = _intra_amounts(docs, doc_id, line_grids)
        if not amounts:
            continue
        found, problem = _intra_customer(conn, customers[doc_id])
        if found is None:
            blockers.append(
                Issue("intra_vat_number", M_("{problem} (44/46 need it)", problem=problem), doc_id)
            )
            continue
        state, number = found
        if state == "XI" and "S" in amounts:
            blockers.append(
                Issue(
                    "intra_vat_number",
                    M_(
                        "Northern Ireland (XI) is for goods only: a service to a UK business is"
                        " not an intra-Community supply (44)"
                    ),
                    doc_id,
                )
            )
            continue
        for code, amount in amounts.items():
            client = clients.setdefault(
                (state, number, code), IntraClient(country=state, vat_number=number, code=code)
            )
            client.amount += amount
            client.documents.append(doc_id)

    listed = []
    for key in sorted(clients):
        client = clients[key]
        if client.amount < _ZERO:
            blockers.append(
                Issue(
                    "intra_negative",
                    M_(
                        "{customer} ({code}): the credit notes"
                        " exceed the quarter's supplies by {excess}; they correct an"
                        " earlier quarter's listing, which {product} does not prepare",
                        customer=f"{client.country}{client.vat_number}",
                        code=client.code,
                        excess=-client.amount,
                        product=display_name(),
                    ),
                )
            )
            continue
        listed.append(client)
        if not client.amount:
            warnings.append(
                Issue(
                    "intra_zero_line",
                    M_(
                        "{customer} ({code}): the quarter's"
                        " supplies and credit notes cancel out; the line is listed at 0.00 so that"
                        " the listing matches grids 44, 46 and 48",
                        customer=f"{client.country}{client.vat_number}",
                        code=client.code,
                    ),
                )
            )

    if filed is not None:
        now = {d: _intra_grids(docs.contributions[d]) for d in in_quarter}
        now = {d: grids for d, grids in now.items() if grids}
        warnings += _filed_listing_changes(conn, filed.id, start, end, now, set(blocked))
    return IntraListing(
        year=year,
        quarter=quarter,
        clients=listed,
        blockers=blockers,
        warnings=warnings,
        due_date=due_date(year, quarter),
    )
