"""Audited notes attached to documents and bank transactions."""

from komptine.audit import log_audit
from komptine.db import Connection
from komptine.exceptions import KomptineError


def add_note(
    conn: Connection, kind: str, parent_id: str | int, *, username: str, comment: str
) -> dict:
    """Add and return an attributed note, with its audit entry in the same transaction."""
    tables = {
        "document": ("documents", "document_notes", "document_id", "Document"),
        "bank_transaction": (
            "bank_transactions",
            "bank_transaction_notes",
            "tx_id",
            "Bank transaction",
        ),
    }
    if kind not in tables:
        raise KomptineError("Unknown note kind")
    if not username or not username.strip():
        raise KomptineError("Username must not be empty")
    comment = comment.strip()
    if not comment:
        raise KomptineError("Comment must not be empty")
    parent_table, note_table, parent_column, label = tables[kind]
    if not conn.execute(f"SELECT id FROM {parent_table} WHERE id = ?", (parent_id,)).fetchone():
        raise KomptineError(f"{label} {parent_id} not found")
    note = conn.execute(
        f"INSERT INTO {note_table} ({parent_column}, username, comment) VALUES (?, ?, ?) "
        "RETURNING id, username, comment, created_at",
        (parent_id, username, comment),
    ).fetchone()
    log_audit(
        conn, username, "add_note", kind, parent_id, {"comment": {"old": None, "new": comment}}
    )
    conn.commit()
    return dict(note)
