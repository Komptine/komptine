"""One duplicate rule on every path.

Duplicate detection means the same date, amount and polarity. The
reading paths (``create_document_from_parsed``), ``POST /documents`` and
``dedup_void`` all apply it: a credit note is never marked or voided as a copy of
its invoice, a shared structured communication alone marks no document, and two
files of one invoice created through the API are not both live.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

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


# --- own sales sequential numbering (art. 5 §1, 1° & art. 12 AR n° 1 CTVA) -----------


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


def _legacy_sale_copies(conn):
    """Two distinct sales and a copy, with an old automatic mark from before number checks."""
    _document(conn, "s1", "sale_invoice", day="2026-08-26")
    _document(conn, "s2", "sale_invoice", day="2026-08-26")
    _document(conn, "s2_copy", "sale_invoice", day="2026-08-26")
    conn.execute("UPDATE documents SET document_number = '2026-001' WHERE id = 's1'")
    conn.execute(
        "UPDATE documents SET document_number = '2026-002', duplicate_of = 's1' WHERE id = 's2'"
    )
    conn.execute("UPDATE documents SET document_number = '2026-002' WHERE id = 's2_copy'")
    conn.commit()


def test_detect_duplicates_clears_stale_auto_mark_on_distinct_numbered_sales(connect):
    """A stale auto-mark from before the number check is cleared on re-scan, while a
    same-number copy of the second invoice still points at the second invoice."""
    conn = connect()
    _legacy_sale_copies(conn)
    result = detect_duplicates(conn)
    conn.close()
    assert result.duplicates_cleared == 1
    assert result.duplicates_marked == 1
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2'") is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2_copy'") == "s2"


@pytest.mark.parametrize(
    ("kind", "period", "submitted", "grids", "locked"),
    [
        ("quarter", 3, "2026-10-20", {"54": "21.00"}, True),
        ("month", 8, "2026-09-20", {}, True),  # A dated nil return is filed.
        ("month", 7, "2026-08-20", {}, False),  # Same quarter, different month.
        ("quarter", 3, "", {}, False),  # Explicitly unfiled placeholder.
    ],
)
def test_rescan_respects_imported_vat_returns(
    connect, tmp_path, kind, period, submitted, grids, locked
):
    from komptine.vat import import_submission

    conn = connect()
    _legacy_sale_copies(conn)
    receipt = tmp_path / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "year": 2026,
                "period_type": kind,
                "period": period,
                "submission_date": submitted,
                "grids": grids,
            }
        ),
        encoding="utf-8",
    )
    import_submission(conn, receipt, username="marie")
    conn.commit()
    result = detect_duplicates(conn)
    conn.close()
    expected = (0, 0) if locked else (1, 1)
    assert (result.duplicates_cleared, result.duplicates_marked) == expected
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2'") == (
        "s1" if locked else None
    )
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's2_copy'") == (
        None if locked else "s2"
    )
    if locked:
        conn = connect()
        sweep = dedup_void(conn, username="marie")
        conn.close()
        assert sweep.voided == 0
        assert len(sweep.skipped) == 1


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


def test_scans_point_straight_to_the_numbered_sale_in_one_pass(connect):
    third = "c" * 32
    _read_sale(connect, FIRST, document_number=None)
    _read_sale(connect, SECOND, document_number=None)
    _read_sale(connect, third, document_number="A")
    conn = connect()
    detect_duplicates(conn)
    targets = dict(conn.execute("SELECT id, duplicate_of FROM documents"))
    assert targets == {FIRST: third, SECOND: third, third: None}
    repeat = detect_duplicates(conn)
    conn.close()
    assert (repeat.duplicates_cleared, repeat.duplicates_marked) == (0, 0)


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


def _enable_filing(conn):
    from komptine.company import set_company
    from komptine.vat_filing import enable_vat_filing

    set_company(
        conn,
        {
            "name": "Alpha Construct SRL",
            "vat_number": "BE0123456749",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="marie",
    )
    enable_vat_filing(conn, start="2026-Q3", basis="test company", username="marie")
    own_id = int(
        conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()[0]
    )
    conn.execute("UPDATE documents SET addressee_entity_id = ?", (own_id,))
    conn.commit()
    return own_id


def test_linked_unnumbered_sale_preserved_when_numbered_copy_arrives_later(connect):
    """Import order regression: importing an unnumbered PDF, matching its payment, then
    importing the numbered copy must preserve the payment-linked original and mark the
    numbered copy as duplicate so output VAT stays €210 (never €420) across rescans too."""
    from komptine.vat_filing import prepare_return

    scan1 = _read_sale(connect, FIRST, document_number=None)
    assert scan1["duplicate_of"] is None

    # Match scan1 to a bank payment
    conn = connect()
    conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('550', 'Banque', 'asset')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES ('BE68539007547034', 'EUR', '550', 'Main')"
    )
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, currency, bank_ref, tx_date, "
        "booking_date, amount, counterparty_name, account_code, import_batch) "
        "VALUES ('BE68539007547034', 'EUR', 'REF-LINK-1', '2026-08-26', '2026-08-26', "
        "'1210.00', 'Client Exemple SRL', '550', 'b1')"
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '1210.00')",
        (tx_id, FIRST),
    )
    conn.commit()
    conn.close()

    # Now import the numbered version of the same invoice
    numbered = _read_sale(connect, SECOND, document_number="2026-001")
    assert numbered["duplicate_of"] == FIRST
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", FIRST) is None

    # Rescanning keeps the payment-linked original and the duplicate flag intact
    conn = connect()
    res = detect_duplicates(conn)
    assert (res.duplicates_marked, res.duplicates_cleared) == (0, 0)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", FIRST) is None
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST

    # VAT return counts €210 once (not €420)
    _enable_filing(conn)
    prepared = prepare_return(conn, 2026, 3)
    conn.close()
    assert not prepared.blockers, prepared.blockers
    assert prepared.grids["54"] == Decimal("210.00")


def test_ambiguous_unnumbered_live_sale_blocks_vat_filing_until_resolved(connect):
    """When an unnumbered sale and a numbered sale of the same customer/date/amount are both
    live (e.g. imported unnumbered first without matching or rescanning, or linked alongside
    two distinct numbered invoices), vat_filing.prepare_return blocks before filing so output
    VAT can never silently double."""
    from komptine.vat_filing import prepare_return

    scan1 = _read_sale(connect, FIRST, document_number=None)
    numbered = _read_sale(connect, SECOND, document_number="2026-001")
    assert scan1["duplicate_of"] is None
    assert numbered["duplicate_of"] is None

    conn = connect()
    _enable_filing(conn)
    blocked = prepare_return(conn, 2026, 3)
    assert ("ambiguous_unnumbered_sale_duplicate", FIRST) in {
        (b.code, b.document_id) for b in blocked.blockers
    }

    # Rescanning resolves the unlinked unnumbered scan -> clean €210 return
    detect_duplicates(conn)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", FIRST) == SECOND
    clean = prepare_return(conn, 2026, 3)
    conn.close()
    assert not clean.blockers, clean.blockers
    assert clean.grids["54"] == Decimal("210.00")


def test_detect_duplicates_never_modifies_closed_bnb_or_vat_filed_periods(connect):
    """Filed-year integrity: detect_duplicates must neither clear nor mark documents in a
    closed/BNB-filed year or a filed VAT quarter."""
    conn = connect()
    # Two differently-numbered sales in 2024 with a pre-existing duplicate_of flag
    _document(conn, "s24_a", "sale_invoice", day="2024-06-15")
    _document(conn, "s24_b", "sale_invoice", day="2024-06-15")
    conn.execute("UPDATE documents SET document_number = '2024-001' WHERE id = 's24_a'")
    conn.execute(
        "UPDATE documents SET document_number = '2024-002', duplicate_of = 's24_a' "
        "WHERE id = 's24_b'"
    )
    # Mark 2024 as closed + BNB-filed
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, trial_balance_json, "
        "pnl_json, balance_sheet_json, vat_snapshots_json) "
        "VALUES (2024, '2025-03-01', 'marie', '[]', '{}', '{}', '{}')"
    )
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2024, '2025-05-01', 'marie')"
    )

    # Also two duplicates in a filed VAT quarter (2025-Q2)
    _document(conn, "s25_a", "sale_invoice", day="2025-05-10")
    _document(conn, "s25_b", "sale_invoice", day="2025-05-10")
    conn.execute("UPDATE documents SET document_number = '2025-001' WHERE id = 's25_a'")
    conn.execute("UPDATE documents SET document_number = '2025-001' WHERE id = 's25_b'")
    cur = conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 2, '2025-07-20', '{}')"
    )
    conn.execute(
        "INSERT INTO vat_filings (submission_id, period_type, year, period, xml_sha256, "
        "restitution, client_listing_nihil, filed_on, recorded_by) "
        "VALUES (?, 'quarter', 2025, 2, 'sha-2025q2', 0, 0, '2025-07-20', 'marie')",
        (cur.lastrowid,),
    )
    conn.commit()

    res = detect_duplicates(conn)
    conn.close()
    assert (res.duplicates_marked, res.duplicates_cleared) == (0, 0)
    # 2024 BNB-filed duplicate flag was NOT cleared
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's24_b'") == "s24_a"
    # 2025-Q2 VAT-filed live pair was NOT marked
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = 's25_b'") is None


def test_unicode_case_accents_and_whitespace_normalize_consistently(connect):
    """Number normalization: accented characters (É vs é, NFD vs NFC) and Unicode/internal
    whitespace (NBSP, tabs, extra spaces) must normalize identically across creation,
    detect_duplicates and dedup_void."""
    from komptine.documents import normalize_document_number

    assert normalize_document_number("FAC-É\u00a0001") == normalize_document_number("fac-é\t  001")
    assert normalize_document_number("F\u0065\u0301v-1") == normalize_document_number("FÉV-1")

    first = _read_sale(connect, FIRST, document_number="FAC-É\u00a0001")
    second = _read_sale(connect, SECOND, document_number="fac-é\t 001")
    assert first["duplicate_of"] is None
    assert second["duplicate_of"] == FIRST

    # Rescanning keeps the flag and dedup_void groups both copies
    conn = connect()
    res = detect_duplicates(conn)
    assert (res.duplicates_marked, res.duplicates_cleared) == (0, 0)
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST

    # Also check detect_duplicates & dedup_void on two initially-unflagged accented copies
    conn.execute("UPDATE documents SET duplicate_of = NULL WHERE id = ?", (SECOND,))
    conn.execute(
        "UPDATE documents SET document_number = 'F\u0065\u0301v-01' WHERE id = ?", (FIRST,)
    )
    conn.execute("UPDATE documents SET document_number = 'FÉV-01' WHERE id = ?", (SECOND,))
    conn.commit()

    res2 = detect_duplicates(conn)
    assert res2.duplicates_marked == 1
    assert _value(connect, "SELECT duplicate_of FROM documents WHERE id = ?", SECOND) == FIRST

    voided = dedup_void(conn, username="marie")
    conn.close()
    assert voided.voided == 1
    assert _value(connect, "SELECT is_void FROM documents WHERE id = ?", SECOND) == 1
