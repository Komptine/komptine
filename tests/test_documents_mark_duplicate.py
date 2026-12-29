"""Tests for the manual near-duplicate marker (documents.mark_duplicate)."""

import sqlite3

import pytest

from komptine.documents import clear_duplicate_mark, mark_duplicate
from komptine.exceptions import ValidationError


def _conn():
    """In-memory DB with the minimum shape mark_duplicate touches."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE documents (id TEXT PRIMARY KEY, is_void INTEGER DEFAULT 0, "
        "duplicate_of TEXT, document_date TEXT, amount_incl_vat TEXT)"
    )
    conn.execute(
        "CREATE TABLE allocations (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "bank_transaction_id INTEGER, document_id TEXT, allocated_amount TEXT)"
    )
    conn.execute(
        "CREATE TABLE entry_document_links (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "entry_id INTEGER, document_id TEXT, allocated_amount TEXT, vat_date TEXT)"
    )
    conn.execute(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, "
        "action TEXT, entity_type TEXT, entity_id TEXT, changes TEXT, "
        "created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    # What says a year is locked: no year is, here.
    conn.execute("CREATE TABLE annual_filings (year INTEGER PRIMARY KEY, bnb_filed_at TEXT)")
    conn.execute("CREATE TABLE year_snapshots (year INTEGER, superseded_at TEXT)")
    conn.execute("CREATE TABLE closed_year_correction_active (token TEXT)")
    for doc_id, date in (("a" * 32, "2023-10-17"), ("b" * 32, "2023-10-18")):
        conn.execute(
            "INSERT INTO documents (id, document_date, amount_incl_vat) VALUES (?, ?, '2400.00')",
            (doc_id, date),
        )
    return conn


def _dup_of(conn, doc_id):
    return conn.execute("SELECT duplicate_of FROM documents WHERE id = ?", (doc_id,)).fetchone()[
        "duplicate_of"
    ]


def test_marks_copy_and_audits_with_reason():
    conn = _conn()
    changed = mark_duplicate(
        conn, "a" * 32, "b" * 32, username="tester", reason="same bon de commande BC-2023-1"
    )
    assert changed is True
    assert _dup_of(conn, "a" * 32) == "b" * 32
    assert _dup_of(conn, "b" * 32) is None  # the original is untouched
    row = conn.execute("SELECT username, action, entity_type, changes FROM audit_log").fetchone()
    assert (row["username"], row["action"], row["entity_type"]) == ("tester", "update", "document")
    assert "same bon de commande BC-2023-1" in row["changes"]


def test_copy_stays_live_never_voided():
    conn = _conn()
    mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="rescan")
    row = conn.execute("SELECT is_void FROM documents WHERE id = ?", ("a" * 32,)).fetchone()
    assert row[0] == 0


def test_refuses_self_reference():
    conn = _conn()
    with pytest.raises(ValidationError, match="cannot be a duplicate of itself"):
        mark_duplicate(conn, "a" * 32, "a" * 32, username="tester", reason="r")


def test_re_marking_the_same_original_is_a_no_op():
    """Idempotent: no second write, no second audit entry."""
    conn = _conn()
    mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="rescan")
    assert mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="rescan") is False
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1


def test_refuses_when_copy_carries_allocations():
    conn = _conn()
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (1, ?, '2400.00')",
        ("a" * 32,),
    )
    with pytest.raises(ValidationError, match="allocation"):
        mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="r")
    assert _dup_of(conn, "a" * 32) is None


def test_refuses_when_copy_is_linked_to_an_entry():
    """entry_document_links is the other way a copy funds a booking."""
    conn = _conn()
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date) "
        "VALUES (1, ?, '2400.00', '2023-10-17')",
        ("a" * 32,),
    )
    with pytest.raises(ValidationError, match="entry link"):
        mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="r")
    assert _dup_of(conn, "a" * 32) is None


def test_refuses_voided_original():
    conn = _conn()
    conn.execute("UPDATE documents SET is_void = 1 WHERE id = ?", ("b" * 32,))
    with pytest.raises(ValidationError, match="cannot be the survivor"):
        mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="r")


def test_refuses_original_that_is_itself_a_duplicate():
    conn = _conn()
    conn.execute("INSERT INTO documents (id, duplicate_of) VALUES (?, ?)", ("c" * 32, "a" * 32))
    with pytest.raises(ValidationError, match="itself marked as a duplicate"):
        mark_duplicate(conn, "b" * 32, "c" * 32, username="tester", reason="r")


def test_refuses_unknown_ids():
    conn = _conn()
    with pytest.raises(ValidationError, match="not found"):
        mark_duplicate(conn, "z" * 32, "b" * 32, username="tester", reason="r")
    with pytest.raises(ValidationError, match="not found"):
        mark_duplicate(conn, "a" * 32, "z" * 32, username="tester", reason="r")


@pytest.mark.parametrize(("username", "reason"), [("", "r"), ("tester", ""), (None, "r")])
def test_username_and_reason_required(username, reason):
    conn = _conn()
    with pytest.raises(ValidationError, match="requires a"):
        mark_duplicate(conn, "a" * 32, "b" * 32, username=username, reason=reason)
    assert _dup_of(conn, "a" * 32) is None


# --- clear_duplicate_mark (the audited undo) ---


def test_clear_duplicate_mark_clears_and_audits():
    conn = _conn()
    mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="same piece")
    changed = clear_duplicate_mark(conn, "a" * 32, username="tester", reason="wrong pair")
    assert changed is True
    assert _dup_of(conn, "a" * 32) is None
    rows = conn.execute("SELECT username, changes FROM audit_log ORDER BY id").fetchall()
    assert len(rows) == 2
    assert rows[-1]["username"] == "tester"
    assert "wrong pair" in rows[-1]["changes"]
    assert '"new": null' in rows[-1]["changes"]


def test_clear_duplicate_mark_noop_on_unmarked():
    conn = _conn()
    assert clear_duplicate_mark(conn, "a" * 32, username="tester", reason="r") is False
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_clear_duplicate_mark_unknown_document():
    conn = _conn()
    with pytest.raises(ValidationError, match="not found"):
        clear_duplicate_mark(conn, "z" * 32, username="tester", reason="r")


@pytest.mark.parametrize(("username", "reason"), [("", "r"), ("tester", ""), (None, "r")])
def test_clear_duplicate_mark_requires_identity(username, reason):
    conn = _conn()
    mark_duplicate(conn, "a" * 32, "b" * 32, username="tester", reason="same piece")
    with pytest.raises(ValidationError, match="requires a"):
        clear_duplicate_mark(conn, "a" * 32, username=username, reason=reason)
    assert _dup_of(conn, "a" * 32) == "b" * 32
