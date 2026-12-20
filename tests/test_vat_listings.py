"""The VAT listings komptine prepares: the annual client listing and the intra-Community one.

Synthetic company (``tests.test_vat_filing.Books``), returns from 2026-Q3. Every VAT
number here is synthetic: the Belgian ones only pass the mod-97 check.
"""

from __future__ import annotations

import datetime
import json
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.cli import main
from komptine.documents import void_document
from komptine.entities import create_entity
from komptine.exceptions import ValidationError
from komptine.intervat import INTRA_NS, LISTING_NS, render_client_listing, render_intra_listing
from komptine.utils import normalize_vat_number
from komptine.vat_filing import enable_vat_filing, prepare_return
from komptine.vat_listings import (
    belgian_vat_number,
    client_listing,
    eu_vat_number,
    intra_listing,
    period_over,
)
from tests.test_vat_filing import Books
from tests.test_vat_filing_record import _file

#: The two synthetic Belgian numbers the privacy guard admits (privacy-allowlist.txt).
COMPANY_VAT = "BE0123456749"
CLIENT_VAT = "BE0987654394"
#: A day after the year of the tests: their listings' files can be written.
AFTER_2026 = datetime.date(2027, 1, 4)


def _declarant(conn) -> None:
    for key, value in (("name", "Exemple SRL"), ("vat_number", COMPANY_VAT)):
        conn.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))


@pytest.fixture
def books(db_conn):
    b = Books(db_conn)
    _declarant(db_conn)
    enable_vat_filing(db_conn, start="2026-Q3", basis="test company", username="tester")
    db_conn.commit()
    return b


def _sale(books, lines, *, vat=None, country=None, kind="sale_invoice", on="2026-08-15", **kw):
    doc_id = books.doc(kind, lines, on=on, entity=kw.pop("entity", books.customer), **kw)
    books.conn.execute(
        "UPDATE documents SET supplier_vat = ?, supplier_country_code = ? WHERE id = ?",
        (vat, country, doc_id),
    )
    return doc_id


def _earlier_sales(books, year=2026):
    """A sale of the months before komptine's first quarter, to a private customer.

    komptine's returns cover 2026 from Q3 only: the client listing is handed out once the
    year's earlier sales are in komptine too (``vat_listings.LISTING_INCOMPLETE``).
    """
    private = create_entity(books.conn, "Jean Exemple", "customer").id
    return _sale(books, [("0.21", "100.00", "21.00", "03")], on=f"{year}-03-10", entity=private)


def test_vat_number_formats():
    assert belgian_vat_number("BE 0123.456.749") == COMPANY_VAT
    assert belgian_vat_number("123456749", "BE") == COMPANY_VAT
    assert belgian_vat_number("BE0123456748") is None  # fails the check
    assert belgian_vat_number("FR12345678901") is None

    assert eu_vat_number("FR12345678901") == ("FR", "12345678901")
    assert eu_vat_number("12345678901", "FR") == ("FR", "12345678901")
    assert eu_vat_number("GR123456789") == ("EL", "123456789")  # Greece's prefix is EL
    assert eu_vat_number("123456789", "GR") == ("EL", "123456789")
    assert eu_vat_number("NL123456789B01") == ("NL", "123456789B01")
    assert eu_vat_number("ATU12345678") == ("AT", "U12345678")
    assert eu_vat_number("DE12345") is None  # not the German format
    assert eu_vat_number(COMPANY_VAT) is None  # Belgian
    assert eu_vat_number("GB123456789") is None  # not in the EU since 2021


# ---------------------------------------------------------------------------
# The annual client listing
# ---------------------------------------------------------------------------


def test_the_client_listing_names_belgian_vat_customers(books):
    _earlier_sales(books)
    _sale(books, [("0.21", "1000.00", "210.00", "03")], vat=CLIENT_VAT)
    _sale(
        books,
        [("0.21", "100.00", "21.00", "03")],
        vat=CLIENT_VAT,
        kind="credit_note_sale_reversal",
        on="2026-09-01",
    )
    _sale(books, [("0", "1000.00", "0", "45")], vat=CLIENT_VAT)  # co-contracting counts
    _sale(books, [("0.21", "500.00", "105.00", "03")])  # a private customer
    _sale(books, [("0", "800.00", "0", "47")], vat="US123")  # an export

    listing = client_listing(books.conn, 2026)
    assert listing.blockers == []
    assert [(c.vat_number, c.turnover, c.vat, len(c.documents)) for c in listing.clients] == [
        (CLIENT_VAT, Decimal("1900.00"), Decimal("189.00"), 3),
    ]
    assert listing.due_date == "2027-03-31"

    root = ET.fromstring(render_client_listing(books.conn, listing, today=AFTER_2026))
    ns = {"lk": LISTING_NS, "c": "http://www.minfin.fgov.be/InputCommon"}
    body = root.find("lk:ClientListing", ns)
    assert (body.get("ClientsNbr"), body.get("TurnOverSum"), body.get("VATAmountSum")) == (
        "1",
        "1900.00",
        "189.00",
    )
    assert body.find("lk:Declarant/c:VATNumber", ns).text == "0123456749"
    assert body.find("lk:Period", ns).text == "2026"
    first = body.find("lk:Client", ns)
    assert first.find("lk:CompanyVATNumber", ns).get("issuedBy") == "BE"
    assert first.find("lk:CompanyVATNumber", ns).text == CLIENT_VAT[2:]
    assert first.find("lk:TurnOver", ns).text == "1900.00"


def test_what_stops_the_client_listing(books):
    _sale(books, [("0", "1000.00", "0", "45")])  # co-contracting: the customer is a taxpayer
    _sale(books, [("0.21", "400.00", "84.00", "03")], vat="BE0111111125")  # fails the check
    books.doc("sale_invoice", [("0.21", "50.00", "10.50", "03")], addressee=None)
    listing = client_listing(books.conn, 2026)
    assert sorted(b.code for b in listing.blockers) == [
        "client_vat_number",
        "client_vat_number",
        "pending_addressee",
    ]
    with pytest.raises(ValidationError, match="blockers"):
        render_client_listing(books.conn, listing, today=AFTER_2026)


def test_nobody_to_list_files_no_listing(books):
    _sale(books, [("0.21", "200.00", "42.00", "03")], vat=CLIENT_VAT)  # not above 250
    _sale(books, [("0.21", "500.00", "105.00", "03")])  # a private customer
    listing = client_listing(books.conn, 2026)
    assert listing.clients == []
    assert listing.filed_nihil is None and not listing.file_due  # Q4 not filed yet
    with pytest.raises(ValidationError, match="client listing nil"):
        render_client_listing(books.conn, listing, today=AFTER_2026)
    # The year began before komptine prepared the returns: the listing says what it counts.
    assert [w.code for w in listing.warnings] == ["listing_before_start"]


def test_a_credit_note_on_an_exempt_sale_is_not_netted(books):
    _earlier_sales(books)
    # 49 holds the credit notes on 00/01-03/45 and also those on 47 (exports, other
    # exempt operations), whose sales the listing does not count.
    _sale(books, [("0.21", "300.00", "63.00", "03")], vat=CLIENT_VAT)
    _sale(books, [("0", "1000.00", "0", "47")], vat=CLIENT_VAT, on="2026-08-20")
    _sale(
        books,
        [("0", "100.00", "0", "47")],
        vat=CLIENT_VAT,
        kind="credit_note_sale_reversal",
        on="2026-09-10",
    )
    assert prepare_return(books.conn, 2026, 3).grids["49"] == Decimal("100.00")
    listing = client_listing(books.conn, 2026)
    assert listing.blockers == []
    assert [(c.vat_number, c.turnover, c.vat) for c in listing.clients] == [
        (CLIENT_VAT, Decimal("300.00"), Decimal("63.00")),
    ]


def test_the_client_listing_reads_the_number_never_the_address(books):
    _earlier_sales(books)
    stored = normalize_vat_number(CLIENT_VAT)  # every import path drops the prefix
    # A Belgian VAT number on an invoice to a customer with a German address: listed.
    _sale(books, [("0.21", "300.00", "63.00", "03")], vat=stored, country="DE")
    listing = client_listing(books.conn, 2026)
    assert [(c.vat_number, c.turnover) for c in listing.clients] == [
        (CLIENT_VAT, Decimal("300.00")),
    ]
    # A number of no recorded state that fails the Belgian check is not taken for a
    # foreign one because of the address: it blocks until its state is recorded.
    german = create_entity(books.conn, "Kunde GmbH", "customer").id
    _sale(books, [("0.21", "400.00", "84.00", "03")], vat="123456789", country="DE", entity=german)
    [blocker] = client_listing(books.conn, 2026).blockers
    assert blocker.code == "client_vat_number"
    assert "no other state is recorded" in blocker.message
    books.conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code)"
        " VALUES (?, '123456789', 'DE')",
        (german,),
    )
    listing = client_listing(books.conn, 2026)
    assert listing.blockers == []
    assert [c.vat_number for c in listing.clients] == [CLIENT_VAT]  # a German number


def test_q4_filed_saying_a_listing_follows_gets_the_empty_listing(books):
    _earlier_sales(books)
    _sale(books, [("0.21", "300.00", "63.00", "03")], vat=CLIENT_VAT)
    _file(books)
    _file(books, quarter=4, filed_on="2027-01-20")
    assert client_listing(books.conn, 2026).filed_nihil is False  # 300.00 to list then
    # A credit note of December arrives in February: nobody is above €250 any more.
    _sale(
        books,
        [("0.21", "100.00", "21.00", "03")],
        vat=CLIENT_VAT,
        kind="credit_note_sale_reversal",
        on="2026-12-20",
    )
    listing = client_listing(books.conn, 2026)
    assert listing.clients == [] and listing.blockers == [] and listing.file_due
    assert "client_listing_nil_no" in {w.code for w in listing.warnings}
    # The schema admits a listing without clients (ClientsNbr is an unsignedInt).
    root = ET.fromstring(render_client_listing(books.conn, listing, today=AFTER_2026))
    ns = {"lk": LISTING_NS}
    body = root.find("lk:ClientListing", ns)
    assert (body.get("ClientsNbr"), body.get("TurnOverSum"), body.get("VATAmountSum")) == (
        "0",
        "0.00",
        "0.00",
    )
    assert body.find("lk:Client", ns) is None


def test_q4_filed_nil_then_a_customer_to_list_is_listed_with_a_warning(books):
    _earlier_sales(books)
    _sale(books, [("0.21", "100.00", "21.00", "03")])  # a private customer
    _file(books)
    # komptine holds 2026 from Q3 only: the human answers « nil » for the year
    _file(books, quarter=4, nihil=True, filed_on="2027-01-20")
    assert client_listing(books.conn, 2026).filed_nihil is True
    # An invoice of November is found after the filing: a customer above €250.
    _sale(books, [("0.21", "400.00", "84.00", "03")], vat=CLIENT_VAT, on="2026-11-10")
    listing = client_listing(books.conn, 2026)
    assert [c.vat_number for c in listing.clients] == [CLIENT_VAT]
    [warning] = [w for w in listing.warnings if w.code == "client_listing_nil_yes"]
    assert "cannot change" in warning.message
    root = ET.fromstring(render_client_listing(books.conn, listing, today=AFTER_2026))
    assert root.find("lk:ClientListing", {"lk": LISTING_NS}).get("ClientsNbr") == "1"


def test_a_listing_the_human_announced_is_never_handed_out_empty(books):
    """A listing the human announced is never handed out empty."""
    _sale(books, [("0.21", "1000.00", "210.00", "03")])  # private customers only, in komptine
    _sale(books, [("0.21", "400.00", "84.00", "03")], on="2026-11-15")
    _file(books)
    # komptine holds 2026 from Q3 only: the first half-year had customers, says the human.
    _file(books, quarter=4, nihil=False, filed_on="2027-01-20")
    listing = client_listing(books.conn, 2026)
    assert listing.file_due and listing.clients == []
    [blocker] = listing.blockers
    assert blocker.code == "client_listing_incomplete"
    assert "holds no sale of 2026-01-01 to 2026-06-30" in blocker.message
    assert "made of those sales only" in blocker.message
    assert "client_listing_nil_no" not in {w.code for w in listing.warnings}
    with pytest.raises(ValidationError, match="blockers"):
        render_client_listing(books.conn, listing, today=AFTER_2026)
    # The first half-year's sales entered (their returns stay as filed): listed.
    _sale(books, [("0.21", "800.00", "168.00", "03")], vat=CLIENT_VAT, on="2026-03-10")
    listing = client_listing(books.conn, 2026)
    assert listing.blockers == [] and [c.vat_number for c in listing.clients] == [CLIENT_VAT]
    root = ET.fromstring(render_client_listing(books.conn, listing, today=AFTER_2026))
    assert root.find("lk:ClientListing", {"lk": LISTING_NS}).get("ClientsNbr") == "1"


def test_a_listing_waits_for_the_sales_before_komptines_first_quarter(books):
    """komptine never hands out a listing it knows incomplete; the last return is not blocked."""
    from komptine.biztax import save_constitution_date

    _sale(books, [("0.21", "1000.00", "210.00", "03")], vat=CLIENT_VAT)
    listing = client_listing(books.conn, 2026)
    assert listing.before_komptine == ("2026-01-01", "2026-06-30")
    [blocker] = listing.blockers
    assert (
        blocker.code == "client_listing_incomplete" and "set-constitution-date" in blocker.message
    )
    _file(books)
    assert prepare_return(books.conn, 2026, 4).blockers == []  # NO: a customer is listed
    # Constituted in May: the listing waits for May and June only.
    save_constitution_date(books.conn, "2026-05-04", basis="the deed", username="tester")
    [blocker] = client_listing(books.conn, 2026).blockers
    assert "no sale of 2026-05-04 to 2026-06-30" in blocker.message
    # Constituted in komptine's first quarter: komptine holds the whole year, and says « nil »
    # itself.
    save_constitution_date(books.conn, "2026-07-01", basis="the deed", username="tester")
    listing = client_listing(books.conn, 2026)
    assert (listing.before_komptine, listing.blockers) == (None, [])
    assert "listing_before_start" not in {w.code for w in listing.warnings}
    books.conn.execute("UPDATE documents SET supplier_vat = NULL")  # private customers only
    q4 = prepare_return(books.conn, 2026, 4)
    assert "client_listing_nihil" not in {w.code for w in q4.warnings}


def test_a_listing_file_waits_for_the_end_of_its_period(books):
    _earlier_sales(books)
    _sale(books, [("0.21", "1000.00", "210.00", "03")], vat=CLIENT_VAT)
    _sale(books, [("0", "500.00", "0", "44")], vat="FR12345678901")
    assert not period_over(2026, 3, datetime.date(2026, 9, 30))
    assert period_over(2026, 3, datetime.date(2026, 10, 1))
    intra = intra_listing(books.conn, 2026, 3)
    with pytest.raises(ValidationError, match="2026-Q3 is not over: .* from 2026-10-01"):
        render_intra_listing(books.conn, intra, today=datetime.date(2026, 9, 30))
    assert render_intra_listing(books.conn, intra, today=datetime.date(2026, 10, 1))
    client = client_listing(books.conn, 2026)
    with pytest.raises(ValidationError, match="2026 is not over: .* from 2027-01-01"):
        render_client_listing(books.conn, client, today=datetime.date(2026, 12, 31))
    assert render_client_listing(books.conn, client, today=datetime.date(2027, 1, 1))


# ---------------------------------------------------------------------------
# The intra-Community listing
# ---------------------------------------------------------------------------


def test_the_intra_listing_per_customer_and_code(books):
    _sale(books, [("0", "1000.00", "0", "44")], vat="FR12345678901")
    _sale(
        books,
        [("0", "200.00", "0", "44")],
        vat="FR12345678901",
        kind="credit_note_sale_reversal",
        on="2026-09-10",
    )
    # Stored without its prefix, as every import path writes it: its state is the one
    # recorded with the number on the customer, not the document's (address) country.
    books.conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code)"
        " VALUES (?, '12345678901', 'FR')",
        (books.customer,),
    )
    _sale(books, [("0", "300.00", "0", "46")], vat="12345678901", country="BE")
    german = create_entity(books.conn, "Kunde GmbH", "customer").id
    books.conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code)"
        " VALUES (?, '123456789', 'DE')",
        (german,),
    )
    _sale(books, [("0", "500.00", "0", "46")], entity=german)  # the entity's only number

    listing = intra_listing(books.conn, 2026, 3)
    assert listing.blockers == []
    assert [(c.country, c.vat_number, c.code, c.amount) for c in listing.clients] == [
        ("DE", "123456789", "L", Decimal("500.00")),
        ("FR", "12345678901", "L", Decimal("300.00")),
        ("FR", "12345678901", "S", Decimal("800.00")),
    ]
    grids = prepare_return(books.conn, 2026, 3).grids
    assert listing.amount == grids["44"] + grids["46"] - grids["48"]
    assert listing.due_date == "2026-10-25"

    root = ET.fromstring(render_intra_listing(books.conn, listing, today=AFTER_2026))
    ns = {"ico": INTRA_NS}
    body = root.find("ico:IntraListing", ns)
    assert (body.get("ClientsNbr"), body.get("AmountSum")) == ("3", "1600.00")
    assert body.find("ico:Period/ico:Quarter", ns).text == "3"
    last = body.findall("ico:IntraClient", ns)[-1]
    assert last.find("ico:CompanyVATNumber", ns).get("issuedBy") == "FR"
    assert (last.find("ico:Code", ns).text, last.find("ico:Amount", ns).text) == ("S", "800.00")


def test_what_stops_the_intra_listing(books):
    _sale(books, [("0", "100.00", "0", "44")])  # no VAT number
    _sale(books, [("0", "100.00", "0", "46")], vat=CLIENT_VAT)  # a Belgian customer
    _sale(books, [("0", "100.00", "0", "44")], vat="XI123456789")  # NI: goods only
    _sale(books, [("0", "100.00", "0", "44")], vat="DE123456789")
    _sale(
        books,
        [("0", "150.00", "0", "44")],
        vat="DE123456789",
        kind="credit_note_sale_reversal",
    )
    listing = intra_listing(books.conn, 2026, 3)
    messages = sorted(f"{b.code}: {b.message}" for b in listing.blockers)
    assert [m.split(":")[0] for m in messages] == [
        "intra_negative",
        "intra_vat_number",
        "intra_vat_number",
        "intra_vat_number",
    ]
    assert any("missing" in m for m in messages)
    assert any("a Belgian customer" in m for m in messages)
    assert any("Northern Ireland" in m for m in messages)
    with pytest.raises(ValidationError, match="blockers"):
        render_intra_listing(books.conn, listing, today=AFTER_2026)


def test_the_member_state_comes_from_the_number_never_the_address(books):
    stored = normalize_vat_number(CLIENT_VAT)  # every import path drops the prefix
    # A Belgian-registered customer with a German address: goods shipped to Germany.
    goods = _sale(books, [("0", "2000.00", "0", "46")], vat=stored, country="DE")
    listing = intra_listing(books.conn, 2026, 3)
    assert listing.clients == []  # never relabelled DE from the address
    [blocker] = listing.blockers
    assert (blocker.code, blocker.document_id) == ("intra_vat_number", goods)
    assert "no member state is recorded" in blocker.message
    assert "passes the Belgian check" in blocker.message
    # Recorded as Belgian with the customer: still refused, as a Belgian customer.
    books.conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code) VALUES (?, ?, 'BE')",
        (books.customer, stored),
    )
    [blocker] = intra_listing(books.conn, 2026, 3).blockers
    assert "a Belgian customer" in blocker.message
    # A German number recorded with its state is listed under that state.
    german = create_entity(books.conn, "Kunde GmbH", "customer").id
    books.conn.execute(
        "INSERT INTO entity_vat_numbers (entity_id, vat_number, country_code)"
        " VALUES (?, '123456789', 'DE')",
        (german,),
    )
    books.conn.execute(
        "UPDATE documents SET supplier_vat = '123456789', entity_id = ? WHERE id = ?",
        (german, goods),
    )
    listing = intra_listing(books.conn, 2026, 3)
    assert listing.blockers == []
    assert [(c.country, c.vat_number, c.code) for c in listing.clients] == [
        ("DE", "123456789", "L"),
    ]


def test_goods_above_50000_make_the_listing_monthly(books):
    _sale(books, [("0", "60000.00", "0", "46")], vat="DE123456789", on="2026-05-10")
    _sale(books, [("0", "1000.00", "0", "46")], vat="DE123456789")
    listing = intra_listing(books.conn, 2026, 3)
    assert [b.code for b in listing.blockers] == ["intra_monthly"]
    assert "2026-Q2" in listing.blockers[0].message


def test_blocked_sales_of_the_quarters_before_can_decide_the_monthly_test(books):
    _sale(books, [("0", "1000.00", "0", "46")], vat="DE123456789")
    listing = intra_listing(books.conn, 2026, 3)
    assert listing.blockers == []
    # The quarters before komptine's start count what is in komptine: the listing says so.
    [warning] = [w for w in listing.warnings if w.code == "listing_before_start"]
    assert "2025-Q3, 2025-Q4, 2026-Q1, 2026-Q2" in warning.message
    # A small blocked supply cannot take its quarter over €50,000, nor can a blocked
    # sale without intra-Community goods: they do not block this listing.
    books.doc("sale_invoice", [("0", "100.00", "0", "46")], on="2026-02-10", addressee=None)
    books.doc(
        "sale_invoice", [("0.21", "70000.00", "14700.00", "03")], on="2026-05-11", addressee=None
    )
    assert intra_listing(books.conn, 2026, 3).blockers == []
    # 60,000 of goods waiting for their addressee, or in a currency without a rate, can.
    for kwargs in ({"addressee": None}, {"currency": "USD"}):
        doc = books.doc("sale_invoice", [("0", "60000.00", "0", "46")], on="2026-05-12", **kwargs)
        listing = intra_listing(books.conn, 2026, 3)
        assert [(b.code, b.document_id) for b in listing.blockers] == [("intra_monthly_test", doc)]
        assert "2026-Q2" in listing.blockers[0].message
        with pytest.raises(ValidationError, match="blockers"):
            render_intra_listing(books.conn, listing, today=AFTER_2026)
        books.conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (doc,))
    # Counted, the same goods make the listing monthly.
    _sale(books, [("0", "60000.00", "0", "46")], vat="DE123456789", on="2026-05-13")
    assert [b.code for b in intra_listing(books.conn, 2026, 3).blockers] == ["intra_monthly"]


def test_a_customer_whose_supplies_cancel_out_is_listed_at_zero(books):
    _sale(books, [("0", "1000.00", "0", "46")], vat="DE123456789")
    _sale(
        books,
        [("0", "1000.00", "0", "46")],
        vat="DE123456789",
        kind="credit_note_sale_reversal",
        on="2026-09-01",
    )
    prepared = prepare_return(books.conn, 2026, 3)
    assert (prepared.grids["46"], prepared.grids["48"]) == (Decimal("1000.00"), Decimal("1000.00"))
    assert "intra_listing_due" in {w.code for w in prepared.warnings}
    # The schema's amount is signed (SignedAmount_Type, -?[0-9]+\.[0-9]{2}): a 0.00 line
    # is valid, so the listing the return announces is filed, at 0.00.
    listing = intra_listing(books.conn, 2026, 3)
    assert listing.blockers == []
    assert [(c.country, c.vat_number, c.code, c.amount) for c in listing.clients] == [
        ("DE", "123456789", "L", Decimal("0.00")),
    ]
    assert "intra_zero_line" in {w.code for w in listing.warnings}
    root = ET.fromstring(render_intra_listing(books.conn, listing, today=AFTER_2026))
    ns = {"ico": INTRA_NS}
    body = root.find("ico:IntraListing", ns)
    assert (body.get("ClientsNbr"), body.get("AmountSum")) == ("1", "0.00")
    assert body.find("ico:IntraClient/ico:Amount", ns).text == "0.00"


def test_a_declared_intra_supply_that_changes_warns_both_listings(books):
    goods = _sale(books, [("0", "1000.00", "0", "46")], vat="DE123456789")
    services = _sale(books, [("0", "500.00", "0", "44")], vat="FR12345678901")
    _file(books)
    # After the filing, the goods invoice is corrected and the services one voided.
    books.conn.execute(
        "UPDATE document_vat_lines SET base_amount = '900.00' WHERE document_id = ?", (goods,)
    )
    void_document(books.conn, services, reason="issued twice", username="tester")
    books.conn.commit()
    # No VAT moves, so no 61/62 shows it: the next return says the listing needs correcting.
    q4 = prepare_return(books.conn, 2026, 4)
    assert q4.corrections == {}
    told = {w.document_id: w.message for w in q4.warnings if w.code == "intra_listing_correction"}
    assert sorted(told) == sorted([goods, services])
    assert all("2026-Q3" in message for message in told.values())
    # The filed quarter's listing comes from the documents now, and says what differs.
    q3 = intra_listing(books.conn, 2026, 3)
    assert [(c.vat_number, c.amount) for c in q3.clients] == [("123456789", Decimal("900.00"))]
    told = {w.document_id: w.message for w in q3.warnings if w.code == "intra_listing_correction"}
    assert "declared 46 1000.00" in told[goods] and "gives 46 900.00" in told[goods]
    assert "declared 44 500.00" in told[services] and "gives nothing" in told[services]
    # The next filing records the difference: the return after it says nothing more.
    _file(books, quarter=4, nihil=True, filed_on="2027-01-20")
    q1 = prepare_return(books.conn, 2027, 1)
    assert "intra_listing_correction" not in {w.code for w in q1.warnings}


def test_a_declared_intra_supply_re_dated_is_followed_and_not_listed_again(books):
    """An intra supply re-dated into the open quarter is listed once, with a warning."""
    goods = _sale(books, [("0", "1000.00", "0", "46")], vat="FR12345678901", on="2026-09-28")
    _file(books)
    # Its date was misread: corrected to 2 October (the PATCH route's UPDATE).
    books.conn.execute("UPDATE documents SET document_date = '2026-10-02' WHERE id = ?", (goods,))

    q4 = prepare_return(books.conn, 2026, 4)
    assert q4.grids["46"] == Decimal("0")  # declared once, by the 2026-Q3 return
    [told] = [w for w in q4.warnings if w.code == "intra_listing_correction"]
    assert told.document_id == goods and "the 2026-Q3 return and listing" in told.message
    listing = intra_listing(books.conn, 2026, 4)
    assert listing.clients == []  # it agrees with the return's 46
    [told] = [w for w in listing.warnings if w.code == "intra_listing_correction"]
    assert told.document_id == goods and "not listed again" in told.message
    # The filed quarter's check follows the supply by its id, whatever its date.
    q3 = intra_listing(books.conn, 2026, 3)
    assert q3.clients == []
    [told] = [w for w in q3.warnings if w.code == "intra_listing_correction"]
    assert told.document_id == goods and "now dated 2026-10-02" in told.message
    # The return that follows the move says it once.
    _file(books, quarter=4, nihil=True, filed_on="2027-01-20")
    assert intra_listing(books.conn, 2026, 4).clients == []
    q1 = prepare_return(books.conn, 2027, 1)
    assert "intra_listing_correction" not in {w.code for w in q1.warnings}


def test_no_intra_supply_files_no_listing(books):
    _sale(books, [("0.21", "100.00", "21.00", "03")], vat=CLIENT_VAT)
    listing = intra_listing(books.conn, 2026, 3)
    assert listing.clients == [] and listing.blockers == []
    with pytest.raises(ValidationError, match="no listing is filed"):
        render_intra_listing(books.conn, listing, today=AFTER_2026)


def test_the_return_points_to_the_listing(books):
    _sale(books, [("0", "1000.00", "0", "44")], vat="FR12345678901")
    warnings = {w.code: w.message for w in prepare_return(books.conn, 2026, 3).warnings}
    assert "komptine vat intra-listing" in warnings["intra_listing_due"]
    _file(books)
    late = _sale(books, [("0", "400.00", "0", "46")], vat="FR12345678901")
    warnings = {
        w.code: (w.message, w.document_id) for w in prepare_return(books.conn, 2026, 4).warnings
    }
    message, document = warnings["intra_listing_correction"]
    assert document == late and "2026-Q3" in message


# ---------------------------------------------------------------------------
# CLI and API
# ---------------------------------------------------------------------------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    import sqlite3

    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    b = Books(seed)
    _declarant(seed)
    enable_vat_filing(seed, start="2025-Q3", basis="new", username="tester")
    # A past year: its listings' files can be written whatever the day the tests run.
    _earlier_sales(b, 2025)
    _sale(b, [("0.21", "1000.00", "210.00", "03")], vat=CLIENT_VAT, on="2025-08-15")
    _sale(b, [("0", "700.00", "0", "44")], vat="FR12345678901", on="2025-08-15")
    seed.commit()
    seed.close()
    # komptine.db last: a module first imported by monkeypatch while komptine.db is already
    # patched would bind the fake at import, and "restore" the fake after the test.
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.cli.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    return _connect


def _current_quarter() -> tuple[int, int]:
    today = datetime.date.today()
    return today.year, (today.month - 1) // 3 + 1


def test_cli_listings(connect, tmp_path):
    runner = CliRunner()
    shown = runner.invoke(main, ["vat", "client-listing", "--year", "2025"])
    assert shown.exit_code == 0, shown.output
    assert "Client listing 2025 — due by 2026-03-31" in shown.output
    assert CLIENT_VAT in shown.output

    out = tmp_path / "listing.xml"
    written = runner.invoke(main, ["vat", "client-listing", "--year", "2025", "--output", str(out)])
    assert written.exit_code == 0, written.output
    assert out.read_bytes().startswith(b"<?xml")

    intra = runner.invoke(main, ["vat", "intra-listing", "--period", "2025-Q3", "--json"])
    assert intra.exit_code == 0, intra.output
    data = json.loads(intra.output)
    assert (data["amount"], data["clients"][0]["code"]) == ("700.00", "S")

    refused = runner.invoke(main, ["vat", "intra-listing", "--period", "2025-Q1"])
    assert refused.exit_code != 0
    assert "does not prepare" in refused.output

    # The period in progress: its file waits for the period's end.
    year, quarter = _current_quarter()
    early = tmp_path / "early.xml"
    args = ["vat", "intra-listing", "--period", f"{year}-Q{quarter}", "--output", str(early)]
    too_early = runner.invoke(main, args)
    assert too_early.exit_code != 0 and "is not over" in too_early.output
    args = ["vat", "client-listing", "--year", str(year), "--output", str(early)]
    too_early = runner.invoke(main, args)
    assert too_early.exit_code != 0 and "is not over" in too_early.output
    assert not early.exists()


def test_api_listings(connect, monkeypatch):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as client:
        listing = client.get("/vat/client-listing?year=2025")
        assert listing.status_code == 200, listing.text
        assert listing.json()["turnover"] == "1000.00"
        assert client.get("/vat/client-listing.xml?year=2025").status_code == 200
        intra = client.get("/vat/intra-listing?year=2025&quarter=3").json()
        assert intra["clients"][0]["vat_number"] == "12345678901"
        xml = client.get("/vat/intra-listing.xml?year=2025&quarter=3")
        assert xml.headers["content-disposition"].endswith('releve-intracom-2025-q3.xml"')
        assert client.get("/vat/intra-listing?year=2025&quarter=1").status_code == 409

        # The files of a period in progress are refused: they would miss its end.
        year, quarter = _current_quarter()
        early = client.get(f"/vat/intra-listing.xml?year={year}&quarter={quarter}")
        assert early.status_code == 400 and "is not over" in early.text
        early = client.get(f"/vat/client-listing.xml?year={year}")
        assert early.status_code == 400 and "is not over" in early.text

        monkeypatch.setattr("komptine.auth.is_fiscaliste", lambda user: True)
        assert client.get("/vat/client-listing?year=2025").status_code == 403
