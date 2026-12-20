"""Tests for the shared note writer."""

import pytest

from komptine.exceptions import KomptineError


def test_note_writer_attributes_and_audits(db_conn):
    from komptine.notes import add_note

    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
        "VALUES (1, 'BE123', '2025-01-15', '2025-01-15', '100.00', 'EUR', 'test')"
    )
    note = add_note(db_conn, "bank_transaction", 1, username="user", comment="  Example  ")
    assert note["comment"] == "Example"
    assert note["username"] == "user"
    audit = db_conn.execute(
        "SELECT * FROM audit_log WHERE entity_type = 'bank_transaction'"
    ).fetchone()
    assert audit["username"] == "user"
    assert "Example" in audit["changes"]
    with pytest.raises(KomptineError):
        add_note(db_conn, "bank_transaction", 1, username="", comment="Example")
    with pytest.raises(KomptineError):
        add_note(db_conn, "bank_transaction", 999, username="user", comment="Example")


def test_note_identity_requires_user_when_auth_is_enabled(monkeypatch):
    from komptine.auth import require_authenticated_user

    monkeypatch.setattr("komptine.auth.get_authenticated_user", lambda request: None)
    monkeypatch.setattr("komptine.auth.auth_enabled", lambda: True)
    with pytest.raises(ValueError, match="Authentication required"):
        require_authenticated_user(None)
