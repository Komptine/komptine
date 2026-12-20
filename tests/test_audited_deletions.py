"""Deleting a file, an accrual or a legacy VAT entry leaves its audit row.

Each of these writers used to keep no trace: a stored file vanished with no
author or reason, an accrual pair landed in ``entry_deletions`` with
``deleted_by`` NULL, and ``POST /journal/recalculate-vat`` deleted and rebooked
entries anonymously. The rows are read back from a fresh connection, so a row
written after the last commit would not be found.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from tests.dbtemplate import apply_schema

PDF_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def connect(tmp_path, monkeypatch):
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.commit()
    seed.close()
    for target in (
        "komptine.db.get_connection",
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
    ):
        monkeypatch.setattr(target, _connect, raising=False)
    return _connect


@pytest.fixture
def storage(monkeypatch):
    """Storage that is configured and records what it is asked to delete."""
    deleted: list[str] = []
    monkeypatch.setattr("komptine.storage.is_configured", lambda: True)
    monkeypatch.setattr("komptine.storage.delete_file", deleted.append)
    return deleted


@pytest.fixture
def client(connect, storage, monkeypatch):
    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def _rows(connect, sql: str, params: tuple = ()) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _audit(connect, entity_type: str) -> list[dict]:
    rows = _rows(
        connect,
        "SELECT username, action, entity_id, changes FROM audit_log "
        "WHERE entity_type = ? ORDER BY id",
        (entity_type,),
    )
    for r in rows:
        r["changes"] = json.loads(r["changes"]) if r["changes"] else None
    return rows


def _seed_document_with_file(connect, *, document_date: str = "2025-03-10") -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file) VALUES ('doc1', 'c1', 'purchase_invoice', 'Alpha NV', "
        "'F-1', ?, '100.00', '21.00', '121.00', 'EUR', 'f.pdf')",
        (document_date,),
    )
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES (?, 'f.pdf', 'application/pdf', 10, 'doc1')",
        (PDF_ID,),
    )
    conn.execute("UPDATE documents SET file_key = ? WHERE id = 'doc1'", (PDF_ID,))
    conn.commit()
    conn.close()


def _close_year(connect, year: int) -> None:
    conn = connect()
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, "
        "pnl_json, trial_balance_json, vat_snapshots_json) "
        "VALUES (?, '2026-04-01', 'tester', '{}', '{}', '{}', '{}')",
        (year,),
    )
    conn.commit()
    conn.close()


# --- deleting a stored file ----------------------------------------------------


def test_a_file_deletion_needs_a_reason_and_leaves_both_in_place(client, connect, storage):
    _seed_document_with_file(connect)
    for body in (None, {"reason": "  "}):
        response = client.request("DELETE", f"/files/{PDF_ID}", json=body)
        assert response.status_code == 400, response.text
    assert storage == []
    assert _rows(connect, "SELECT id FROM document_files") == [{"id": PDF_ID}]


def test_a_file_deletion_is_audited_on_the_file_and_its_document(client, connect, storage):
    _seed_document_with_file(connect)
    response = client.request("DELETE", f"/files/{PDF_ID}", json={"reason": "wrong upload"})
    assert response.status_code == 200, response.text

    assert storage == [PDF_ID]
    assert _rows(connect, "SELECT id FROM document_files") == []
    assert _rows(connect, "SELECT file_key FROM documents") == [{"file_key": ""}]
    [on_file] = _audit(connect, "document_file")
    assert on_file["action"] == "file_delete"
    assert on_file["username"] == "system"
    assert on_file["changes"]["reason"] == "wrong upload"
    assert on_file["changes"]["file"]["old"]["document_id"] == "doc1"
    [on_doc] = _audit(connect, "document")
    assert (on_doc["entity_id"], on_doc["changes"]["file_key"]) == (
        "doc1",
        {"old": PDF_ID, "new": ""},
    )


def test_the_document_route_deletes_the_same_way(client, connect, storage):
    _seed_document_with_file(connect)
    assert client.request("DELETE", "/documents/doc1/file", json={}).status_code == 400
    response = client.request("DELETE", "/documents/doc1/file", json={"reason": "duplicate scan"})
    assert response.status_code == 200, response.text
    assert storage == [PDF_ID]
    assert [r["action"] for r in _audit(connect, "document")] == ["file_delete"]


def test_a_closed_year_keeps_its_evidence(client, connect, storage):
    _seed_document_with_file(connect, document_date="2024-11-05")
    _close_year(connect, 2024)
    response = client.request("DELETE", f"/files/{PDF_ID}", json={"reason": "tidy up"})
    assert response.status_code == 400
    assert "closed year 2024" in response.json()["detail"]
    assert storage == []
    assert _rows(connect, "SELECT file_key FROM documents") == [{"file_key": PDF_ID}]
    assert _audit(connect, "document_file") == []


def test_storage_failing_after_the_commit_leaves_no_dangling_record(connect, monkeypatch):
    """The record goes first: a storage error leaves orphan bytes, never a record
    whose file is gone."""
    from komptine.api import create_app

    _seed_document_with_file(connect)
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.storage.is_configured", lambda: True)

    def _unreachable(_key):
        raise OSError("storage unreachable")

    monkeypatch.setattr("komptine.storage.delete_file", _unreachable)
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        response = c.request("DELETE", f"/files/{PDF_ID}", json={"reason": "wrong upload"})
    assert response.status_code == 500
    assert _rows(connect, "SELECT id FROM document_files") == []
    assert [r["action"] for r in _audit(connect, "document_file")] == ["file_delete"]


def test_a_stale_link_keeps_the_documents_current_file(connect):
    """A file once linked to a document whose file is now another one: deleting the
    old file leaves the document's current file alone."""
    from komptine.documents import delete_document_file

    _seed_document_with_file(connect)
    conn = connect()
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES ('f' || substr(?, 2), 'new.pdf', 'application/pdf', 10, 'doc1')",
        (PDF_ID,),
    )
    newer = "f" + PDF_ID[1:]
    conn.execute("UPDATE documents SET file_key = ? WHERE id = 'doc1'", (newer,))
    conn.commit()
    delete_document_file(conn, PDF_ID, username="tester", reason="superseded scan")
    conn.close()
    assert _rows(connect, "SELECT file_key FROM documents") == [{"file_key": newer}]
    assert _audit(connect, "document") == []


def test_a_stale_link_in_a_closed_year_lets_the_old_file_go(connect):
    """The year was closed on the document's current file: a superseded scan still
    linked to the document is not that evidence, and may go."""
    from komptine.documents import delete_document_file
    from komptine.exceptions import ValidationError

    _seed_document_with_file(connect, document_date="2024-11-05")
    newer = "f" + PDF_ID[1:]
    conn = connect()
    conn.execute(
        "INSERT INTO document_files (id, filename, content_type, file_size, document_id) "
        "VALUES (?, 'new.pdf', 'application/pdf', 10, 'doc1')",
        (newer,),
    )
    conn.execute("UPDATE documents SET file_key = ? WHERE id = 'doc1'", (newer,))
    conn.commit()
    conn.close()
    _close_year(connect, 2024)

    conn = connect()
    delete_document_file(conn, PDF_ID, username="tester", reason="superseded scan")
    assert _rows(connect, "SELECT id FROM document_files") == [{"id": newer}]
    assert _rows(connect, "SELECT file_key FROM documents") == [{"file_key": newer}]
    with pytest.raises(ValidationError, match="closed year 2024"):
        delete_document_file(conn, newer, username="tester", reason="tidy up")
    conn.close()


def test_the_cli_asks_who_and_why(connect, storage, monkeypatch):
    from komptine.cli import main

    _seed_document_with_file(connect)
    monkeypatch.setattr("komptine.cli.get_connection", connect, raising=False)
    runner = CliRunner()
    missing = runner.invoke(main, ["file", "delete", PDF_ID])
    assert missing.exit_code != 0
    assert "--username" in missing.output
    done = runner.invoke(
        main, ["file", "delete", PDF_ID, "--username", "jean", "--reason", "wrong upload"]
    )
    assert done.exit_code == 0, done.output
    assert storage == [PDF_ID]
    assert [r["username"] for r in _audit(connect, "document_file")] == ["jean"]


# --- accruals -------------------------------------------------------------------


def _seed_expense(connect) -> int:
    from komptine.accounts import add_account
    from komptine.journal import JournalEntryLine, create_journal_entry

    conn = connect()
    for code, label, kind in (
        ("490", "Charges à reporter", "asset"),
        ("5500", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
    ):
        add_account(conn, code, label, kind)
    conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, currency, tx_date, booking_date, "
        "amount, counterparty_name, account_code, import_batch) VALUES (1, 'BE00TEST', "
        "'EUR', '2025-06-15', '2025-06-15', '-1000.00', 'Beta SRL', '5500', 'test')"
    )
    create_journal_entry(
        conn,
        "2025-06-15",
        "ACH",
        "Maintenance contract",
        [
            JournalEntryLine("6110", Decimal("1000"), Decimal("0")),
            JournalEntryLine("5500", Decimal("0"), Decimal("1000")),
        ],
        bank_transaction_id=1,
    )
    conn.commit()
    conn.close()
    return 1


def test_an_accrual_is_audited_from_creation_to_deletion(client, connect):
    tx_id = _seed_expense(connect)
    body = {"bank_transaction_id": tx_id, "direction": "forward", "percentage": "50"}
    assert client.post("/accruals", json=body).status_code == 400  # no reason
    created = client.post("/accruals", json={**body, "reason": "contract runs to June 2026"})
    assert created.status_code == 200, created.text
    accrual = created.json()

    for body in (None, {"reason": ""}):
        refused = client.request("DELETE", f"/accruals/{accrual['id']}", json=body)
        assert refused.status_code == 400
    deleted = client.request(
        "DELETE", f"/accruals/{accrual['id']}", json={"reason": "contract cancelled"}
    )
    assert deleted.status_code == 200, deleted.text

    create_row, delete_row = _audit(connect, "accrual")
    assert (create_row["action"], create_row["username"]) == ("create", "system")
    assert create_row["changes"]["accrual"]["new"]["amount"] == "500.00"
    assert create_row["changes"]["reason"] == "contract runs to June 2026"
    assert delete_row["action"] == "delete"
    assert delete_row["changes"]["reason"] == "contract cancelled"
    assert delete_row["changes"]["accrual"]["old"]["entry_id_source"] == accrual["entry_id_source"]
    deletions = _rows(
        connect, "SELECT original_entry_id, reason, deleted_by FROM entry_deletions ORDER BY id"
    )
    assert {d["original_entry_id"] for d in deletions} == {
        accrual["entry_id_source"],
        accrual["entry_id_target"],
    }
    for d in deletions:
        assert d["deleted_by"] == "system"
        assert d["reason"].endswith("contract cancelled")


def test_the_accrual_writers_refuse_an_anonymous_change(connect):
    from komptine.exceptions import KomptineError
    from komptine.year_close import create_accrual, delete_accrual

    tx_id = _seed_expense(connect)
    conn = connect()
    with pytest.raises(KomptineError, match="username"):
        create_accrual(conn, tx_id, "forward", Decimal("50"), username=" ", reason="cover period")
    with pytest.raises(KomptineError, match="reason"):
        create_accrual(conn, tx_id, "forward", Decimal("50"), username="jean", reason=" ")
    accrual = create_accrual(
        conn, tx_id, "forward", Decimal("50"), username="jean", reason="cover period"
    )
    with pytest.raises(KomptineError, match="reason"):
        delete_accrual(conn, accrual["id"], username="jean", reason="")
    assert conn.execute("SELECT COUNT(*) FROM accruals").fetchone()[0] == 1
    conn.close()


# --- POST /journal/recalculate-vat --------------------------------------------


def test_recalculate_vat_records_who_rebooked_each_entry(client, connect):
    from komptine.accounts import add_account
    from komptine.journal import JournalEntryLine, create_journal_entry

    tx_id = _seed_expense(connect)
    conn = connect()
    add_account(conn, "411", "TVA à récupérer", "asset")
    old_id = conn.execute(
        "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (tx_id,)
    ).fetchone()["id"]
    conn.execute("DELETE FROM journal_entry_lines WHERE entry_id = ?", (old_id,))
    conn.execute("DELETE FROM journal_entries WHERE id = ?", (old_id,))
    legacy_id = create_journal_entry(
        conn,
        "2025-06-15",
        "FIN",
        "Legacy split",
        [
            JournalEntryLine("6110", Decimal("826.45"), Decimal("0")),
            JournalEntryLine("411", Decimal("173.55"), Decimal("0")),
            JournalEntryLine("5500", Decimal("0"), Decimal("1000")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()
    conn.close()

    response = client.post("/journal/recalculate-vat")
    assert response.status_code == 200, response.text
    [detail] = response.json()["details"]

    [deletion] = _rows(connect, "SELECT original_entry_id, deleted_by FROM entry_deletions")
    assert deletion == {"original_entry_id": legacy_id, "deleted_by": "system"}
    [rebook] = _audit(connect, "journal_entry")
    assert rebook["action"] == "rebook"
    assert rebook["changes"]["entry_id"] == {"old": legacy_id, "new": detail["new_entry_id"]}


def test_the_year_end_page_asks_why_for_both_accrual_buttons(client):
    """The page's own buttons call the routes above: they must send the reason."""
    page = client.get("/dashboard/year-end?year=2025")
    assert page.status_code == 200, page.text
    html = page.text
    assert 'id="acc-reason"' in html
    assert "percentage: pct, reason: reason" in html
    delete_call = html[html.index("function deleteAccrual") :]
    assert "body: JSON.stringify({reason: reason})" in delete_call[: delete_call.index("/* ──")]
