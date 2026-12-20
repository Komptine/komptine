"""Tests for the CLI CSV export's bounded table iteration."""

from __future__ import annotations

from komptine.accounts import add_account
from komptine.cli import _iter_table_rows


def test_iter_table_rows_pages_the_whole_table_in_keyset_batches(db_conn):
    """Every row exactly once, across several batches smaller than the table.

    A single whole-table SELECT breaks the libsql transport once a table is
    large enough (the full ECB history put exchange_rates at ~222k rows), so
    the export walks the rowid in batches instead.
    """
    for i in range(7):
        add_account(db_conn, f"61{i}000", f"Account {i}", "expense")
    db_conn.commit()

    rows = list(_iter_table_rows(db_conn, "accounts", batch=3))
    codes = [r["code"] for r in rows]
    assert len(codes) == 7
    assert len(set(codes)) == 7
    assert sorted(codes) == [f"61{i}000" for i in range(7)]
    # The pagination key is exposed for the caller to strip.
    assert "_rid" in list(rows[0].keys())


def test_iter_table_rows_empty_table_yields_nothing(db_conn):
    assert list(_iter_table_rows(db_conn, "exchange_rates", batch=3)) == []
