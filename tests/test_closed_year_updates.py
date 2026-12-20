"""A closed year's postings cannot be UPDATEd, by any path.

The safety-net triggers guarded INSERT and DELETE on journal entries and lines,
never UPDATE. Each test runs on both ways a database is built: ``init_db`` alone
(``schema.sql``'s copy of the triggers, the ``db_conn`` fixture) and
``init_db`` + ``migrate`` (the migrations' copy, which production databases and
``komptine setup`` workspaces run).
"""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal

import pytest

from komptine.db import get_memory_connection, init_db
from komptine.exceptions import YearClosedError
from komptine.journal import JournalEntryLine, create_journal_entry, update_journal_entry
from tests.dbtemplate import apply_schema

LINES = [
    JournalEntryLine("6110", Decimal("100.00"), Decimal("0")),
    JournalEntryLine("550", Decimal("0"), Decimal("100.00")),
]


def _schema_only() -> sqlite3.Connection:
    conn = get_memory_connection()
    init_db(conn)
    return conn


def _migrated() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    apply_schema(conn)
    return conn


@pytest.fixture(params=[_schema_only, _migrated], ids=["schema.sql", "migrations"])
def db(request):
    conn = request.param()
    for code, label, kind in (("6110", "Entretien", "expense"), ("550", "Banque", "asset")):
        conn.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)", (code, label, kind)
        )
    yield conn
    conn.close()


def _close(conn, year: int) -> None:
    conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) VALUES (?, '2026-01-31T00:00:00', 'marie', "
        "'{}', '{}', '[]', '{}')",
        (year,),
    )


def _entry(conn, day: str) -> int:
    return create_journal_entry(conn, day, "OD", "Exemple", LINES)


def test_a_closed_years_line_cannot_be_updated(db):
    entry = _entry(db, "2024-06-30")
    _close(db, 2024)
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        db.execute(
            "UPDATE journal_entry_lines SET debit = '1.00' WHERE entry_id = ? AND debit != '0'",
            (entry,),
        )


@pytest.mark.parametrize(
    ("old", "new"), [("2024-06-30", "2025-01-15"), ("2025-01-15", "2024-06-30")]
)
def test_an_entry_cannot_leave_or_enter_a_closed_year_in_the_database(db, old, new):
    entry = _entry(db, old)
    _close(db, 2024)
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        db.execute("UPDATE journal_entries SET entry_date = ? WHERE id = ?", (new, entry))


@pytest.mark.parametrize(
    ("old", "new"), [("2024-06-30", "2025-01-15"), ("2025-01-15", "2024-06-30")]
)
def test_the_writer_refuses_to_move_an_entry_across_a_closed_year(db, old, new):
    entry = _entry(db, old)
    _close(db, 2024)
    with pytest.raises(YearClosedError):
        update_journal_entry(db, entry, new, "OD", "Exemple", LINES)
    assert (
        db.execute("SELECT entry_date FROM journal_entries WHERE id = ?", (entry,)).fetchone()[0]
        == old
    )


def test_the_sanctioned_correction_may_update(db):
    entry = _entry(db, "2024-06-30")
    _close(db, 2024)
    db.execute("INSERT INTO closed_year_correction_active (token) VALUES ('t')")
    db.execute(
        "UPDATE journal_entry_lines SET description = 'corrigé' WHERE entry_id = ?", (entry,)
    )
    db.execute("DELETE FROM closed_year_correction_active")
    with pytest.raises(sqlite3.IntegrityError, match="closed fiscal year"):
        db.execute(
            "UPDATE journal_entry_lines SET description = 'encore' WHERE entry_id = ?", (entry,)
        )


def test_an_open_years_entry_still_updates(db):
    entry = _entry(db, "2025-03-01")
    _close(db, 2024)
    update_journal_entry(db, entry, "2025-03-02", "OD", "Exemple corrigé", LINES)
    row = db.execute(
        "SELECT entry_date, description FROM journal_entries WHERE id = ?", (entry,)
    ).fetchone()
    assert tuple(row) == ("2025-03-02", "Exemple corrigé")


def _closed_year_triggers(conn) -> dict[str, str]:
    """The closed-year triggers' SQL, whitespace and ``IF NOT EXISTS`` set aside."""
    return {
        r[0]: re.sub(r"\s+", " ", r[1].replace("IF NOT EXISTS ", "")).strip()
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE 'trg_journal%closed_year%' ORDER BY name"
        )
    }


def test_both_builds_carry_the_same_six_triggers():
    schema_only, migrated = _schema_only(), _migrated()
    try:
        triggers = _closed_year_triggers(schema_only)
        assert sorted(triggers) == [
            "trg_journal_entries_closed_year_delete",
            "trg_journal_entries_closed_year_insert",
            "trg_journal_entries_closed_year_update",
            "trg_journal_entry_lines_closed_year_delete",
            "trg_journal_entry_lines_closed_year_insert",
            "trg_journal_entry_lines_closed_year_update",
        ]
        assert triggers == _closed_year_triggers(migrated)
        assert all("closed_year_correction_active" in sql for sql in triggers.values())
    finally:
        schema_only.close()
        migrated.close()


# --- PUT /journal/entries/{id} -----------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    db_file = tmp_path / "books.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = connect()
    apply_schema(seed)
    for code, label, kind in (("6110", "Entretien", "expense"), ("550", "Banque", "asset")):
        seed.execute(
            "INSERT INTO accounts (code, label, account_type) VALUES (?, ?, ?)", (code, label, kind)
        )
    entry = _entry(seed, "2024-06-30")
    _close(seed, 2024)
    seed.commit()
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.db.get_connection", connect)
    monkeypatch.setattr("komptine.api.get_connection", connect)
    with TestClient(create_app()) as c:
        yield c, connect, entry


def test_the_api_refuses_to_edit_a_closed_years_entry(client):
    c, connect, entry = client
    response = c.put(
        f"/journal/entries/{entry}",
        json={
            "date": "2025-01-15",
            "journal_code": "OD",
            "description": "Déplacée",
            "lines": [
                {"account_code": "6110", "debit": "100.00", "credit": "0"},
                {"account_code": "550", "debit": "0", "credit": "100.00"},
            ],
        },
    )
    assert response.status_code == 400, response.text
    conn = connect()
    row = conn.execute(
        "SELECT entry_date, description FROM journal_entries WHERE id = ?", (entry,)
    ).fetchone()
    conn.close()
    assert tuple(row) == ("2024-06-30", "Exemple")
