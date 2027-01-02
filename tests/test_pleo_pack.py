"""Tests for the Pleo pack importer (komptine import pleo-pack).

All DB access goes through a temp-file SQLite database (get_connection is
monkeypatched); the Anthropic client and R2 storage are mocked — no network,
no live DB, no LLM.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from komptine.db import init_db
from komptine.exceptions import ValidationError
from komptine.pleo_pack import receipt_number_of_filename, scan_pack
from komptine.utils import compute_md5

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

_PLEO_FIELDS = [
    "Date",
    "Receipt",
    "Text",
    "Amount",
    "Currency",
    "Orig. amount",
    "Orig. currency",
    "Source description",
    "Current balance",
]

GOOGLE_PDF = b"%PDF-1.4 google receipt"
AWS_PDF = b"%PDF-1.4 aws receipt"
OLDYEAR_PDF = b"%PDF-1.4 oldyear receipt"
BROKEN_PDF = b"%PDF-1.4 unreadable receipt"

# LLM parse results keyed by a marker inside the file bytes
_PARSES = {
    b"google": {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Google Cloud EMEA",
        "document_number": "GC-2026-001",
        "document_date": "2026-01-02",
        "amount_incl_vat": "207.00",
        "currency": "EUR",
        "vat_lines": [
            {"vat_rate": 0, "base_amount": "207.00", "vat_amount": 0, "vat_grid_code": "87"}
        ],
    },
    b"aws": {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Amazon Web Services",
        "document_number": "AWS-2026-001",
        "document_date": "2026-01-03",
        "amount_incl_vat": "2.80",
        "currency": "EUR",
        "vat_lines": [
            {"vat_rate": 0, "base_amount": "2.80", "vat_amount": 0, "vat_grid_code": "87"}
        ],
    },
    b"oldyear": {
        "document_type": "purchase_invoice",
        "supplier_or_customer": "Old Supplier",
        "document_number": "OLD-1",
        "document_date": "2024-12-30",
        "amount_incl_vat": "99.00",
        "currency": "EUR",
        "vat_lines": [
            {"vat_rate": 0, "base_amount": "99.00", "vat_amount": 0, "vat_grid_code": "87"}
        ],
    },
    # "unreadable": parse comes back incomplete (no amount) -> 422 skip
    b"unreadable": {
        "document_type": "purchase_invoice",
        "supplier_or_customer": None,
        "document_number": None,
        "document_date": None,
        "amount_incl_vat": None,
        "vat_lines": [],
    },
}


def _fake_parse(data, media_type, filename=None, **_kw):
    for marker, parsed in _PARSES.items():
        if marker in data:
            return {**parsed, "vat_lines": [dict(vl) for vl in parsed["vat_lines"]]}
    raise AssertionError(f"unexpected parse input: {data[:40]!r}")


def _make_factory(db_file: Path):
    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


@pytest.fixture
def pack_db(tmp_path, monkeypatch):
    """Temp-file DB with the Pleo account registered; get_connection patched."""
    db_file = tmp_path / "pack.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    init_db(conn)
    conn.execute("INSERT INTO accounts (code, label, account_type) VALUES ('5502','Pleo','asset')")
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('PLEO','EUR','5502')"
    )
    conn.commit()
    conn.close()

    factory = _make_factory(db_file)
    monkeypatch.setattr("komptine.db.get_connection", factory)
    monkeypatch.setattr("komptine.cli.get_connection", factory)
    # Keep any accidental fall-through from reaching production services
    for key in (
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "R2_ENDPOINT_URL",
        "R2_ACCESS_KEY_ID",
        "R2_SECRET_ACCESS_KEY",
        "R2_BUCKET_NAME",
    ):
        monkeypatch.delenv(key, raising=False)
    # entity resolution defaults to "auto", which probes for a local ollama
    # server and — if one happens to be running on the host — makes a real,
    # slow LLM call. Force it off so these tests are hermetic and fast
    # regardless of host state.
    monkeypatch.setenv("KOMPTINE_ENTITY_LLM", "off")
    return factory


@pytest.fixture
def mocked_services(monkeypatch):
    """Mock the Anthropic parse + R2 storage used by the attach flow."""
    uploads: dict[str, bytes] = {}

    def _fake_upload(file_id, data, filename, content_type=None):
        uploads[file_id] = data
        return file_id

    monkeypatch.setattr("komptine.docparse.is_docparse_configured", lambda: True)
    monkeypatch.setattr("komptine.docparse.parse_document", _fake_parse)
    monkeypatch.setattr("komptine.storage.is_configured", lambda: True)
    monkeypatch.setattr("komptine.storage.upload_file", _fake_upload)
    return uploads


def _write_pleo_xlsx(path: Path, rows: list[dict]) -> Path:
    from datetime import datetime

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Pleo export"
    ws.append(_PLEO_FIELDS)
    for row in rows:
        day, month, year = row["Date"].split(".")
        ws.append(
            [
                datetime(int(year), int(month), int(day), 8, 30),
                row["Receipt"],
                row.get("Text") or row["Source description"],
                float(row["Amount"]),
                "EUR",
                float(row["Amount"]),
                "EUR",
                row["Source description"],
                0.0,
            ]
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _row(date, receipt, amount, source):
    return {"Date": date, "Receipt": receipt, "Amount": amount, "Source description": source}


@pytest.fixture
def pack_dir(tmp_path) -> Path:
    """A pack: one export nested in an export_GENERIC_* subfolder + receipts."""
    pack = tmp_path / "pack"
    _write_pleo_xlsx(
        pack / "export_GENERIC_2026-04-01" / "statement.xlsx",
        [
            _row("02.01.2026", "2600001", "207.00", "GOOGLE*GSUITE"),
            _row("03.01.2026", "2600002", "2.80", "AWS EMEA"),
            _row("04.01.2026", "2600003", "15.54", "FLY.IO"),  # no receipt file
            _row("05.01.2026", "2600000", "-2000.00", "Wallet load"),  # shared number
            _row("06.01.2026", "2600000", "-500.00", "Wallet load"),
        ],
    )
    receipts = pack / "receipts"
    receipts.mkdir(parents=True)
    (receipts / "2600001 - google invoice.pdf").write_bytes(GOOGLE_PDF)
    (receipts / ".2600002 - aws.pdf").write_bytes(AWS_PDF)  # dot-prefixed hidden
    (receipts / "notes.txt").write_text("not a receipt")
    (pack / "desktop.ini").write_text("junk")
    return pack


def _q(factory, sql, params=()):
    conn = factory()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _invoke(args):
    from komptine.cli import main

    return CliRunner().invoke(main, args, catch_exceptions=False)


# ---------------------------------------------------------------------------
# Unit: receipt filename pairing + pack scanning
# ---------------------------------------------------------------------------


def test_receipt_number_of_filename():
    assert receipt_number_of_filename("0000001 - Exemple.pdf") == "0000001"
    assert receipt_number_of_filename("2500002.pdf") == "2500002"
    assert receipt_number_of_filename(".2600012 - hidden.pdf") == "2600012"  # strip dots
    assert receipt_number_of_filename("...2600012.pdf") == "2600012"
    assert receipt_number_of_filename("invoice-2026.pdf") is None
    assert receipt_number_of_filename("123.pdf") is None  # too short to be a number
    # The number must end at a digit boundary: 2500001x.pdf is a different number
    assert receipt_number_of_filename("25000012 - x.pdf") == "25000012"


def test_scan_pack_classifies_files(pack_dir):
    exports, receipts = scan_pack(pack_dir)
    assert [p.name for p in exports] == ["statement.xlsx"]  # found recursively
    names = {p.name for p in receipts}
    assert names == {"2600001 - google invoice.pdf", ".2600002 - aws.pdf"}


# ---------------------------------------------------------------------------
# CLI: import phase
# ---------------------------------------------------------------------------


def test_pleo_pack_import_only(pack_db, pack_dir):
    result = _invoke(["import", "pleo-pack", "--dir", str(pack_dir), "--bank-account", "PLEO"])
    assert result.exit_code == 0, result.output
    assert "5 inserted, 0 duplicates skipped" in result.output
    txs = _q(pack_db, "SELECT amount FROM bank_transactions")
    assert len(txs) == 5

    # Re-run: everything dedups on the content-hash bank_ref
    result = _invoke(["import", "pleo-pack", "--dir", str(pack_dir), "--bank-account", "PLEO"])
    assert result.exit_code == 0, result.output
    assert "0 inserted, 5 duplicates skipped" in result.output


def test_pleo_pack_dry_run_writes_nothing_and_calls_no_llm(pack_db, pack_dir, monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("LLM/storage must never be called in dry-run")

    monkeypatch.setattr("komptine.docparse.parse_document", _boom)
    monkeypatch.setattr("komptine.docparse.is_docparse_configured", _boom)
    monkeypatch.setattr("komptine.storage.upload_file", _boom)

    result = _invoke(
        [
            "import",
            "pleo-pack",
            "--dir",
            str(pack_dir),
            "--bank-account",
            "PLEO",
            "--attach-receipts",
            "--dry-run",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "DRY-RUN" in result.output
    assert "5 row(s), 0 already in DB" in result.output
    # The full pairing plan is printed
    assert "[ATTACH  ] 2600001" in result.output
    assert "[ATTACH  ] 2600002" in result.output
    assert "[SKIP    ] 2600000 — receipt number shared by 2 transactions" in result.output
    assert "[SKIP    ] 2600003 — no receipt file found" in result.output
    # ...and nothing was written
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM bank_transactions")[0]["n"] == 0
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM documents")[0]["n"] == 0
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM document_files")[0]["n"] == 0


# ---------------------------------------------------------------------------
# CLI: attach phase
# ---------------------------------------------------------------------------


def test_pleo_pack_attach_receipts(pack_db, pack_dir, mocked_services):
    # Pre-existing entity for the Google tx (linked on import via alias)
    conn = pack_db()
    conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Google', 'supplier')")
    google_id = conn.execute("SELECT id FROM entities WHERE name='Google'").fetchone()["id"]
    conn.execute(
        "INSERT INTO entity_aliases (entity_id, alias, source) VALUES (?, 'GOOGLE*GSUITE', 'bank')",
        (google_id,),
    )
    conn.commit()
    conn.close()

    result = _invoke(
        [
            "import",
            "pleo-pack",
            "--dir",
            str(pack_dir),
            "--bank-account",
            "PLEO",
            "--attach-receipts",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "[ATTACHED] 2600001" in result.output
    assert "[ATTACHED] 2600002" in result.output
    assert "2 attached, 2 skipped" in result.output

    # Documents created under their file hash, uploaded to (mock) R2
    google_doc = compute_md5(GOOGLE_PDF)
    aws_doc = compute_md5(AWS_PDF)
    assert google_doc in mocked_services
    assert aws_doc in mocked_services
    doc_rows = _q(pack_db, "SELECT id, entity_id, supplier_or_customer FROM documents")
    docs = {r["id"]: r for r in doc_rows}
    assert set(docs) == {google_doc, aws_doc}

    # Allocations link doc <-> tx with the EUR amount
    allocs = _q(
        pack_db,
        "SELECT a.document_id, a.allocated_amount, bt.counterparty_name, bt.entity_id "
        "FROM allocations a JOIN bank_transactions bt ON bt.id = a.bank_transaction_id",
    )
    by_doc = {r["document_id"]: r for r in allocs}
    assert by_doc[google_doc]["allocated_amount"] == "207.00"
    assert by_doc[aws_doc]["allocated_amount"] == "2.80"

    # Entity alignment: the tx entity (Google) wins over the parsed supplier...
    assert docs[google_doc]["entity_id"] == google_id
    # ...and a tx without an entity adopts the document's entity
    assert by_doc[aws_doc]["entity_id"] == docs[aws_doc]["entity_id"]
    assert docs[aws_doc]["entity_id"] is not None

    # Receipt filenames were stored dot-stripped
    files = {r["filename"] for r in _q(pack_db, "SELECT filename FROM document_files")}
    assert files == {"2600001 - google invoice.pdf", "2600002 - aws.pdf"}


def test_pleo_pack_attach_is_idempotent(pack_db, pack_dir, mocked_services):
    args = [
        "import",
        "pleo-pack",
        "--dir",
        str(pack_dir),
        "--bank-account",
        "PLEO",
        "--attach-receipts",
    ]
    first = _invoke(args)
    assert first.exit_code == 0, first.output
    assert "2 attached" in first.output

    second = _invoke(args)
    assert second.exit_code == 0, second.output
    assert "0 attached" in second.output
    assert "already has document(s) allocated" in second.output
    # No duplicate documents or allocations
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM documents")[0]["n"] == 2
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM allocations")[0]["n"] == 2


def test_pleo_pack_skips_incomplete_parse(pack_db, tmp_path, mocked_services):
    pack = tmp_path / "pack2"
    _write_pleo_xlsx(
        pack / "export.xlsx",
        [_row("07.01.2026", "2600007", "42.00", "MYSTERY SHOP")],
    )
    (pack / "receipts").mkdir()
    (pack / "receipts" / "2600007.pdf").write_bytes(BROKEN_PDF)

    result = _invoke(
        [
            "import",
            "pleo-pack",
            "--dir",
            str(pack),
            "--bank-account",
            "PLEO",
            "--attach-receipts",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "parse-and-create failed (422)" in result.output
    assert "0 attached, 1 skipped" in result.output
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM documents")[0]["n"] == 0
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM allocations")[0]["n"] == 0


def test_pleo_pack_skips_cross_year_bnb_filed(pack_db, tmp_path, mocked_services):
    """A receipt whose parsed document_date falls in a BNB-filed year is
    never allocated — flagged for manual review instead."""
    conn = pack_db()
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (2024, '2025-07-31T00:00:00', 'test')"
    )
    conn.commit()
    conn.close()

    pack = tmp_path / "pack3"
    _write_pleo_xlsx(
        pack / "export.xlsx",
        [_row("08.01.2026", "2600010", "99.00", "OLD SUPPLIER")],
    )
    (pack / "receipts").mkdir()
    (pack / "receipts" / "2600010.pdf").write_bytes(OLDYEAR_PDF)

    result = _invoke(
        [
            "import",
            "pleo-pack",
            "--dir",
            str(pack),
            "--bank-account",
            "PLEO",
            "--attach-receipts",
        ]
    )
    assert result.exit_code == 0, result.output
    assert "BNB-filed year 2024" in result.output
    assert "0 attached, 1 skipped" in result.output
    # The document exists (pending review) but was never allocated
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM documents")[0]["n"] == 1
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM allocations")[0]["n"] == 0


def _pack_of_a_june_company(
    factory, tmp_path, *, filed: int, paid: str, groups: str | None = None
) -> str:
    """Attach the receipt dated 2024-12-30 to its payment of ``paid``, for a company closing
    on 30 June whose exercise ``filed`` is BNB-filed (``groups``: its long exercises);
    returns the command's output."""
    from komptine.company import set_company

    conn = factory()
    set_company(conn, {"financial_year_end": "06-30"}, username="test", basis="art. 10")
    if groups is not None:
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', ?)", (groups,)
        )
    conn.execute(
        "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
        "VALUES (?, '2025-12-15T00:00:00', 'test')",
        (filed,),
    )
    # The payment is recognised as another entity than the one the receipt names.
    conn.execute(
        "INSERT INTO entities (id, name, entity_type) VALUES (901, 'Card merchant', 'supplier')"
    )
    conn.execute("INSERT INTO entity_aliases (entity_id, alias) VALUES (901, 'CARD MERCHANT')")
    conn.commit()
    conn.close()

    pack = tmp_path / "pack-june"
    _write_pleo_xlsx(pack / "export.xlsx", [_row(paid, "2600010", "99.00", "CARD MERCHANT")])
    (pack / "receipts").mkdir()
    (pack / "receipts" / "2600010.pdf").write_bytes(OLDYEAR_PDF)
    options = ["--dir", str(pack), "--bank-account", "PLEO", "--attach-receipts"]
    result = _invoke(["import", "pleo-pack", *options])
    assert result.exit_code == 0, result.output
    return result.output


def test_pleo_pack_attaches_within_an_exercise_across_31_december(
    pack_db, tmp_path, mocked_services
):
    """Closing on 30 June: December 2024 and January 2025 are both in exercise 2025, open."""
    output = _pack_of_a_june_company(pack_db, tmp_path, filed=2024, paid="05.01.2025")
    assert "1 attached, 0 skipped" in output
    assert _q(pack_db, "SELECT COUNT(*) AS n FROM allocations")[0]["n"] == 1


def test_pleo_pack_leaves_a_document_of_a_filed_exercise_as_it_is(
    pack_db, tmp_path, mocked_services
):
    """Exercise 2025 is filed, the payment is in exercise 2026: skipped before any write."""
    output = _pack_of_a_june_company(pack_db, tmp_path, filed=2025, paid="05.07.2025")
    assert "BNB-filed year 2025" in output and "0 attached, 1 skipped" in output
    assert "match failed" not in output


def test_pleo_pack_keeps_the_receipt_s_entity_when_its_match_is_refused(
    pack_db, tmp_path, mocked_services, monkeypatch
):
    """The match is refused after the receipt took the payment's entity: the entity
    change made for it goes with it."""
    import komptine.matching as matching

    def refused(*_args, **_kwargs):
        raise ValidationError("the year of this payment is closed")

    monkeypatch.setattr(matching, "manual_match", refused)
    output = _pack_of_a_june_company(pack_db, tmp_path, filed=2024, paid="05.01.2025")
    assert "match failed" in output and "0 attached, 1 skipped" in output
    rows = _q(pack_db, "SELECT entity_id FROM documents")
    assert rows and all(r["entity_id"] != 901 for r in rows)


def test_pleo_pack_leaves_a_document_of_a_deposited_long_exercise_s_first_year(
    pack_db, tmp_path, mocked_services
):
    """Exercises 2025 and 2026 are one, deposited under 2026: the receipt of exercise 2025
    is skipped before any write, its entity as it was."""
    output = _pack_of_a_june_company(
        pack_db, tmp_path, filed=2026, paid="05.07.2026", groups="[[2025, 2026]]"
    )
    assert "BNB-filed year 2025" in output and "0 attached, 1 skipped" in output
    rows = _q(pack_db, "SELECT entity_id FROM bank_transactions")
    assert [r["entity_id"] for r in rows] == [901]
    [doc] = _q(
        pack_db,
        "SELECT e.name FROM documents d JOIN entities e ON e.id = d.entity_id",
    )
    assert doc["name"] == "Old Supplier"


def test_pleo_pack_skips_hash_already_a_document(pack_db, tmp_path, mocked_services):
    """A receipt file whose hash is already a document is skipped, not re-parsed."""
    pack = tmp_path / "pack4"
    _write_pleo_xlsx(
        pack / "export.xlsx",
        [_row("02.01.2026", "2600001", "207.00", "GOOGLE*GSUITE")],
    )
    (pack / "receipts").mkdir()
    (pack / "receipts" / "2600001.pdf").write_bytes(GOOGLE_PDF)

    file_id = compute_md5(GOOGLE_PDF)
    conn = pack_db()
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) "
        "VALUES (?, 'ch', 'purchase_invoice', 'Exemple Cloud EMEA', 'GC-1', "
        "'2026-01-02', '207.00', '0', '207.00', 'EUR', 'google.pdf')",
        (file_id,),
    )
    conn.commit()
    conn.close()

    result = _invoke(
        [
            "import",
            "pleo-pack",
            "--dir",
            str(pack),
            "--bank-account",
            "PLEO",
            "--attach-receipts",
        ]
    )
    assert result.exit_code == 0, result.output
    assert f"file hash is already document {file_id}" in result.output
    assert "0 attached, 1 skipped" in result.output


def test_pleo_pack_unregistered_account_fails(pack_db, pack_dir):
    from komptine.exceptions import ValidationError

    with pytest.raises(ValidationError, match="No bank account registered"):
        _invoke(["import", "pleo-pack", "--dir", str(pack_dir), "--bank-account", "NOPE"])


# ---------------------------------------------------------------------------
# documents.parse_and_create_from_bytes (the refactored shared core)
# ---------------------------------------------------------------------------


def test_parse_and_create_from_bytes_unknown_file(pack_db, mocked_services):
    from komptine.documents import ParseAndCreateError, parse_and_create_from_bytes

    with pytest.raises(ParseAndCreateError) as exc_info:
        parse_and_create_from_bytes(
            pack_db, "deadbeef" * 4, company_name="Test", company_vat=None, data=GOOGLE_PDF
        )
    assert exc_info.value.status_code == 404


def test_parse_and_create_from_bytes_creates_document_then_409(pack_db, mocked_services):
    from komptine.documents import (
        ParseAndCreateError,
        create_document_file,
        parse_and_create_from_bytes,
    )

    file_id = compute_md5(GOOGLE_PDF)
    conn = pack_db()
    create_document_file(conn, file_id, "google.pdf", "application/pdf", len(GOOGLE_PDF))
    conn.close()

    result = parse_and_create_from_bytes(
        pack_db, file_id, company_name="Test", company_vat=None, data=GOOGLE_PDF
    )
    assert result["document_id"] == file_id
    assert result["entity_name"] == "Google Cloud EMEA"
    assert result["duplicate_of"] is None

    rows = _q(pack_db, "SELECT supplier_or_customer, amount_incl_vat FROM documents")
    assert len(rows) == 1
    assert rows[0]["supplier_or_customer"] == "Google Cloud EMEA"
    assert rows[0]["amount_incl_vat"] == "207.00"
    vat = _q(pack_db, "SELECT vat_grid_code FROM document_vat_lines")
    assert [r["vat_grid_code"] for r in vat] == ["87"]
    linked = _q(pack_db, "SELECT document_id FROM document_files WHERE id = ?", (file_id,))
    assert linked[0]["document_id"] == file_id

    with pytest.raises(ParseAndCreateError) as exc_info:
        parse_and_create_from_bytes(
            pack_db, file_id, company_name="Test", company_vat=None, data=GOOGLE_PDF
        )
    assert exc_info.value.status_code == 409
    assert "already" in exc_info.value.detail


def test_parse_and_create_stamps_import_batch(pack_db, mocked_services):
    # A caller can tag documents with a provenance batch
    # so a bulk auto-import stays distinguishable from hand-added docs.
    from komptine.documents import create_document_file, parse_and_create_from_bytes

    file_id = compute_md5(GOOGLE_PDF)
    conn = pack_db()
    create_document_file(conn, file_id, "google.pdf", "application/pdf", len(GOOGLE_PDF))
    conn.close()

    parse_and_create_from_bytes(
        pack_db,
        file_id,
        company_name="Test",
        company_vat=None,
        data=GOOGLE_PDF,
        import_batch="batch-1",
    )
    rows = _q(pack_db, "SELECT import_batch FROM documents WHERE id = ?", (file_id,))
    assert rows[0]["import_batch"] == "batch-1"


def test_parse_and_create_import_batch_defaults_null(pack_db, mocked_services):
    # The hand-driven parse-and-create path leaves import_batch unset (NULL),
    # so hand-curated documents remain untagged.
    from komptine.documents import create_document_file, parse_and_create_from_bytes

    file_id = compute_md5(GOOGLE_PDF)
    conn = pack_db()
    create_document_file(conn, file_id, "google.pdf", "application/pdf", len(GOOGLE_PDF))
    conn.close()

    parse_and_create_from_bytes(
        pack_db, file_id, company_name="Test", company_vat=None, data=GOOGLE_PDF
    )
    rows = _q(pack_db, "SELECT import_batch FROM documents WHERE id = ?", (file_id,))
    assert rows[0]["import_batch"] is None
