"""Filing a quarter from komptine: the Intervat XML, the filing record, and what comes after.

Synthetic company (``tests.test_vat_filing.Books``), returns from 2026-Q3.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import xml.etree.ElementTree as ET
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine.cli import main
from komptine.exceptions import ValidationError
from komptine.intervat import SCHEMAS_DIR, VAT_NS, render_vat_return
from komptine.vat import compute_vat_return, import_submission, vat_grid_detail
from komptine.vat_filing import (
    enable_vat_filing,
    export_return,
    prepare_return,
    record_filing,
)
from tests.test_vat_filing import Books

SYNTHETIC_VAT = "BE0123456749"
CLIENT_VAT = "BE0987654394"


@pytest.fixture
def books(db_conn):
    b = Books(db_conn)
    for key, value in (
        ("name", "Exemple SRL"),
        ("vat_number", SYNTHETIC_VAT),
        ("address_street", "Rue de l'Exemple 1"),
        ("address_postal", "1000"),
        ("address_city", "Bruxelles"),
        ("address_country", "BE"),
        ("contact_email", "compta@example.org"),
        ("contact_phone", "+32 2 000 00 00"),
    ):
        db_conn.execute(
            "INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, value)
        )
    enable_vat_filing(db_conn, start="2026-Q3", basis="test company", username="tester")
    db_conn.commit()
    return b


def _amounts(xml: bytes) -> dict[str, str]:
    root = ET.fromstring(xml)
    return {a.get("GridNumber"): a.text for a in root.iter(f"{{{VAT_NS}}}Amount")}


def _export(books, quarter=3, *, year=2026, refund=None, nihil=None):
    """The quarter's file as `vat export-xml` hands it out, stored with what it declares."""
    xml, export = export_return(
        books.conn,
        year,
        quarter,
        refund=refund,
        client_listing_nihil=nihil,
        username="tester",
        today=datetime.date(year + 1, 2, 1),  # every quarter of the year is over
    )
    books.conn.commit()
    return xml, export


def _exported_on(conn, day: str, digest: str | None = None) -> None:
    """Date the exports (of the file ``digest``, or all) to ``day``: a test exports in a time
    of its own while the database dates an export now, and a filing is never recorded
    before its file was exported."""
    conn.execute(
        "UPDATE vat_exports SET exported_at = ? WHERE ? IS NULL OR xml_sha256 = ?",
        (f"{day} 08:00:00", digest, digest),
    )
    conn.commit()


def _record(books, xml: bytes, quarter=3, *, year=2026, filed_on="2026-10-20"):
    digest = hashlib.sha256(xml).hexdigest()
    _exported_on(books.conn, filed_on, digest)  # exported the morning it was filed
    filing = record_filing(
        books.conn,
        year,
        quarter,
        xml_sha256=digest,
        filed_on=filed_on,
        reference="INTERVAT-1",
        username="tester",
        today=datetime.date.fromisoformat(filed_on),
    )
    books.conn.commit()
    return filing


def _file(books, quarter=3, *, year=2026, refund=None, nihil=None, filed_on="2026-10-20"):
    """Export the quarter, then record its filing from that very file."""
    xml, _ = _export(books, quarter, year=year, refund=refund, nihil=nihil)
    return _record(books, xml, quarter, year=year, filed_on=filed_on)


# ---------------------------------------------------------------------------
# The schemas and the XML
# ---------------------------------------------------------------------------


def test_the_vendored_schemas_are_the_official_ones():
    sources = (SCHEMAS_DIR / "SOURCES.md").read_text(encoding="utf-8")
    for path in sorted(SCHEMAS_DIR.glob("*.xsd")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        row = next(line for line in sources.splitlines() if f"`{path.name}`" in line)
        assert digest in row, path.name


def _render(books, quarter=3, *, refund=None, nihil=None):
    prepared = prepare_return(books.conn, 2026, quarter)
    return render_vat_return(books.conn, prepared, refund=refund, client_listing_nihil=nihil)


def test_a_return_is_exported_once_its_quarter_is_over(books):
    """A file written earlier would miss the quarter's last documents."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])

    def export(today):
        return export_return(
            books.conn,
            2026,
            3,
            refund=None,
            client_listing_nihil=None,
            username="tester",
            today=today,
        )

    with pytest.raises(ValidationError, match="2026-Q3 is not over.*from 2026-10-01"):
        export(datetime.date(2026, 9, 30))
    xml, stored = export(datetime.date(2026, 10, 1))
    assert stored.xml_sha256 == hashlib.sha256(xml).hexdigest()


def test_the_return_as_intervat_xml(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.doc("purchase_invoice", [("0", "100.00", "0", "88")], entity=books.eu_supplier)
    xml, info = _render(books)

    assert _amounts(xml) == {
        "3": "1000.00",
        "54": "210.00",
        "55": "21.00",
        "59": "21.00",
        "82": "100.00",
        "88": "100.00",
        "71": "210.00",
    }
    root = ET.fromstring(xml)
    ns = {"v": VAT_NS, "c": "http://www.minfin.fgov.be/InputCommon"}
    assert root.find("v:VATDeclaration/v:Declarant/c:VATNumber", ns).text == "0123456749"
    assert root.find("v:VATDeclaration/v:Period/v:Quarter", ns).text == "3"
    assert root.find("v:VATDeclaration/v:ClientListingNihil", ns).text == "NO"
    assert root.find("v:VATDeclaration/v:Ask", ns).get("Restitution") == "NO"
    assert (info.balance_grid, info.restitution) == ("71", False)


def test_a_credit_in_72_needs_the_refund_choice(books):
    books.doc("purchase_invoice", [("0.21", "1000.00", "210.00", "83")], entity=books.supplier)
    with pytest.raises(ValidationError, match="refund"):
        _render(books)
    xml, info = _render(books, refund=True)
    assert _amounts(xml)["72"] == "210.00"
    assert info.restitution is True
    assert b'Restitution="YES"' in xml


def test_blockers_stop_the_export(books):
    books.doc("purchase_invoice", [("0.21", "60.00", "12.60", "82")], entity=books.unknown)
    with pytest.raises(ValidationError, match="blockers"):
        _render(books)


def test_what_intervat_questions_is_said_before_the_upload(books):
    books.doc("sale_invoice", [("0", "500.00", "0", "44")], entity=books.customer)
    books.doc("purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier)
    books.doc(
        "credit_note_purchase_reversal", [("0.21", "100.00", "21.00", "82")], entity=books.supplier
    )
    prepared = prepare_return(books.conn, 2026, 3)
    by_code = {w.code: w.message for w in prepared.warnings}
    assert "intra-Community listing" in by_code["intra_listing_due"]
    # The credit note took 82 back to 0 while 59 keeps the invoice's deduction (63 returns it).
    assert "grid 59 (21.00)" in by_code["intervat_check"]
    assert prepared.grids["71"] == Decimal("0")


def _sale_to(books, vat_number, lines, on):
    doc_id = books.doc("sale_invoice", lines, on=on, entity=books.customer)
    books.conn.execute("UPDATE documents SET supplier_vat = ? WHERE id = ?", (vat_number, doc_id))
    return doc_id


def test_the_last_return_of_the_year_says_whether_clients_are_listed(books):
    # Q3 must be filed before Q4 can be prepared.
    _file(books)
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2026-11-02")
    # komptine holds 2026 from Q3 only: whether the listing is nil is the human's answer.
    assert "client_listing_nihil" in {w.code for w in prepare_return(books.conn, 2026, 4).warnings}
    with pytest.raises(ValidationError, match="client-listing-nihil"):
        _render(books, 4)
    assert _render(books, 4, nihil=True)[1].client_listing_nihil is True
    assert _render(books, 4, nihil=False)[1].client_listing_nihil is False
    with pytest.raises(ValidationError, match="only the last return"):
        _render(books, 3, nihil=True)

    _sale_to(books, CLIENT_VAT, [("0.21", "300.00", "63.00", "03")], on="2026-11-03")
    _, info = _render(books, 4)
    assert info.client_listing_nihil is False  # 300.00 for one Belgian customer
    with pytest.raises(ValidationError, match="not nil"):
        _render(books, 4, nihil=True)


def test_a_client_listing_blocker_blocks_the_last_return(books):
    """A nil listing is refused over a customer number failing mod-97."""
    _file(books)
    _sale_to(books, "BE0987654395", [("0.21", "5000.00", "1050.00", "03")], on="2026-11-02")
    prepared = prepare_return(books.conn, 2026, 4)
    assert [b.code for b in prepared.blockers] == ["client_listing"]
    with pytest.raises(ValidationError, match="blocker"):
        render_vat_return(books.conn, prepared, refund=None, client_listing_nihil=True)
    prepared.blockers.clear()  # even past the return's own blockers, nil is never guessed
    with pytest.raises(ValidationError, match="client listing has 1 blocker"):
        render_vat_return(books.conn, prepared, refund=None, client_listing_nihil=True)


def test_a_year_komptine_holds_whole_says_nil_by_itself(books):
    _file(books)
    _file(books, 4, nihil=True, filed_on="2027-01-20")
    for quarter in (1, 2, 3):
        _file(books, quarter, year=2027, filed_on=f"2027-{quarter * 3 + 1:02d}-20")
    books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")], on="2027-11-02")
    prepared = prepare_return(books.conn, 2027, 4)
    assert "client_listing_nihil" not in {w.code for w in prepared.warnings}
    xml, info = render_vat_return(books.conn, prepared, refund=None, client_listing_nihil=None)
    assert info.client_listing_nihil is True and b"ClientListingNihil>YES" in xml
    with pytest.raises(ValidationError, match="the listing is nil"):
        render_vat_return(books.conn, prepared, refund=None, client_listing_nihil=False)


# ---------------------------------------------------------------------------
# The filing record, and what comes after
# ---------------------------------------------------------------------------


def test_a_filed_quarter_never_changes(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    filing = _file(books)
    assert filing.grids["71"] == Decimal("210.00")

    books.doc("sale_invoice", [("0.21", "500.00", "105.00", "03")])  # dated in Q3, entered late
    assert compute_vat_return(books.conn, 2026, 3).grids["03"] == Decimal("1000.00")
    row = books.conn.execute(
        "SELECT grid_data, reference FROM vat_submissions WHERE year = 2026 AND period = 3"
    ).fetchone()
    assert json.loads(row["grid_data"])["71"] == "210.00"
    assert row["reference"] == "INTERVAT-1"
    audit = books.conn.execute(
        "SELECT action FROM audit_log WHERE entity_type = 'vat_filing'"
    ).fetchone()
    assert audit["action"] == "file"
    with pytest.raises(ValidationError, match="already filed"):
        _export(books)
    with pytest.raises(ValidationError, match="already recorded"):
        record_filing(
            books.conn,
            2026,
            3,
            xml_sha256=filing.xml_sha256,
            filed_on="2026-10-21",
            reference=None,
            username="tester",
            today=datetime.date(2026, 10, 21),
        )


def test_the_filing_date_falls_between_the_export_and_today(books):
    """A return cannot be filed before its file existed, nor after today."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    xml, export = _export(books)
    _exported_on(books.conn, "2026-10-20")

    def record(filed_on: str, today: str):
        return record_filing(
            books.conn,
            2026,
            3,
            xml_sha256=export.xml_sha256,
            filed_on=filed_on,
            reference=None,
            username="tester",
            today=datetime.date.fromisoformat(today),
        )

    with pytest.raises(ValidationError, match=r"before the file was exported \(2026-10-20\)"):
        record("2026-10-19", today="2026-10-21")
    with pytest.raises(ValidationError, match=r"after today \(2026-10-21\)"):
        record("2026-10-22", today="2026-10-21")
    assert books.conn.execute("SELECT COUNT(*) AS n FROM vat_filings").fetchone()["n"] == 0
    # The same bytes exported again after the upload: the file existed from its first export.
    books.conn.execute(
        "INSERT INTO vat_exports (period_type, year, period, xml_sha256, grid_data, manifest,"
        " unabsorbed, restitution, client_listing_nihil, exported_by, exported_at)"
        " SELECT period_type, year, period, xml_sha256, grid_data, manifest, unabsorbed,"
        " restitution, client_listing_nihil, exported_by, '2026-10-25 08:00:00'"
        " FROM vat_exports WHERE id = ?",
        (export.id,),
    )
    assert record("2026-10-21", today="2026-10-26").filed_on == "2026-10-21"


def test_a_quarter_past_its_due_date_says_so():
    from komptine.vat_filing import overdue_since

    assert overdue_since(2026, 3, datetime.date(2026, 10, 25)) is None  # the 25th itself
    assert overdue_since(2026, 3, datetime.date(2026, 10, 26)) == "2026-10-25"
    assert overdue_since(2026, 4, datetime.date(2027, 1, 26)) == "2027-01-25"


def test_late_documents_go_to_the_next_return(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _file(books)
    late_purchase = books.doc(
        "purchase_invoice", [("0.21", "200.00", "42.00", "82")], entity=books.supplier
    )
    late_sale = books.doc("sale_invoice", [("0.21", "100.00", "21.00", "03")])

    prepared = prepare_return(books.conn, 2026, 4)
    # A purchase is deducted once its invoice is held. A sale left out of a filed return is
    # declared whole in the next one: its base in its turnover grid, its VAT in 54 (notice
    # n° 100, 136, 144, 210). Grid 61 is for a correction of the tax alone (n° 226-227):
    # with the VAT there and the base nowhere, the turnover of the returns fell short.
    assert prepared.grids["82"] == Decimal("200.00")
    assert prepared.grids["59"] == Decimal("42.00")
    assert prepared.grids["03"] == Decimal("100.00")
    assert prepared.grids["54"] == Decimal("21.00")
    assert prepared.grids["61"] == Decimal("0")
    assert sorted(prepared.late_documents) == sorted([late_purchase, late_sale])
    assert {w.code for w in prepared.warnings} >= {"late_sale", "late_document"}


def test_a_declared_document_that_changes_is_regularised(books):
    sale = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    purchase = books.doc(
        "purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier
    )
    _file(books)
    # The sale was entered at 1000 but its invoice says 900: 21.00 of VAT declared too much.
    books.conn.execute(
        "UPDATE document_vat_lines SET base_amount = '900.00', vat_amount = '189.00'"
        " WHERE document_id = ?",
        (sale,),
    )
    # The purchase was not the company's: the 21.00 deducted is given back.
    books.conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (purchase,))

    prepared = prepare_return(books.conn, 2026, 4)
    # Positive = in favour of the State (61), negative = in favour of the company (62).
    assert prepared.corrections == {sale: Decimal("-21.00"), purchase: Decimal("21.00")}
    assert (prepared.grids["61"], prepared.grids["62"]) == (Decimal("21.00"), Decimal("21.00"))
    assert prepared.grids["03"] == Decimal("0")  # a filed base is never declared again
    # Once filed, the corrections are declared: the quarter after has none.
    _file(books, quarter=4, nihil=True, filed_on="2027-01-20")
    assert prepare_return(books.conn, 2027, 1).corrections == {}


def test_a_declared_purchase_moved_to_grid_83_changes_no_return(books):
    """The asset register wants what the books capitalise on grid 83. A line already
    declared on 82 may move there: the filed quarter stays as filed, and the base is
    not declared again."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    purchase = books.doc(
        "purchase_invoice", [("0.21", "600.00", "126.00", "82")], entity=books.supplier
    )
    _file(books)
    books.conn.execute(
        "UPDATE document_vat_lines SET vat_grid_code = '83' WHERE document_id = ?", (purchase,)
    )

    filed = prepare_return(books.conn, 2026, 3)
    assert (filed.grids["82"], filed.grids["83"]) == (Decimal("600.00"), Decimal("0"))
    assert filed.grids["59"] == Decimal("126.00")
    following = prepare_return(books.conn, 2026, 4)
    assert following.corrections == {}
    assert (following.grids["82"], following.grids["83"]) == (Decimal("0"), Decimal("0"))
    assert (following.grids["61"], following.grids["62"]) == (Decimal("0"), Decimal("0"))


def test_credit_notes_the_grids_could_not_absorb_are_carried(books):
    books.doc(
        "credit_note_purchase_reversal", [("0.21", "80.00", "16.80", "82")], entity=books.supplier
    )
    filing = _file(books)
    assert filing.unabsorbed == {"82": Decimal("80.00")}
    books.doc(
        "purchase_invoice",
        [("0.21", "200.00", "42.00", "82")],
        entity=books.supplier,
        on="2026-11-10",
    )
    prepared = prepare_return(books.conn, 2026, 4)
    assert prepared.carried_in == {"82": Decimal("80.00")}
    assert prepared.grids["82"] == Decimal("120.00")


def test_a_quarter_waits_for_the_one_before(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    books.doc("sale_invoice", [("0.21", "50.00", "10.50", "03")], on="2026-11-10")
    prepared = prepare_return(books.conn, 2026, 4)
    assert [b.code for b in prepared.blockers] == ["earlier_quarter_open"]
    assert prepared.grids["03"] == Decimal("50.00")  # Q3's own sale stays in Q3


def test_only_a_file_komptine_exported_can_be_recorded(books):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    rendered, _ = _render(books)  # rendered, never handed out
    with pytest.raises(ValidationError, match="a file edited by hand cannot be recorded"):
        _record(books, rendered)
    xml, export = _export(books)
    assert xml == rendered and export.grids == {
        "03": Decimal("1000.00"),
        "54": Decimal("210.00"),
        "71": Decimal("210.00"),
    }
    with pytest.raises(ValidationError, match="not a file Komptine exported for 2026-Q3"):
        _record(books, xml.replace(b"1000.00", b"1001.00"))
    _export(books)  # the same file again: one export
    assert books.conn.execute("SELECT COUNT(*) FROM vat_exports").fetchone()[0] == 1


def test_what_moves_after_the_export_goes_to_the_next_return(books):
    """What moves after the export goes to the next return: no void and unvoid, no refund guess."""
    books.doc("purchase_invoice", [("0.21", "1000.00", "210.00", "82")], entity=books.supplier)
    xml, export = _export(books, refund=True)  # 72: the human asked for the refund
    assert export.restitution is True
    # Between the export and the record: a purchase of the quarter arrives, and the one
    # declared is corrected. Nothing is held back; the file uploaded is what is recorded.
    late = books.doc("purchase_invoice", [("0.21", "100.00", "21.00", "82")], entity=books.supplier)
    books.conn.execute(
        "UPDATE document_vat_lines SET base_amount = '900.00', vat_amount = '189.00'"
        " WHERE document_id = 'doc001'"
    )
    filing = _record(books, xml)
    assert filing.restitution is True  # the exported choice, never asked again
    assert filing.grids["72"] == Decimal("210.00") and filing.grids["82"] == Decimal("1000.00")
    assert b'Restitution="YES"' in xml

    nxt = prepare_return(books.conn, 2026, 4)
    assert nxt.late_documents == [late]
    assert nxt.corrections == {"doc001": Decimal("21.00")}  # 21.00 deducted too much
    assert (nxt.grids["59"], nxt.grids["61"]) == (Decimal("21.00"), Decimal("21.00"))
    audit = books.conn.execute(
        "SELECT action FROM audit_log WHERE entity_type IN ('vat_export', 'vat_filing') ORDER BY id"
    ).fetchall()
    assert [r["action"] for r in audit] == ["export", "file"]


def _declared_documents(books, filing) -> set[str]:
    return {
        r["source_id"]
        for r in books.conn.execute(
            "SELECT source_id FROM vat_filing_lines WHERE filing_id = ? AND kind = 'natural'",
            (filing.id,),
        )
    }


def test_the_same_file_exported_for_other_documents_is_recorded_for_them(books):
    """A byte-identical re-export is recorded with its own manifest."""
    from komptine.documents import void_document

    first = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    xml, exported = _export(books)
    # The invoice was entered from the wrong file: voided, entered again, same figures.
    void_document(books.conn, first, reason="the wrong file was attached", username="tester")
    second = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    again, re_exported = _export(books)
    assert again == xml and re_exported.id != exported.id  # same bytes, other documents
    assert _export(books)[1].id == re_exported.id  # nothing moved since: no new export
    assert books.conn.execute("SELECT COUNT(*) FROM vat_exports").fetchone()[0] == 2

    filing = _record(books, xml)  # either download: the very same file
    assert _declared_documents(books, filing) == {second}
    q4 = prepare_return(books.conn, 2026, 4)
    assert (q4.corrections, q4.late_documents) == ({}, [])
    assert (q4.grids["61"], q4.grids["62"]) == (Decimal("0"), Decimal("0"))
    audit = books.conn.execute(
        "SELECT changes FROM audit_log WHERE entity_type = 'vat_export' ORDER BY id"
    ).fetchall()
    assert [json.loads(r["changes"]).get("same_file_as_export") for r in audit] == [
        None,
        {"old": None, "new": exported.id},
    ]


def _payroll_vat(books, day: str, base: str, vat: str) -> int:
    """A wage redistribution entry of ``day`` carrying payroll VAT (grid 82 + 59)."""
    from komptine.journal import JournalEntryLine, create_journal_entry

    entry = create_journal_entry(
        books.conn,
        day,
        "OD",
        "wage redistribution",
        [
            JournalEntryLine("6100", Decimal(base), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal(base)),
        ],
    )
    redistribution = books.conn.execute(
        "INSERT INTO wage_redistributions (year, entry_id) VALUES (?, ?)", (int(day[:4]), entry)
    ).lastrowid
    return books.conn.execute(
        "INSERT INTO wage_redistribution_vat (redistribution_id, vat_grid_code, base_amount,"
        " vat_amount) VALUES (?, '82', ?, ?)",
        (redistribution, base, vat),
    ).lastrowid


def test_a_regularisation_of_an_exported_quarter_waits_for_a_new_export(books):
    """A 61 added between export and record waits for a new export: no return would declare it."""
    from komptine.vat_filing import add_regularisation, delete_regularisation

    def regularise(quarter, amount, **kw):
        return add_regularisation(
            books.conn,
            2026,
            quarter,
            grid="61",
            amount=Decimal(amount),
            basis="VAT under-declared on an operation",
            username="tester",
            **kw,
        )

    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    before = regularise(3, "5.00")  # in the file about to be exported
    xml, _ = _export(books)
    with pytest.raises(ValidationError, match=r"2026-Q3 was exported on .*\(2026-Q4\).*again"):
        regularise(3, "50.00")
    with pytest.raises(ValidationError, match="stay declared once gone from the books"):
        delete_regularisation(books.conn, before.id, reason="x", username="tester")
    regularise(4, "50.00")  # the next quarter reads it
    # The human says the file is not uploaded: the change goes through, the file is stale.
    late = regularise(3, "50.00", not_uploaded=True)
    with pytest.raises(ValidationError, match=r"changed since this file was exported \(added"):
        _record(books, xml)
    xml, _ = _export(books)
    filing = _record(books, xml)
    assert (filing.grids["61"], filing.grids["71"]) == (Decimal("55.00"), Decimal("265.00"))
    audit = books.conn.execute(
        "SELECT changes FROM audit_log WHERE entity_type = 'vat_regularisation' AND entity_id = ?",
        (str(late.id),),
    ).fetchone()
    assert "after_export_not_uploaded" in json.loads(audit["changes"])
    assert prepare_return(books.conn, 2026, 4).grids["61"] == Decimal("50.00")


def test_payroll_vat_changed_after_the_export_stops_the_record(books):
    """Payroll VAT added after the export would be declared by no return: the record stops."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    xml, _ = _export(books)
    payroll = _payroll_vat(books, "2026-09-30", "100.00", "21.00")
    with pytest.raises(ValidationError, match=f"added payroll VAT {payroll} \\(82 100.00\\)"):
        _record(books, xml)
    assert books.conn.execute("SELECT COUNT(*) FROM vat_filings").fetchone()[0] == 0
    xml, _ = _export(books)
    filing = _record(books, xml)
    assert (filing.grids["59"], filing.grids["71"]) == (Decimal("21.00"), Decimal("189.00"))


def test_a_filed_detail_keeps_the_declared_line_figures(books):
    """A replaced VAT line's id is reused by SQLite: the filed detail keeps the declared figures."""
    sale = books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    old_id = books.conn.execute(
        "SELECT id FROM document_vat_lines WHERE document_id = ?", (sale,)
    ).fetchone()[0]
    _file(books)
    books.conn.execute("DELETE FROM document_vat_lines WHERE document_id = ?", (sale,))
    books.conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
        " vat_grid_code) VALUES (?, '0.21', '900.00', '189.00', '03')",
        (sale,),
    )
    new_id = books.conn.execute(
        "SELECT id FROM document_vat_lines WHERE document_id = ?", (sale,)
    ).fetchone()[0]
    assert new_id == old_id  # the trap: the same id now names other figures
    for grid, contribution in (("03", "1000.00"), ("54", "210.00")):
        [item] = vat_grid_detail(books.conn, 2026, 3, grid)
        assert (item.base_amount, item.vat_amount, item.grid_contribution) == (
            Decimal("1000.00"),
            Decimal("210.00"),
            Decimal(contribution),
        )
    # The quarter to file reads the document as it is now.
    assert vat_grid_detail(books.conn, 2026, 4, "61") == []
    [correction] = vat_grid_detail(books.conn, 2026, 4, "62")
    assert correction.grid_contribution == Decimal("21.00")


def test_a_quarter_filed_from_komptine_refuses_imports(books, tmp_path):
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _file(books)
    path = tmp_path / "q3.json"
    path.write_text(
        json.dumps(
            {
                "year": 2026,
                "period": 3,
                "period_type": "quarter",
                "submission_date": "2026-10-20",
                "grids": {"71": "1.00"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="filed from Komptine"):
        import_submission(books.conn, path)


def test_no_submission_writer_touches_a_quarter_komptine_prepares(books, tmp_path):
    """An import of a covered quarter not filed yet is refused."""
    from komptine.vat import import_submissions_csv, update_submission

    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    path = tmp_path / "q3.json"
    path.write_text(
        json.dumps(
            {
                "year": 2026,
                "period": 3,
                "period_type": "quarter",
                "submission_date": "2026-10-20",
                "grids": {"71": "999.00"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="never imported"):
        import_submission(books.conn, path)
    csv_path = tmp_path / "declarations.csv"
    csv_path.write_text(
        "Société;Période;Grille 71\nExemple;3ème trimestre 2026;999,00\n", encoding="utf-8"
    )
    with pytest.raises(ValidationError, match="never imported"):
        import_submissions_csv(books.conn, csv_path)
    with pytest.raises(ValidationError, match="never imported"):
        update_submission(books.conn, 2027, 1, notes="x")
    assert books.conn.execute("SELECT COUNT(*) FROM vat_submissions").fetchone()[0] == 0
    # Nothing was written, so komptine files the quarter, and the next one can follow it.
    assert _file(books).grids["71"] == Decimal("210.00")
    assert prepare_return(books.conn, 2026, 4).blockers == []


def test_moving_the_start_past_a_quarter_komptine_filed_is_refused(books):
    """Q4 never reverses Q3's VAT, and Q3 keeps its engine."""
    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _file(books)
    with pytest.raises(ValidationError, match="Komptine filed 2026-Q3"):
        enable_vat_filing(books.conn, start="2026-Q4", basis="later", username="tester")
    assert compute_vat_return(books.conn, 2026, 3).grids["71"] == Decimal("210.00")
    assert prepare_return(books.conn, 2026, 4).corrections == {}


def _submission(tmp_path, year, period, period_type="quarter"):
    """A return filed outside komptine, as `vat import-submission` reads it."""
    path = tmp_path / f"{year}-{period_type}-{period}.json"
    path.write_text(
        json.dumps(
            {
                "year": year,
                "period": period,
                "period_type": period_type,
                "submission_date": f"{year + 1}-01-20",
                "grids": {"03": "800.00", "54": "168.00", "71": "168.00"},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_exported_quarter_prevents_undated_disable_before_recording(books):
    from komptine.vat_filing import disable_vat_filing, filing_mode

    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _export(books)
    with pytest.raises(ValidationError, match="exported"):
        disable_vat_filing(books.conn, basis="change of regime", username="tester")
    assert filing_mode(books.conn).start == (2026, 3)


def test_komptines_filing_ends_from_a_dated_quarter(books, tmp_path):
    """The mode ends from a dated quarter, even once komptine has filed a return."""
    from komptine.company import set_company
    from komptine.vat_filing import (
        disable_vat_filing,
        end_vat_filing,
        filing_mode,
        quarters_overview,
    )

    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _file(books)
    # The company turns monthly in October: the regime points to the dated end.
    with pytest.raises(ValidationError, match="keeps doing so until .*`komptine vat end-filing"):
        set_company(books.conn, {"vat_regime": "monthly"}, username="tester")
    with pytest.raises(ValidationError, match="never imported.*end-filing --from 2026-Q4"):
        import_submission(books.conn, _submission(tmp_path, 2026, 4))
    mode = end_vat_filing(
        books.conn, from_quarter="2026-Q4", basis="monthly returns from October", username="t"
    )
    assert (mode.start, mode.end) == ((2026, 3), (2026, 4)) and filing_mode(books.conn) == mode
    audit = books.conn.execute(
        "SELECT action, changes FROM audit_log WHERE entity_id = 'vat_filing' ORDER BY id DESC"
    ).fetchone()
    assert audit["action"] == "end"
    assert json.loads(audit["changes"])["vat_filing_end"] == {"old": None, "new": "2026-Q4"}
    with pytest.raises(ValidationError, match="one period of a company's returns"):
        enable_vat_filing(books.conn, start="2027-Q1", basis="back to komptine", username="t")
    set_company(books.conn, {"vat_regime": "monthly"}, username="tester")  # recorded now
    assert disable_vat_filing(books.conn, basis="monthly", username="tester") is None

    # 2026-Q3 stays exactly as filed; from 2026-Q4 the payment-linked engine computes the
    # returns (an unpaid invoice is not in it), and the returns filed outside are imported.
    books.doc("sale_invoice", [("0.21", "800.00", "168.00", "03")], on="2026-11-02")
    assert compute_vat_return(books.conn, 2026, 3).grids["71"] == Decimal("210.00")
    assert compute_vat_return(books.conn, 2026, 4).grids["03"] == Decimal("0")
    with pytest.raises(ValidationError, match="does not prepare the return of 2026-Q4"):
        prepare_return(books.conn, 2026, 4)
    import_submission(books.conn, _submission(tmp_path, 2026, 10, "month"))
    overview = quarters_overview(books.conn, datetime.date(2027, 3, 1))
    assert [(q.year, q.quarter, q.state, q.overdue) for q in overview] == [
        (2026, 3, "filed", False)
    ]


def test_the_end_moves_or_is_withdrawn_until_a_return_is_filed_outside_komptine(books, tmp_path):
    from komptine.vat_filing import add_regularisation, end_vat_filing, filing_mode

    def end(quarter):
        return end_vat_filing(
            books.conn, from_quarter=quarter, basis="the accountant files", username="t"
        )

    books.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
    _file(books)
    reg = add_regularisation(
        books.conn, 2026, 4, grid="61", amount=Decimal("5.00"), basis="x", username="t"
    )
    with pytest.raises(ValidationError, match=f"regularisation {reg.id} is on 2026-Q4"):
        end("2026-Q4")
    assert end("2027-Q2").last_label == "2027-Q1"  # 2026-Q4 and 2027-Q1 stay komptine's
    assert end("2027-Q1").end == (2027, 1)  # moved earlier: nothing exported after Q3
    withdrawn = enable_vat_filing(books.conn, start="2026-Q3", basis="it stays", username="t")
    assert withdrawn.end is None and filing_mode(books.conn).end is None
    end("2027-Q1")
    import_submission(books.conn, _submission(tmp_path, 2027, 1))  # the accountant's
    with pytest.raises(ValidationError, match="2027-Q1 was filed outside Komptine: .*stays ended"):
        enable_vat_filing(books.conn, start="2026-Q3", basis="back", username="t")
    with pytest.raises(ValidationError, match="2027-Q1 was filed outside Komptine: .*move past"):
        end("2027-Q3")
    with pytest.raises(ValidationError, match="leaves Komptine no quarter"):
        end("2026-Q3")
    assert prepare_return(books.conn, 2026, 4).grids["61"] == Decimal("5.00")  # still owed
    _export(books, 4, nihil=True)  # a file handed out is komptine's return to record
    with pytest.raises(ValidationError, match="return of 2026-Q4: .*from 2027-Q1 at the earliest"):
        end("2026-Q4")


def test_credit_notes_beyond_a_grid_are_carried_out_in_its_detail(books):
    """A grid floored at 0 has a detail that sums to its figure, not to -80.00."""
    books.doc("purchase_invoice", [("0.21", "20.00", "4.20", "82")], entity=books.supplier)
    note = books.doc(
        "credit_note_purchase_reversal",
        [("0.21", "100.00", "21.00", "82")],
        entity=books.supplier,
    )
    items = vat_grid_detail(books.conn, 2026, 3, "82")
    assert compute_vat_return(books.conn, 2026, 3).grids["82"] == Decimal("0")
    assert sum(i.grid_contribution for i in items) == Decimal("0")
    carried = [i for i in items if i.source == "carried_out"]
    assert [(i.document_id, i.grid_contribution) for i in carried] == [(note, Decimal("80.00"))]
    filing = _file(books)
    placed = {}
    for r in books.conn.execute(
        "SELECT grid, amount FROM vat_filing_lines WHERE filing_id = ? AND kind = 'placed'",
        (filing.id,),
    ):
        placed[r["grid"]] = placed.get(r["grid"], Decimal("0")) + Decimal(r["amount"])
    for grid, amount in filing.grids.items():
        if grid not in ("71", "72"):
            assert placed.get(grid, Decimal("0")) == amount, grid


def test_a_carried_credit_note_follows_its_document(books):
    """A voided credit note's carry stops reducing 82 (200.00, not 120.00)."""
    note = books.doc(
        "credit_note_purchase_reversal", [("0.21", "80.00", "16.80", "82")], entity=books.supplier
    )
    assert _file(books).unabsorbed == {"82": Decimal("80.00")}
    books.conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (note,))
    books.doc(
        "purchase_invoice",
        [("0.21", "200.00", "42.00", "82")],
        entity=books.supplier,
        on="2026-11-10",
    )
    prepared = prepare_return(books.conn, 2026, 4)
    assert prepared.grids["82"] == Decimal("200.00")
    assert prepared.carried_in == {}
    assert prepared.corrections == {note: Decimal("-16.80")}  # its 63 back through 62
    assert "carried_credit_note_changed" in {w.code for w in prepared.warnings}

    # Reduced instead of voided: the carry follows the credit note down, not up.
    books.conn.execute("UPDATE documents SET is_void = 0 WHERE id = ?", (note,))
    books.conn.execute(
        "UPDATE document_vat_lines SET base_amount = '50.00', vat_amount = '10.50'"
        " WHERE document_id = ?",
        (note,),
    )
    reduced = prepare_return(books.conn, 2026, 4)
    assert reduced.carried_in == {"82": Decimal("50.00")}
    assert reduced.grids["82"] == Decimal("150.00")


def test_a_carry_absorbed_in_part_is_followed_to_the_end(books):
    note = books.doc(
        "credit_note_purchase_reversal", [("0.21", "80.00", "16.80", "82")], entity=books.supplier
    )
    _file(books)
    books.doc(
        "purchase_invoice",
        [("0.21", "50.00", "10.50", "82")],
        entity=books.supplier,
        on="2026-11-10",
    )
    q4 = _file(books, 4, refund=False, nihil=True, filed_on="2027-01-20")
    assert q4.unabsorbed == {"82": Decimal("30.00")}  # 50 of the 80 absorbed in Q4
    books.doc(
        "purchase_invoice",
        [("0.21", "100.00", "21.00", "82")],
        entity=books.supplier,
        on="2027-02-10",
    )
    assert prepare_return(books.conn, 2027, 1).grids["82"] == Decimal("70.00")
    books.conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", (note,))
    voided = prepare_return(books.conn, 2027, 1)
    assert voided.grids["82"] == Decimal("100.00")  # the 30.00 still carried is gone
    assert voided.carried_in == {}


def test_a_late_credit_note_received_is_never_time_barred(books):
    """A late credit note is not deduction_lapsed: its 63 is VAT to give back."""
    year, quarter = 2026, 3
    while (year, quarter) <= (2029, 4):
        _file(
            books,
            quarter,
            year=year,
            nihil=True if quarter == 4 else None,
            filed_on=f"{year + 1}-01-20" if quarter == 4 else f"{year}-{quarter * 3 + 1:02d}-20",
        )
        year, quarter = (year + 1, 1) if quarter == 4 else (year, quarter + 1)
    note = books.doc(
        "credit_note_purchase_reversal",
        [("0.21", "1000.00", "210.00", "82")],
        entity=books.supplier,
    )  # dated 2026-08-15, entered in 2030
    invoice = books.doc(
        "purchase_invoice", [("0.21", "300.00", "63.00", "82")], entity=books.supplier
    )  # same date: its deduction lapsed at the end of 2029
    books.doc(
        "purchase_invoice",
        [("0.21", "2000.00", "420.00", "82")],
        entity=books.supplier,
        on="2030-02-01",
    )
    prepared = prepare_return(books.conn, 2030, 1)
    assert prepared.grids["63"] == Decimal("210.00")
    assert prepared.grids["85"] == Decimal("1000.00")
    assert prepared.grids["82"] == Decimal("1000.00")  # 2000 - 1000
    codes = {(w.code, w.document_id) for w in prepared.warnings}
    assert ("late_document", note) in codes and ("deduction_lapsed", note) not in codes
    assert ("deduction_lapsed", invoice) in codes


def test_a_document_that_places_nothing_is_never_late(books):
    """A document that places nothing is not listed as late, nor warned about, in any quarter."""
    levy = books.doc("purchase_invoice", [("0", "50.00", "0", "TAX")], entity=books.supplier)
    books.doc("sale_invoice", [("0", "80.00", "0", "OTHER")], entity=books.customer)
    _file(books)
    q4 = prepare_return(books.conn, 2026, 4)
    assert q4.late_documents == []
    assert not {w.code for w in q4.warnings} & {"late_document", "late_sale"}
    # Once it places something, it is late like any document.
    books.conn.execute(
        "UPDATE document_vat_lines SET vat_rate = '0.21', vat_amount = '10.50',"
        " vat_grid_code = '82' WHERE document_id = ?",
        (levy,),
    )
    assert prepare_return(books.conn, 2026, 4).late_documents == [levy]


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
    seed.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', ?)",
        (SYNTHETIC_VAT,),
    )
    enable_vat_filing(seed, start="2026-Q3", basis="new", username="tester")
    b.doc("sale_invoice", [("0.21", "1000.00", "210.00", "03")])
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


def test_cli_prepare_export_and_record(connect, tmp_path):
    runner = CliRunner()
    prepared = runner.invoke(main, ["vat", "prepare", "--period", "2026-Q3"])
    assert prepared.exit_code == 0, prepared.output
    assert "to file by 2026-10-25" in prepared.output
    assert "Grid 71:       210.00" in prepared.output
    # The tests run after 25 October 2026: the quarter is overdue.
    late = "overdue: the return and its payment were due by 2026-10-25"
    assert late in prepared.output
    as_json = runner.invoke(main, ["vat", "prepare", "--period", "2026-Q3", "--json"])
    assert json.loads(as_json.stdout)["due_date"] == "2026-10-25"
    assert late in as_json.stderr

    out = tmp_path / "tva.xml"
    exported = runner.invoke(
        main,
        ["vat", "export-xml", "--period", "2026-Q3", "--output", str(out), "--username", "t"],
    )
    assert exported.exit_code == 0, exported.output
    assert out.read_bytes().startswith(b"<?xml")
    assert "--username <you>" in exported.output
    assert "! overdue: the return and its payment were due by 2026-10-25" in exported.output
    conn = connect()
    _exported_on(conn, "2026-10-21")  # handed out the morning it was filed
    conn.close()

    edited = tmp_path / "edited.xml"
    edited.write_bytes(out.read_bytes().replace(b"210.00", b"200.00"))
    refused = runner.invoke(
        main,
        [
            "vat", "record-filing", "--period", "2026-Q3", "--filed-on", "2026-10-21",
            "--xml", str(edited), "--username", "tester",
        ],
    )  # fmt: skip
    assert refused.exit_code != 0 and "edited by hand" in refused.output

    recorded = runner.invoke(
        main,
        [
            "vat", "record-filing", "--period", "2026-Q3", "--filed-on", "2026-10-21",
            "--reference", "REF-9", "--xml", str(out), "--username", "tester",
        ],
    )  # fmt: skip
    assert recorded.exit_code == 0, recorded.output
    filed = runner.invoke(main, ["vat", "prepare", "--period", "2026-Q3", "--json"])
    assert json.loads(filed.output)["filing"]["reference"] == "REF-9"


def _export_and_record_by_cli(runner, connect, out) -> None:
    """`vat export-xml`, then `vat record-filing` of 2026-Q3, filed on 2026-10-21."""
    export = ["vat", "export-xml", "--period", "2026-Q3", "--output", str(out), "--username", "t"]
    assert runner.invoke(main, export).exit_code == 0
    conn = connect()
    _exported_on(conn, "2026-10-21")
    conn.close()
    record = [
        "vat", "record-filing", "--period", "2026-Q3", "--xml", str(out),
        "--filed-on", "2026-10-21", "--username", "t",
    ]  # fmt: skip
    recorded = runner.invoke(main, record)
    assert recorded.exit_code == 0, recorded.output


def test_cli_vat_return_of_a_covered_quarter_is_the_prepared_one(connect, tmp_path):
    """`vat return` of a filed quarter shows the filed return, not a recomputation."""
    runner = CliRunner()
    out = tmp_path / "tva.xml"
    _export_and_record_by_cli(runner, connect, out)
    seed = connect()  # a sale of Q3 entered after the filing
    seed.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer,"
        " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat,"
        " source_file, addressee_entity_id) VALUES ('late', 'h-late', 'sale_invoice', 'X',"
        " 'N-late', '2026-08-20', '500.00', '105.00', '605.00', 'x.pdf',"
        " (SELECT CAST(value AS INTEGER) FROM company_info WHERE key = 'own_entity_id'))"
    )
    seed.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount,"
        " vat_grid_code) VALUES ('late', '0.21', '500.00', '105.00', '03')"
    )
    seed.commit()
    seed.close()

    filed = runner.invoke(main, ["vat", "return", "--period", "2026-Q3"]).output
    assert "filed on 2026-10-21" in filed
    assert "Grid 03:      1000.00" in filed and "1500.00" not in filed
    to_file = runner.invoke(main, ["vat", "return", "--period", "2026-Q4"]).output
    assert "Grid 03:       500.00" in to_file and "Grid 54:       105.00" in to_file
    assert "Grid 61:" not in to_file and "late_sale" in to_file
    assert to_file == runner.invoke(main, ["vat", "prepare", "--period", "2026-Q4"]).output


def test_api_export_and_record(connect):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as client:
        exported = client.get("/vat/export.xml?year=2026&quarter=3")
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith("application/xml")
        digest = hashlib.sha256(exported.content).hexdigest()
        stored = connect().execute("SELECT xml_sha256, exported_by FROM vat_exports").fetchall()
        assert [tuple(r) for r in stored] == [(digest, "system")]  # the download is stored
        conn = connect()
        _exported_on(conn, "2026-10-21")
        conn.close()
        assert client.get("/vat/export.xml?year=2026&quarter=3&refund=maybe").status_code == 400
        with_refund = client.post(
            "/vat/filings",
            json={"period": "2026-Q3", "filed_on": "2026-10-21", "xml_sha256": digest,
                  "refund": "no"},
        )  # fmt: skip
        assert with_refund.status_code == 400  # the choice is the exported file's
        not_exported = client.post(
            "/vat/filings",
            json={"period": "2026-Q3", "filed_on": "2026-10-21", "xml_sha256": "0" * 64},
        )
        assert not_exported.status_code == 400 and "edited by hand" in not_exported.text
        recorded = client.post(
            "/vat/filings",
            json={"period": "2026-Q3", "filed_on": "2026-10-21", "xml_sha256": digest},
        )
        assert recorded.status_code == 201, recorded.text
        assert recorded.json()["grids"]["71"] == "210.00"
        assert client.get("/vat/export.xml?year=2026&quarter=3").status_code == 409
        prepared = client.get("/vat/prepare?year=2026&quarter=3").json()
        assert prepared["filing"]["filed_on"] == "2026-10-21"


def test_api_submission_writers_are_for_a_superuser(connect, monkeypatch):
    """Roles are checked on API paths as well as on /dashboard paths."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    body = {
        "year": 2025,
        "period": 4,
        "period_type": "quarter",
        "submission_date": "2026-01-20",
        "grids": {"71": "10.00"},
    }
    import komptine.auth

    superuser = komptine.auth.is_superuser
    with TestClient(create_app()) as client:
        covered = client.post("/vat/submission", json={**body, "year": 2026, "period": 3})
        assert covered.status_code == 400 and "never imported" in covered.text
        monkeypatch.setattr("komptine.auth.is_superuser", lambda user: False)
        assert client.post("/vat/submission", json=body).status_code == 403
        assert client.patch("/vat/submission/2025/4", json={"71": "1.00"}).status_code == 403
        upload = client.post(
            "/vat/submissions/import-csv",
            files={"file": ("d.csv", b"Soci\xc3\xa9t\xc3\xa9;P\xc3\xa9riode\n", "text/csv")},
        )
        assert upload.status_code == 403
        monkeypatch.setattr("komptine.auth.is_superuser", superuser)
        assert client.post("/vat/submission", json=body).status_code == 201


def test_cli_and_api_end_komptines_filing(connect, tmp_path):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    runner = CliRunner()
    out = tmp_path / "tva.xml"
    _export_and_record_by_cli(runner, connect, out)
    end = ["vat", "end-filing", "--basis", "the accountant files", "--username", "t"]
    refused = runner.invoke(main, [*end, "--from", "2026-Q3"])
    assert refused.exit_code != 0 and "leaves Komptine no quarter" in refused.output
    ended = runner.invoke(main, [*end, "--from", "2026-Q4"])
    assert ended.exit_code == 0, ended.output
    assert "from 2026-Q3 to 2026-Q3" in ended.output
    assert "from 2026-Q4 they are filed outside Komptine" in ended.output
    shown = runner.invoke(main, ["vat", "filing-mode"]).output
    assert "from 2026-Q4 they are filed outside Komptine" in shown
    stop = ["vat", "disable-filing", "--basis", "x", "--username", "t"]
    assert "Nothing changed" in runner.invoke(main, stop).output

    with TestClient(create_app()) as client:
        mode = {"enabled": True, "start": "2026-Q3", "end": "2026-Q4"}
        assert client.get("/vat/filing-mode").json() == mode
        early = client.post("/vat/filing-mode/end", json={"from": "2026-Q3", "basis": "x"})
        assert early.status_code == 400
        moved = client.post("/vat/filing-mode/end", json={"from": "2027-Q1", "basis": "later"})
        assert moved.json() == mode | {"end": "2027-Q1"}
        assert client.get("/vat/prepare?year=2027&quarter=1").status_code == 409
        kept = client.request("DELETE", "/vat/filing-mode", json={"basis": "stop"})
        assert kept.json() == mode | {"end": "2027-Q1", "ended": None}
        back = client.post("/vat/filing-mode", json={"start": "2026-Q3", "basis": "it stays"})
        assert back.json() == mode | {"end": None}


# ---------------------------------------------------------------------------
# The display name in the file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reference"),
    [(None, "komptine2026Q3"), ("Exemple", "exemple2026Q3"), ("Compta Exemple", "compta_e2026Q3")],
)
def test_the_declarant_reference_carries_the_display_name(books, monkeypatch, name, reference):
    """The schema's DeclarantReference holds 14 characters: a long slug is cut to fit."""
    if name is None:
        monkeypatch.delenv("KOMPTINE_DISPLAY_NAME", raising=False)
    else:
        monkeypatch.setenv("KOMPTINE_DISPLAY_NAME", name)
    xml, _info = _render(books)
    declaration = ET.fromstring(xml).find(f"{{{VAT_NS}}}VATDeclaration")
    assert declaration.get("DeclarantReference") == reference
