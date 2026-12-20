"""Tests for the audited doc_not_required (document N/A) flag setter."""

import sqlite3

import pytest

from komptine.bank import set_doc_not_required
from komptine.exceptions import ValidationError


def _conn():
    """In-memory DB with the minimum shape the setter touches."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE bank_transactions (id INTEGER PRIMARY KEY, "
        "doc_not_required INTEGER DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, "
        "action TEXT, entity_type TEXT, entity_id TEXT, changes TEXT, "
        "created_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.execute("INSERT INTO bank_transactions (id, doc_not_required) VALUES (1, 0)")
    return conn


def _flag(conn, tx_id=1):
    return conn.execute(
        "SELECT doc_not_required FROM bank_transactions WHERE id = ?", (tx_id,)
    ).fetchone()["doc_not_required"]


def test_sets_flag_and_audits_with_reason():
    conn = _conn()
    changed = set_doc_not_required(
        conn, 1, value=True, username="tester", reason="card fee below de-minimis"
    )
    assert changed is True
    assert _flag(conn) == 1
    row = conn.execute("SELECT username, action, entity_type, changes FROM audit_log").fetchone()
    assert row["username"] == "tester"
    assert row["action"] == "update"
    assert row["entity_type"] == "bank_transaction"
    assert "card fee below de-minimis" in row["changes"]
    assert '"new": 1' in row["changes"] or '"new": true' in row["changes"].lower()


def test_username_and_reason_are_stripped():
    """Shared validator: the audit entry records the trimmed pair."""
    conn = _conn()
    set_doc_not_required(conn, 1, value=True, username="  tester  ", reason="  de-minimis  ")
    row = conn.execute("SELECT username, changes FROM audit_log").fetchone()
    assert row["username"] == "tester"
    assert '"new": "de-minimis"' in row["changes"]


def test_no_op_when_value_unchanged_writes_no_audit():
    conn = _conn()
    assert (
        set_doc_not_required(conn, 1, value=False, username="tester", reason="already off") is False
    )
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_clearing_the_flag_is_audited():
    conn = _conn()
    set_doc_not_required(conn, 1, value=True, username="tester", reason="de-minimis")
    changed = set_doc_not_required(conn, 1, value=False, username="tester", reason="invoice found")
    assert changed is True
    assert _flag(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 2


@pytest.mark.parametrize("username", ["", "   ", None])
def test_username_is_required(username):
    conn = _conn()
    with pytest.raises(ValidationError, match="requires a username"):
        set_doc_not_required(conn, 1, value=True, username=username, reason="r")
    assert _flag(conn) == 0


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_reason_is_required(reason):
    conn = _conn()
    with pytest.raises(ValidationError, match="requires a reason"):
        set_doc_not_required(conn, 1, value=True, username="tester", reason=reason)
    assert _flag(conn) == 0


def test_unknown_transaction_raises():
    conn = _conn()
    with pytest.raises(ValidationError, match="not found"):
        set_doc_not_required(conn, 999, value=True, username="tester", reason="r")
