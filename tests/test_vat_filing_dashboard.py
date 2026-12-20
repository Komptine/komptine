"""The dashboard's « Déclarations TVA » page, and where each quarter stands.

Synthetic company (``tests.test_vat_filing.Books``), returns from 2026-Q3.
"""

from __future__ import annotations

import datetime
import re
from decimal import Decimal

import pytest

from komptine.vat import vat_grid_detail
from komptine.vat_filing import enable_vat_filing, export_return, quarters_overview, record_filing
from tests.test_vat_filing import Books

#: The synthetic Belgian numbers the privacy guard admits (privacy-allowlist.txt).
COMPANY_VAT = "BE0123456749"
CLIENT_VAT = "BE0987654394"


def _today_is(monkeypatch, day: datetime.date) -> None:
    """The dashboard's clock (``datetime.date.today()`` in komptine.dashboard) reads ``day``."""

    class _Day(datetime.date):
        @classmethod
        def today(cls):
            return day

    class _Clock:
        date = _Day

        def __getattr__(self, name):
            return getattr(datetime, name)

    monkeypatch.setattr("komptine.dashboard.datetime", _Clock())


@pytest.fixture
def site(tmp_path, monkeypatch):
    """(Books on a file database, a test client of the app reading the same file)."""
    import sqlite3

    from fastapi.testclient import TestClient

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
    books = Books(seed)
    for key, value in (("name", "Exemple SRL"), ("vat_number", COMPANY_VAT)):
        seed.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value))
    seed.commit()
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
    from komptine.api import create_app

    with TestClient(create_app()) as client:
        yield books, client
    seed.close()


def _enable(books) -> None:
    enable_vat_filing(books.conn, start="2026-Q3", basis="new company", username="tester")
    books.conn.commit()


def _record(books, quarter=3, filed_on="2026-10-20", reference="REF-1") -> None:
    """Export the quarter's file, then record its filing from it."""
    _xml, export = export_return(
        books.conn,
        2026,
        quarter,
        refund=None,
        client_listing_nihil=None,
        username="tester",
        today=datetime.date(2027, 2, 1),
    )
    # A test exports in a time of its own: the file was handed out the morning it was filed.
    books.conn.execute(
        "UPDATE vat_exports SET exported_at = ? WHERE xml_sha256 = ?",
        (f"{filed_on} 08:00:00", export.xml_sha256),
    )
    record_filing(
        books.conn,
        2026,
        quarter,
        xml_sha256=export.xml_sha256,
        filed_on=filed_on,
        reference=reference,
        username="tester",
        today=datetime.date.fromisoformat(filed_on),
    )
    books.conn.commit()


def test_where_each_quarter_stands(site):
    books, _ = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])

    during = quarters_overview(books.conn, datetime.date(2026, 8, 1))
    assert [(q.quarter, q.state) for q in during] == [(3, "current")]

    after = quarters_overview(books.conn, datetime.date(2026, 10, 26))
    assert [(q.year, q.quarter, q.state) for q in after] == [
        (2026, 3, "to_file"),
        (2026, 4, "waiting"),
    ]
    assert (after[0].balance_grid, after[0].balance, after[0].due_date) == (
        "71",
        Decimal("210.00"),
        "2026-10-25",
    )
    assert after[0].overdue is True  # the 25th has passed

    _record(books)
    later = quarters_overview(books.conn, datetime.date(2027, 2, 1))
    assert [(q.quarter, q.state, q.overdue) for q in later] == [
        (3, "filed", False),
        (4, "to_file", True),
        (1, "waiting", False),
    ]
    assert later[0].filing.reference == "REF-1"


def test_the_page_of_a_quarter_to_file(site):
    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.conn.commit()

    page = client.get("/dashboard/vat/filing?period=2026-Q3")
    assert page.status_code == 200, page.text
    html = page.text
    assert "VAT returns" in html
    assert "Transactions at 21 %" in html and "Tax due to the State" in html
    assert "/vat/export.xml?year=2026&quarter=3" in html
    assert "refund=yes" not in html  # a balance due: no refund to choose
    assert "to be filed and paid by 2026-10-25 at the latest" in html


def test_blockers_hide_the_download_and_72_asks_for_the_choice(site):
    books, client = site
    _enable(books)
    books.doc("purchase_invoice", [("0.21", "60.00", "12.60", "82")], entity=books.unknown)
    books.conn.commit()
    blocked = client.get("/dashboard/vat/filing?period=2026-Q3").text
    assert "To resolve before filing" in blocked and "no_rate" in blocked
    assert "/vat/export.xml" not in blocked

    books.conn.execute("UPDATE documents SET entity_id = ?", (books.supplier,))
    books.conn.commit()
    credit = client.get("/dashboard/vat/filing?period=2026-Q3").text
    assert "refund=yes" in credit and "refund=no" in credit


def test_a_filed_quarter_and_the_listings(site):
    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.doc("sale_invoice", [("0", "500.00", "0", "44")], entity=books.customer)
    books.conn.execute("UPDATE documents SET supplier_vat = 'FR12345678901' WHERE id = 'doc002'")
    books.conn.commit()
    to_file = client.get("/dashboard/vat/filing?period=2026-Q3").text
    assert "Intra-Community listing 2026-Q3" in to_file
    assert "/vat/intra-listing.xml?year=2026&quarter=3" in to_file

    _record(books)
    filed = client.get("/dashboard/vat/filing?period=2026-Q3").text
    assert "filed on 2026-10-20 (REF-1)" in filed
    assert "/vat/export.xml" not in filed
    fourth = client.get("/dashboard/vat/filing?period=2026-Q4").text
    assert "Annual client listing 2026" in fourth
    assert "nil client listing" in fourth  # nobody with a Belgian VAT number


def test_a_waiting_quarter_in_progress_is_not_over(site, monkeypatch):
    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])  # Q3, not filed yet
    services = books.doc("sale_invoice", [("0", "500.00", "0", "44")], on="2026-10-05")
    books.conn.execute(
        "UPDATE documents SET supplier_vat = 'FR12345678901' WHERE id = ?", (services,)
    )
    books.conn.commit()
    day = datetime.date(2026, 10, 10)
    assert [(q.quarter, q.state) for q in quarters_overview(books.conn, day)] == [
        (3, "to_file"),
        (4, "waiting"),
    ]
    _today_is(monkeypatch, day)
    page = client.get("/dashboard/vat/filing?period=2026-Q4").text
    assert "Intra-Community listing 2026-Q4" in page
    assert "The quarter is not over" in page  # from the calendar, not the state
    assert "/vat/intra-listing.xml" not in page
    assert "listing_before_start" in page  # the listing's warnings are shown


def test_the_client_listing_file_waits_for_the_end_of_the_year(site, monkeypatch):
    books, client = site
    _enable(books)
    # komptine's returns start in 2026-Q3: the listing waits for the year's earlier sales too.
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2026-03-10")
    sale = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.conn.execute("UPDATE documents SET supplier_vat = ? WHERE id = ?", (CLIENT_VAT, sale))
    books.conn.commit()
    _record(books)
    _today_is(monkeypatch, datetime.date(2026, 11, 10))  # Q4 in progress
    page = client.get("/dashboard/vat/filing?period=2026-Q4").text
    assert "Annual client listing 2026" in page and CLIENT_VAT in page
    assert "/vat/client-listing.xml" not in page
    assert "the listing can be downloaded from 1 January 2027" in page
    _today_is(monkeypatch, datetime.date(2027, 1, 5))
    page = client.get("/dashboard/vat/filing?period=2026-Q4").text
    assert "/vat/client-listing.xml?year=2026" in page


def test_the_balance_grids_have_no_detail_link(site):
    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.conn.commit()
    page = client.get("/dashboard/vat/filing?period=2026-Q3").text
    # The detail page answers 400 for 71/72: they are the balance of the other grids.
    assert re.findall(r"/dashboard/vat/grid-detail\?[^\"]*grid=(\d+)\"", page) == ["03", "54"]
    assert '<td class="cell-ident">71</td>' in page


def test_the_last_return_offers_the_nil_answer_komptine_cannot_give(site, monkeypatch):
    """The mode starts in Q3: whether the year's client listing is nil is the human's answer."""
    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])  # private customers
    books.doc("sale_invoice", [("0.21", "200.00", "42.00", "03")], on="2026-11-12")
    books.conn.commit()
    _record(books)
    _today_is(monkeypatch, datetime.date(2027, 1, 5))
    page = client.get("/dashboard/vat/filing?period=2026-Q4").text
    assert "client_listing_nihil=yes" in page and "client_listing_nihil=no" in page
    assert "Télécharger le fichier Intervat" not in page


def test_the_vat_page_points_to_the_returns(site):
    books, client = site
    plain = client.get("/dashboard/vat/filing")
    assert plain.status_code == 200
    assert "Komptine does not prepare this company&#39;s VAT returns" in plain.text
    assert "/dashboard/vat/filing" not in client.get("/dashboard/vat").text

    _enable(books)
    assert "/dashboard/vat/filing" in client.get("/dashboard/vat").text
    assert client.get("/dashboard/vat/filing?period=2026-Q9").status_code == 400
    assert client.get("/dashboard/vat/filing?period=2026-Q1").status_code == 404


def test_the_fiscaliste_is_refused(site, monkeypatch):
    books, client = site
    _enable(books)
    monkeypatch.setattr("komptine.auth.is_fiscaliste", lambda user: True)
    assert client.get("/dashboard/vat/filing").status_code == 403


def test_a_filed_quarter_keeps_its_detail_when_lines_are_replaced(site):
    books, _ = site
    _enable(books)
    sale = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _record(books)
    books.conn.execute("DELETE FROM document_vat_lines WHERE document_id = ?", (sale,))
    books.conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
        " vat_grid_code) VALUES (?, '0.21', '900.00', '189.00', '03')",
        (sale,),
    )
    books.conn.commit()
    [item] = vat_grid_detail(books.conn, 2026, 3, "03")
    assert (item.document_id, item.grid_contribution) == (sale, Decimal("1000.00"))
    [correction] = vat_grid_detail(books.conn, 2026, 4, "62")
    assert correction.document_id == sale
    assert correction.supplier_or_customer == "Correction of a document declared before"


def test_an_ended_filing_shows_komptines_quarters_only(site, monkeypatch):
    """review-1196-vat/f5: after the end, no quarter of komptine's stays to file for ever."""
    from komptine.vat_filing import end_vat_filing

    books, client = site
    _enable(books)
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _record(books)
    end_vat_filing(books.conn, from_quarter="2026-Q4", basis="the accountant", username="t")
    books.conn.commit()
    overview = quarters_overview(books.conn, datetime.date(2027, 3, 1))
    assert [(q.quarter, q.state) for q in overview] == [(3, "filed")]
    _today_is(monkeypatch, datetime.date(2027, 3, 1))
    page = client.get("/dashboard/vat/filing").text
    assert "from quarter 2026-Q3 to quarter 2026-Q3" in page
    assert "from 2026-Q4, filed outside Komptine" in page
    assert client.get("/dashboard/vat/filing?period=2026-Q4").status_code == 404
