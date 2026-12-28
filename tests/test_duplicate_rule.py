"""One duplicate rule on every path.

Duplicate detection means the same date, amount and polarity. The
reading paths (``create_document_from_parsed``), ``POST /documents`` and
``dedup_void`` all apply it: a credit note is never marked or voided as a copy of
its invoice, a shared structured communication alone marks no document, and two
files of one invoice created through the API are not both live.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine.documents import (
    create_document_file,
    create_document_from_parsed,
    dedup_void,
    detect_duplicates,
)
from tests.dbtemplate import apply_schema

FIRST, SECOND = "a" * 32, "b" * 32
#: A synthetic structured communication, from the digits 0123456789.
OGM = "+++012/3456/78939+++"


@pytest.fixture
def connect(tmp_path, monkeypatch):
    """A company on a SQLite file; returns its connector."""
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Exemple SRL')")
    seed.commit()
    seed.close()
    for target in ("komptine.api.get_connection", "komptine.db.get_connection"):
        monkeypatch.setattr(target, _connect)
    return _connect


def _parsed(**overrides) -> dict:
    parsed = {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Alpha NV",
        "document_number": "F-1",
        "document_date": "2025-03-01",
        "amount_incl_vat": "121.00",
        "vat_lines": [
            {
                "vat_rate": "0.21",
                "base_amount": "100.00",
                "vat_amount": "21.00",
                "vat_grid_code": "82",
            }
        ],
    }
    parsed.update(overrides)
    return parsed


def _store(connect, file_id: str) -> None:
    conn = connect()
    create_document_file(conn, file_id, f"{file_id[:4]}.pdf", "application/pdf", 100)
    conn.commit()
    conn.close()


def _read(connect, file_id: str, **overrides) -> dict:
    """What every reading path does: the file is stored, then its parse becomes a document."""
    _store(connect, file_id)
    return create_document_from_parsed(
        connect, file_id, _parsed(**overrides), f"{file_id[:4]}.pdf", use_llm_fallback=False
    )


def _value(connect, sql: str, *params):
    conn = connect()
    try:
        row = conn.execute(sql, params).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# --- every reading path --------------------------------------------------------------


def test_a_shared_structured_comm_alone_is_not_a_duplicate(connect):
    """Insurers, telecoms, syndics and the tax office print one reference on every bill."""
    _read(connect, FIRST, structured_comm=OGM)
    second = _read(
        connect,
        SECOND,
        structured_comm=OGM,
        supplier_or_customer="Autre Nom SA",
        document_number="N-2",
        document_date="2025-04-15",
        amount_incl_vat="242.00",
        vat_lines=[
            {
                "vat_rate": "0.21",
                "base_amount": "200.00",
                "vat_amount": "42.00",
                "vat_grid_code": "82",
            }
        ],
    )
    assert second["duplicate_of"] is None


def test_a_credit_note_is_not_a_duplicate_of_its_invoice(connect):
    _read(connect, FIRST)
    credit_note = _read(
        connect, SECOND, document_type="credit_note_purchase_reversal", document_number="NC-1"
    )
    assert credit_note["duplicate_of"] is None


def test_the_same_date_amount_and_polarity_is_a_duplicate(connect):
    _read(connect, FIRST)
    assert _read(connect, SECOND, document_number="F-1 bis")["duplicate_of"] == FIRST


# --- POST /documents (an agent's create) ---------------------------------------------


@pytest.fixture
def client(connect, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _post(client, file_id: str):
    return client.post(
        "/documents",
        data={
            "file_id": file_id,
            "supplier_or_customer": "Alpha NV",
            "document_number": f"F-{file_id[:2]}",
            "document_date": "2025-03-01",
            "amount_incl_vat": "121.00",
            "vat_lines_json": (
                '[{"vat_rate": "0.21", "base_amount": "100.00", "vat_amount": "21.00", '
                '"vat_grid_code": "82"}]'
            ),
        },
    )


def test_two_files_of_one_invoice_through_the_api_mark_the_second(client, connect):
    _store(connect, FIRST)
    _store(connect, SECOND)
    first = _post(client, FIRST)
    assert first.status_code == 201, first.text
    assert first.json()["duplicate_of"] is None
    second = _post(client, SECOND)
    assert second.status_code == 201, second.text
    assert second.json()["duplicate_of"] == FIRST
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST


def test_the_same_file_twice_through_the_api_is_refused(client, connect):
    _store(connect, FIRST)
    assert _post(client, FIRST).status_code == 201
    again = _post(client, FIRST)
    assert again.status_code == 409
    assert "already exists" in again.json()["detail"]


# --- dedup_void ---------------------------------------------------------------------


def _document(conn, doc_id: str, document_type: str, day: str = "2025-03-01") -> None:
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES (?, ?, ?, 'Alpha NV', ?, ?, '100.00', '21.00', '121.00', 'x.pdf')",
        (doc_id, f"ch-{doc_id}", document_type, f"N-{doc_id}", day),
    )


def test_dedup_void_never_voids_a_credit_note_as_a_copy(connect):
    conn = connect()
    _document(conn, "inv", "purchase_invoice")
    _document(conn, "cn", "credit_note_purchase_reversal")
    conn.commit()
    result = dedup_void(conn, username="marie")
    conn.close()
    assert result.voided == 0
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 'cn'") == 0


def test_dedup_void_voids_the_copy_and_audits_that_copy(connect):
    conn = connect()
    _document(conn, "inv1", "purchase_invoice")
    _document(conn, "inv2", "purchase_invoice")
    conn.commit()
    result = dedup_void(conn, username="marie")
    conn.close()
    assert result.voided == 1
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 'inv2'") == 1
    assert (
        _value(
            connect,
            "SELECT username FROM audit_log WHERE action = 'void' AND entity_id = 'inv2'",
        )
        == "marie"
    )


def test_dedup_void_leaves_a_closed_years_copy(connect):
    conn = connect()
    _document(conn, "old1", "purchase_invoice", day="2024-06-30")
    _document(conn, "old2", "purchase_invoice", day="2024-06-30")
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) "
        "VALUES (2024, '2025-03-01T00:00:00', 'marie', '{}', '{}', '[]', '{}')"
    )
    conn.commit()
    result = dedup_void(conn, username="marie")
    conn.close()
    assert result.voided == 0
    assert [(s["id"], s["reason"]) for s in result.skipped] == [("old2", "year 2024 is closed")]
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 'old2'") == 0


# --- detect_duplicates ----------------------------------------------------------------


@pytest.mark.parametrize(
    "scan", ["/entities/recheck-links?dry_run=false", "/documents/detect-duplicates"]
)
def test_entity_recheck_preview_leaves_duplicate_flags_for_the_apply_step(client, connect, scan):
    conn = connect()
    _document(conn, FIRST, "purchase_invoice")
    _document(conn, SECOND, "purchase_invoice")
    conn.commit()
    conn.close()

    preview = client.post("/entities/recheck-links")
    assert preview.status_code == 200, preview.text
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) is None
    assert preview.json()["duplicates_marked"] == preview.json()["duplicates_cleared"] == 0

    applied = client.post(scan)
    assert applied.status_code == 200, applied.text
    assert applied.json()["duplicates_marked"] == 1
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST


def test_an_entry_linked_copy_is_never_marked(connect):
    from decimal import Decimal

    from komptine.journal import JournalEntryLine, create_journal_entry

    conn = connect()
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('6110', 'Frais', 'expense')"
    )
    conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('440', 'Fourn.', 'liability')"
    )
    _document(conn, "orig", "purchase_invoice")
    _document(conn, "linked", "purchase_invoice")
    entry_id = create_journal_entry(
        conn,
        "2025-03-01",
        "OD",
        "Facture",
        [
            JournalEntryLine("6110", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("440", Decimal("0"), Decimal("121.00")),
        ],
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (?, 'linked', '121.00', '2025-03-01')",
        (entry_id,),
    )
    conn.commit()
    detect_duplicates(conn)
    conn.commit()
    conn.close()
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 'linked'") is None


def test_a_copy_of_a_void_original_is_not_marked(connect):
    conn = connect()
    _document(conn, "gone", "purchase_invoice")
    _document(conn, "kept", "purchase_invoice")
    conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'gone'")
    conn.commit()
    detect_duplicates(conn)
    conn.commit()
    conn.close()
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 'kept'") is None


# --- own sales sequential numbering (art. 5 §1, 2° & art. 12 AR n° 1 CTVA) -----------


def _sale_parsed(**overrides) -> dict:
    parsed = {
        "document_type": "sale_invoice",
        "supplier_or_customer": "Gamma NV",
        "document_number": "2026-001",
        "document_date": "2026-08-26",
        "amount_incl_vat": "1210.00",
        "vat_lines": [
            {
                "vat_rate": "0.21",
                "base_amount": "1000.00",
                "vat_amount": "210.00",
                "vat_grid_code": "03",
            }
        ],
    }
    parsed.update(overrides)
    return parsed


def _read_sale(connect, file_id: str, **overrides) -> dict:
    _store(connect, file_id)
    return create_document_from_parsed(
        connect, file_id, _sale_parsed(**overrides), f"{file_id[:4]}.xml", use_llm_fallback=False
    )


def test_corrected_sale_invoice_same_day_different_number_is_not_a_duplicate(connect):
    """Invoice 2026-001, credit note CN-2026-001, corrected invoice 2026-002 on the same
    day for the same customer and amount: none is a duplicate."""
    third = "c" * 32
    inv1 = _read_sale(connect, FIRST, document_number="2026-001")
    cn = _read_sale(
        connect,
        SECOND,
        document_type="credit_note_sale_reversal",
        document_number="CN-2026-001",
    )
    inv2 = _read_sale(connect, third, document_number="2026-002")
    assert inv1["duplicate_of"] is None
    assert cn["duplicate_of"] is None
    assert inv2["duplicate_of"] is None

    conn = connect()
    result = detect_duplicates(conn)
    conn.close()
    assert (result.duplicates_marked, result.duplicates_cleared) == (0, 0)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", third) is None


def test_two_sales_with_same_number_are_still_duplicates(connect):
    """Same own sale imported twice (e.g. UBL + PDF) under the same number IS a duplicate."""
    _read_sale(connect, FIRST, document_number="2026-001")
    copy = _read_sale(connect, SECOND, document_number=" 2026-001 ")
    assert copy["duplicate_of"] == FIRST


def test_two_sale_credit_notes_with_different_numbers_are_not_duplicates(connect):
    first = _read_sale(
        connect, FIRST, document_type="credit_note_sale_reversal", document_number="CN-2026-001"
    )
    second = _read_sale(
        connect, SECOND, document_type="credit_note_sale_reversal", document_number="CN-2026-002"
    )
    assert first["duplicate_of"] is None
    assert second["duplicate_of"] is None


def test_sale_and_purchase_same_day_amount_are_not_duplicates(connect):
    _read(connect, FIRST, document_type="purchase_invoice", document_number="2026-001")
    sale = _read(connect, SECOND, document_type="sale_invoice", document_number="2026-001")
    assert sale["duplicate_of"] is None


def test_two_sales_through_api_with_different_numbers_are_not_duplicates(client, connect):
    _store(connect, FIRST)
    _store(connect, SECOND)
    for file_id, number in ((FIRST, "2026-001"), (SECOND, "2026-002")):
        resp = client.post(
            "/documents",
            data={
                "file_id": file_id,
                "document_type": "sale_invoice",
                "supplier_or_customer": "Gamma NV",
                "document_number": number,
                "document_date": "2026-08-26",
                "amount_incl_vat": "1210.00",
                "vat_lines_json": (
                    '[{"vat_rate": "0.21", "base_amount": "1000.00", "vat_amount": "210.00", '
                    '"vat_grid_code": "03"}]'
                ),
            },
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["duplicate_of"] is None


def test_detect_duplicates_clears_stale_auto_mark_on_distinct_numbered_sales(connect):
    """A stale auto-mark from before the number check is cleared on re-scan, while a
    same-number copy of the second invoice still points at the second invoice."""
    conn = connect()
    _document(conn, "s1", "sale_invoice", day="2026-08-26")
    _document(conn, "s2", "sale_invoice", day="2026-08-26")
    _document(conn, "s2_copy", "sale_invoice", day="2026-08-26")
    conn.execute("UPDATE documents SET document_number = '2026-001' WHERE id = 's1'")
    conn.execute(
        "UPDATE documents SET document_number = '2026-002', duplicate_of = 's1' WHERE id = 's2'"
    )
    conn.execute("UPDATE documents SET document_number = '2026-002' WHERE id = 's2_copy'")
    conn.commit()

    result = detect_duplicates(conn)
    conn.close()
    assert result.duplicates_cleared == 1
    assert result.duplicates_marked == 1
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2'") is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2_copy'") == "s2"


def test_dedup_void_never_voids_distinct_numbered_sales(connect):
    conn = connect()
    _document(conn, "s1", "sale_invoice", day="2026-08-26")
    _document(conn, "s2", "sale_invoice", day="2026-08-26")
    _document(conn, "s2_copy", "sale_invoice", day="2026-08-26")
    conn.execute("UPDATE documents SET document_number = '2026-001' WHERE id = 's1'")
    conn.execute("UPDATE documents SET document_number = '2026-002' WHERE id = 's2'")
    conn.execute("UPDATE documents SET document_number = '2026-002' WHERE id = 's2_copy'")
    conn.commit()

    result = dedup_void(conn, username="marie")
    conn.close()
    assert result.voided == 1
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 's1'") == 0
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 's2'") == 0
    assert _value(connect, "SELECT is_void FROM documents WHERE id = 's2_copy'") == 1
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2_copy'") == "s2"


def test_unnumbered_sale_scans_with_hash_placeholders_are_duplicates(connect, client):
    """Two scans of one unnumbered sale (stored with file-hash placeholder document_number)
    must still be detected as duplicates on create, API POST, detect_duplicates and dedup_void."""
    first = _read_sale(connect, FIRST, document_number=None)
    second = _read_sale(connect, SECOND, document_number=None)
    assert first["duplicate_of"] is None
    assert second["duplicate_of"] == FIRST

    # Re-scanning keeps the duplicate flag even though document_number holds each file's hash.
    conn = connect()
    res = detect_duplicates(conn)
    assert (res.duplicates_marked, res.duplicates_cleared) == (0, 0)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST

    # dedup_void also groups two unnumbered hash-placeholder sales together.
    voided = dedup_void(conn, username="marie")
    conn.close()
    assert voided.voided == 1
    assert _value(connect, "SELECT is_void FROM documents WHERE id = ?", SECOND) == 1

    # Same through POST /documents when document_number is omitted.
    third, fourth = "c" * 32, "d" * 32
    _store(connect, third)
    _store(connect, fourth)
    payload = {
        "document_type": "sale_invoice",
        "supplier_or_customer": "Delta NV",
        "document_date": "2026-08-26",
        "amount_incl_vat": "1210.00",
        "vat_lines_json": (
            '[{"vat_rate": "0.21", "base_amount": "1000.00", "vat_amount": "210.00", '
            '"vat_grid_code": "03"}]'
        ),
    }
    r1 = client.post("/documents", data={"file_id": third, **payload})
    r2 = client.post("/documents", data={"file_id": fourth, **payload})
    assert r1.status_code == 201 and r1.json()["duplicate_of"] is None
    assert r2.status_code == 201 and r2.json()["duplicate_of"] == third


def test_blank_numbered_duplicate_never_bridges_two_numbered_sales(connect):
    """A blank-numbered (or hash-placeholder) duplicate sitting between or before two
    legitimately numbered sales must never mark the second numbered sale as a duplicate."""
    third = "c" * 32
    inv1 = _read_sale(connect, FIRST, document_number="2026-001")
    blank = _read_sale(connect, SECOND, document_number=None)
    inv2 = _read_sale(connect, third, document_number="2026-002")
    assert inv1["duplicate_of"] is None
    assert blank["duplicate_of"] == FIRST
    assert inv2["duplicate_of"] is None

    conn = connect()
    res = detect_duplicates(conn)
    conn.close()
    assert (res.duplicates_marked, res.duplicates_cleared) == (0, 0)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", FIRST) is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", third) is None


def test_earlier_blank_sale_never_swallows_two_numbered_sales_on_rescan(connect):
    """Even when an unnumbered scan was inserted before two numbered sales, detect_duplicates
    marks the unnumbered scan and leaves both numbered sales live."""
    conn = connect()
    _document(conn, "blank", "sale_invoice", day="2026-08-26")
    _document(conn, "s1", "sale_invoice", day="2026-08-26")
    _document(conn, "s2", "sale_invoice", day="2026-08-26")
    conn.execute("UPDATE documents SET document_number = 'blank' WHERE id = 'blank'")
    conn.execute("UPDATE documents SET document_number = '2026-001' WHERE id = 's1'")
    conn.execute("UPDATE documents SET document_number = '2026-002' WHERE id = 's2'")
    conn.commit()

    detect_duplicates(conn)
    conn.close()
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's1'") is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2'") is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 'blank'") == "s1"
