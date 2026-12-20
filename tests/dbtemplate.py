"""Fast schema provisioning for the test suite.

Building a test DB by running ``init_db`` plus all ~116 migration files costs
~0.06s. Multiplied across the hundreds of tests whose fixtures each build a
fresh on-disk DB, that dominates the suite's setup time.

``apply_schema`` instead copies a *golden* connection — built once per session
with the full schema + every migration applied — into the target connection via
SQLite's page-level backup API (~0.0001s, ~600x faster). The copy includes the
``_migrations`` bookkeeping table, so the result is byte-identical to running
``init_db`` + ``migrate`` on an empty connection.

Only safe for fixtures that run ``init_db`` immediately followed by ``migrate``
on a fresh connection with nothing in between. Sites that insert rows *between*
``init_db`` and ``migrate`` (e.g. to exercise a data-seeding migration) must keep
calling the real functions.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from komptine.db import init_db, migrate

_MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"
_golden: sqlite3.Connection | None = None


def _golden_conn() -> sqlite3.Connection:
    """Return the session-wide golden connection, building it on first use."""
    global _golden
    if _golden is None:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        init_db(conn)
        migrate(conn, _MIGRATIONS_DIR)
        conn.commit()
        _golden = conn
    return _golden


def apply_schema(conn: sqlite3.Connection) -> None:
    """Provision *conn* with the full schema + migrations via a fast page copy.

    Equivalent to ``init_db(conn); migrate(conn, migrations_dir)`` on a fresh
    connection, but ~600x faster. ``conn`` must be a stdlib ``sqlite3`` target.
    """
    _golden_conn().backup(conn)
