"""Fresh-init own-entity bootstrap.

A fresh database may carry a stale
``own_entity_id`` that points to a non-existent entity.
The pointer must not suppress own-entity creation during ``komptine db init``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from click.testing import CliRunner

from komptine.cli import main
from komptine.db import get_memory_connection, init_db, migrate

MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"


def _own_entity_id(conn) -> str | None:
    row = conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    return row["value"] if row else None


def test_full_migration_replay_leaves_no_dangling_pointer():
    """A fresh replay of the whole migration history sets no own_entity_id."""
    conn = get_memory_connection()
    init_db(conn)
    migrate(conn, MIGRATIONS_DIR)
    assert _own_entity_id(conn) is None
    conn.close()


def test_db_init_creates_own_entity_despite_dangling_pointer(tmp_path, monkeypatch):
    """`db init` must create the own entity even if own_entity_id is dangling."""
    db_file = tmp_path / "fresh.db"

    def _fake_get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # Seed a fresh DB carrying a stale pointer to a non-existent entity 999.
    seed = _fake_get_connection()
    init_db(seed)
    migrate(seed, MIGRATIONS_DIR)
    seed.execute("INSERT OR REPLACE INTO company_info (key, value) VALUES ('own_entity_id', '999')")
    seed.commit()
    assert _own_entity_id(seed) == "999"
    seed.close()

    monkeypatch.setattr("komptine.cli.get_connection", _fake_get_connection)

    result = CliRunner().invoke(
        main,
        [
            "db",
            "init",
            "--company",
            "Test SA",
            "--entity-name",
            "Test SA",
            "--vat-number",
            "BE0123456749",
        ],
    )
    assert result.exit_code == 0, result.output

    check = _fake_get_connection()
    own_id = _own_entity_id(check)
    assert own_id is not None
    # The pointer resolves to a real entity with the expected name.
    row = check.execute("SELECT name FROM entities WHERE id = ?", (int(own_id),)).fetchone()
    assert row is not None
    assert row["name"] == "Test SA"
    check.close()
