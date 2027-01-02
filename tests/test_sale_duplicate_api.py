"""An own sale and a second file for it contribute output VAT only once."""

import datetime
import json
from contextlib import closing
from decimal import Decimal

import pytest

from komptine.documents import dedup_void, detect_duplicates, get_document, mark_duplicate
from komptine.entities import own_entity_id, resolve_or_create_entity
from komptine.exceptions import ValidationError
from komptine.matching import manual_match
from komptine.vat_filing import export_return, prepare_return
from tests import test_duplicate_rule as copies
from tests.test_duplicate_rule import FIRST, SECOND
from tests.test_open_items import _doc, _tx

client = copies.client
connect = copies.connect


@pytest.fixture
def books(connect, client):
    with closing(connect()) as conn:
        copies._enable_filing(conn)
        bank = client.post(
            "/bank/accounts",
            json={"iban": "BE-TEST", "account_code": "550", "currency": "EUR", "label": "Bank"},
        )
        assert bank.status_code == 200, bank.text
        yield conn


def _patch(client, file_id, **changes):
    response = client.patch(f"/documents/{file_id}", json=changes)
    assert response.status_code == 200, response.text


def _post(books, connect, client, file_id, number, *, whole=False, currency="EUR"):
    copies._store(connect, file_id)
    data = copies._sale_parsed(document_number=number, currency=currency)
    lines = data.pop("vat_lines")
    if whole:
        lines[0].update(base_amount="1000", vat_amount="210")
    response = client.post(
        "/documents", data={**data, "file_id": file_id, "vat_lines_json": json.dumps(lines)}
    )
    assert response.status_code == 201, response.text
    _patch(client, file_id, addressee_entity_id=own_entity_id(books))


def _pay(conn, file_id, day="2026-08-31"):
    tx = _tx(conn, day, "1210.00", get_document(conn, file_id).entity_id)
    manual_match(conn, tx, file_id, username="agent")
    conn.commit()


def _check_survivor(conn, original, copy):
    assert get_document(conn, original).duplicate_of is None
    assert get_document(conn, copy).duplicate_of == original
    assert conn.execute("SELECT document_id FROM allocations").fetchone()[0] == original
    result = prepare_return(conn, 2026, 3)
    assert not result.blockers
    assert result.grids["54"] == Decimal("210.00")


def test_post_paid_scan_then_numbered_copy_with_whole_euro_amounts(books, connect, client):
    _post(books, connect, client, FIRST, None)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A", whole=True)
    _check_survivor(books, FIRST, SECOND)
    detect_duplicates(books)
    _check_survivor(books, FIRST, SECOND)


@pytest.mark.parametrize("number", [None, "A"])
def test_equal_amounts_in_different_currencies_stay_distinct(books, connect, client, number):
    _post(books, connect, client, FIRST, number)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A", whole=True, currency="USD")
    assert get_document(books, SECOND).duplicate_of is None
    detect_duplicates(books)
    assert get_document(books, FIRST).duplicate_of is None
    assert get_document(books, SECOND).duplicate_of is None
    assert dedup_void(books, username="agent").voided == 0
    result = prepare_return(books, 2026, 3)
    assert {(b.code, b.document_id) for b in result.blockers} == {("fx", SECOND)}


def test_legacy_amount_spellings_match_before_and_after_scan(books, connect, client):
    """Old rows can still store 1210 beside 1210.00 after the API writer is fixed."""
    sale = copies._sale_parsed()
    customer, _ = resolve_or_create_entity(books, sale["supplier_or_customer"], role="customer")
    _doc(books, FIRST, "sale_invoice", customer.id, sale["document_date"], "1210", number=FIRST)
    _patch(client, FIRST, addressee_entity_id=own_entity_id(books))
    _post(books, connect, client, SECOND, "A")
    _pay(books, FIRST)
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_unnumbered_sale_duplicate" in {b.code for b in result.blockers}
    detect_duplicates(books)
    _check_survivor(books, FIRST, SECOND)

    # A new upload must also match the legacy original, even before another scan.
    third = "c" * 32
    _post(books, connect, client, third, "A")
    _check_survivor(books, FIRST, third)


def test_number_correction_keeps_later_payment_linked_original(books, connect, client):
    _post(books, connect, client, FIRST, None)
    _post(books, connect, client, SECOND, "A")
    _pay(books, SECOND)
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_unnumbered_sale_duplicate" in {b.code for b in result.blockers}

    _patch(client, FIRST, document_number="A")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_numbered_sale_duplicate" in {b.code for b in result.blockers}
    for _ in range(2):
        detect_duplicates(books)
        _check_survivor(books, SECOND, FIRST)
    assert dedup_void(books, username="agent").voided == 1
    assert get_document(books, FIRST).is_void
    _check_survivor(books, SECOND, FIRST)


def test_a_number_given_to_the_copy_of_an_unnumbered_sale_blocks_the_return(books, connect, client):
    """Two unnumbered sales, one marked the other's copy; the copy is given its own number."""
    _post(books, connect, client, FIRST, None)
    _post(books, connect, client, SECOND, None)
    assert get_document(books, SECOND).duplicate_of == FIRST

    _patch(client, SECOND, document_number="F-2")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_numbered_sale_duplicate" in {b.code for b in result.blockers}
    assert result.grids["54"] == Decimal("210.00")  # still one sale until it is decided

    # Scanned again, the unnumbered sale reads as a scan of F-2; numbered too, it is a sale.
    detect_duplicates(books)
    assert get_document(books, FIRST).duplicate_of == SECOND
    _patch(client, FIRST, document_number="F-1")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_numbered_sale_duplicate" in {b.code for b in result.blockers}
    detect_duplicates(books)
    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert result.grids["54"] == Decimal("420.00")


def test_the_numbered_twin_of_a_paid_unnumbered_sale_blocks_nothing(books, connect, client):
    """The scan keeps a payment-linked unnumbered original and marks its numbered twin."""
    _post(books, connect, client, FIRST, None)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A")
    assert get_document(books, SECOND).duplicate_of == FIRST

    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert result.grids["54"] == Decimal("210.00")


def test_two_numbers_on_the_copies_of_a_paid_unnumbered_sale_block_the_return(
    books, connect, client
):
    """The payment proves one sale. Copies carrying two numbers are two sales, or one wrong."""
    third = "c" * 32
    _post(books, connect, client, FIRST, None)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A")
    _post(books, connect, client, third, "A")
    assert get_document(books, SECOND).duplicate_of == FIRST
    assert get_document(books, third).duplicate_of == FIRST

    _patch(client, third, document_number="B")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_numbered_sale_duplicate" in {b.code for b in result.blockers}
    assert {b.document_id for b in result.blockers} == {SECOND, third}


def test_an_original_moved_to_another_quarter_releases_its_copy_or_blocks(books, connect, client):
    """A paid unnumbered August sale and its numbered copy; the original moved to October:
    the copy's mark no longer holds, and Q3 blocks until the duplicates are scanned again."""
    _post(books, connect, client, FIRST, None)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A")
    assert get_document(books, SECOND).duplicate_of == FIRST
    _patch(client, FIRST, document_date="2026-10-15")

    result = prepare_return(books, 2026, 3)
    (blocker,) = [b for b in result.blockers if b.code == "stale_duplicate"]
    assert blocker.document_id == SECOND and FIRST in str(blocker.message)
    assert result.grids.get("54", Decimal("0")) == Decimal("0.00")

    detect_duplicates(books)
    assert get_document(books, SECOND).duplicate_of is None
    result = prepare_return(books, 2026, 3)
    assert "stale_duplicate" not in {b.code for b in result.blockers}
    assert result.grids["54"] == Decimal("210.00")


def _exclude(client, file_id):
    response = client.patch(
        f"/documents/{file_id}",
        json={"not_invoice_or_assimilated": True, "not_invoice_reason": "a quote"},
    )
    assert response.status_code == 200, response.text


def test_a_quote_excluded_after_the_scan_blocks_its_copy_until_decided(books, connect, client):
    """A quote and its invoice, one day, one customer, one amount, neither numbered: the
    invoice is marked the quote's copy. Once the quote is marked as not an invoice, the 210.00
    of VAT on the invoice left the return (54 at 0.00, even after a new scan). The copy now
    blocks until a human decides: the scan cannot tell a second scan of the quote from the
    invoice it announced, and keeps the mark."""
    from komptine.documents import clear_duplicate_mark

    _post(books, connect, client, FIRST, None)
    _post(books, connect, client, SECOND, None)
    assert get_document(books, SECOND).duplicate_of == FIRST
    _exclude(client, FIRST)

    for _ in range(2):
        result = prepare_return(books, 2026, 3)
        (blocker,) = [b for b in result.blockers if b.code == "stale_duplicate"]
        assert blocker.document_id == SECOND and FIRST in str(blocker.message)
        with pytest.raises(ValidationError, match="has blockers"):
            export_return(
                books,
                2026,
                3,
                username="agent",
                refund=None,
                client_listing_nihil=None,
                today=datetime.date(2026, 10, 1),
            )
        detect_duplicates(books)
        books.commit()
        assert get_document(books, SECOND).duplicate_of == FIRST

    clear_duplicate_mark(books, SECOND, username="agent", reason="the invoice the quote announced")
    books.commit()
    detect_duplicates(books)  # an excluded quote is no original: the invoice stays live
    books.commit()
    assert get_document(books, SECOND).duplicate_of is None
    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert result.grids["54"] == Decimal("210.00")


def test_a_second_scan_of_an_excluded_quote_is_excluded_too(books, connect, client):
    """The quote excluded before its second scan arrives: the scan is marked its copy and
    blocks; the same paper, it is excluded too, and the return has nothing to declare."""
    _post(books, connect, client, FIRST, None)
    _exclude(client, FIRST)
    _post(books, connect, client, SECOND, None)
    assert get_document(books, SECOND).duplicate_of == FIRST
    assert "stale_duplicate" in {b.code for b in prepare_return(books, 2026, 3).blockers}

    _exclude(client, SECOND)
    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert result.grids.get("54", Decimal("0")) == Decimal("0")


def test_a_deliberate_mark_on_an_excluded_quote_stands(books, connect, client):
    """An audited mark is a decision: a second scan of the quote marked by hand blocks
    nothing."""
    from komptine.documents import clear_duplicate_mark, mark_duplicate

    _post(books, connect, client, FIRST, None)
    _post(books, connect, client, SECOND, None)
    _exclude(client, FIRST)
    clear_duplicate_mark(books, SECOND, username="agent", reason="to decide")
    mark_duplicate(books, SECOND, FIRST, username="agent", reason="a second scan of the quote")
    books.commit()

    assert "stale_duplicate" not in {b.code for b in prepare_return(books, 2026, 3).blockers}


def test_a_deliberate_mark_across_dates_stands(books, connect, client):
    """An audited mark is a decision: the return reads it as the human left it."""
    from komptine.documents import mark_duplicate

    _post(books, connect, client, FIRST, "A")
    _post(books, connect, client, SECOND, "A")
    detect_duplicates(books)
    _patch(client, FIRST, document_date="2026-09-20")
    detect_duplicates(books)
    assert get_document(books, SECOND).duplicate_of is None
    mark_duplicate(books, SECOND, FIRST, username="agent", reason="one sale, scanned twice")
    books.commit()

    result = prepare_return(books, 2026, 3)
    assert "stale_duplicate" not in {b.code for b in result.blockers}


def test_two_linked_copies_require_review_before_export(books, connect, client):
    _post(books, connect, client, FIRST, None)
    _post(books, connect, client, SECOND, "A")
    _pay(books, FIRST)
    _pay(books, SECOND, "2026-08-30")
    _patch(client, FIRST, document_number=" a ")
    detect_duplicates(books)
    assert dedup_void(books, username="agent").voided == 0
    assert books.execute("SELECT COUNT(*) FROM allocations").fetchone()[0] == 2
    with pytest.raises(ValidationError, match="has blockers"):
        export_return(
            books,
            2026,
            3,
            username="agent",
            refund=None,
            client_listing_nihil=None,
            today=datetime.date(2026, 10, 1),
        )


def test_correcting_paid_scan_to_distinct_number_releases_its_copy(books, connect, client):
    _post(books, connect, client, FIRST, None)
    _pay(books, FIRST)
    _post(books, connect, client, SECOND, "A")
    assert get_document(books, SECOND).duplicate_of == FIRST
    _post(books, connect, client, "c" * 32, "B")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_unnumbered_sale_duplicate" in {b.code for b in result.blockers}

    _patch(client, FIRST, document_number="C")
    result = prepare_return(books, 2026, 3)
    assert "ambiguous_numbered_sale_duplicate" in {b.code for b in result.blockers}
    detect_duplicates(books)
    assert get_document(books, SECOND).duplicate_of is None
    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert result.grids["54"] == Decimal("630.00")


def test_audited_number_mismatch_keeps_the_warning_without_blocking(books, connect, client):
    _post(books, connect, client, FIRST, "A")
    _post(books, connect, client, SECOND, "B")
    mark_duplicate(books, SECOND, FIRST, username="agent", reason="verified misread number")
    books.commit()
    detect_duplicates(books)
    result = prepare_return(books, 2026, 3)
    assert not result.blockers
    assert any(w.code == "duplicate" for w in result.warnings)
    assert result.grids["54"] == Decimal("210.00")
