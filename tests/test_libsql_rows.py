"""The server's rows read like sqlite3.Row, whatever the case of a column name.

Every test runs on sqlite3.Row, which finds a column case-insensitively; the server
reads its rows through `db._LibsqlRow`. SQLite names `SELECT KEY …` after the
declared column (`key`), so a case-sensitive row broke `r["KEY"]` on the server
only.
"""

from __future__ import annotations

import sqlite3

from komptine.db import _LibsqlCursorWrapper, _LibsqlRow


class _ServerLikeConnection:
    """A sqlite3 connection whose rows come back as the server's `_LibsqlRow`."""

    def __init__(self) -> None:
        self._conn = sqlite3.connect(":memory:")

    def execute(self, sql, params=()):
        return _LibsqlCursorWrapper(self._conn.execute(sql, params))


def _description(*names: str) -> tuple:
    return tuple((name, None, None, None, None, None, None) for name in names)


def test_a_column_is_found_whatever_its_case():
    row = _LibsqlRow(_description("key", "value"), ("name", "Alpha NV"))
    assert row["key"] == row["KEY"] == "name"
    assert row["Value"] == "Alpha NV"
    assert row.keys() == ("key", "value")


def test_the_first_of_two_same_named_columns_wins_like_sqlite3_row():
    row = _LibsqlRow(_description("code", "CODE"), ("700", "701"))
    assert row["code"] == row["CODE"] == "700"


def test_the_exports_read_the_company_settings_on_server_rows():
    from komptine import fiches, saft

    conn = _ServerLikeConnection()
    conn.execute("CREATE TABLE company_info (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO company_info VALUES ('name', 'Alpha NV')")
    assert saft._company_info(conn) == {"name": "Alpha NV"}
    assert isinstance(fiches._filer_from_company_info(conn, []), dict)
