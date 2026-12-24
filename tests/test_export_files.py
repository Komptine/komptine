"""An export is written to a file only this process's user can read, and deleted once sent."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine import utils
from komptine.api import create_app
from komptine.db import init_db

_SRC = Path(utils.__file__).parent


def test_an_export_file_is_new_each_time_in_a_private_folder():
    first, second = utils.export_file(".xlsx"), utils.export_file(".xlsx")
    assert first != second
    assert first.suffix == ".xlsx" and first.parent == second.parent
    assert not first.exists()  # a name, like the writers expect; nothing to clean when unused
    if os.name == "posix":
        assert first.parent.stat().st_mode & 0o077 == 0


def test_no_code_writes_an_export_to_a_guessable_temporary_name():
    """``tempfile.mktemp`` names a file in the shared temporary folder and never deletes it."""
    found = [
        path.name
        for path in _SRC.glob("*.py")
        if re.search(r"\bmktemp\(", path.read_text(encoding="utf-8"))
    ]
    assert found == []


@pytest.fixture
def client(tmp_path, monkeypatch):
    import sqlite3

    db_file = tmp_path / "books.db"

    def connect():
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        return conn

    conn = connect()
    init_db(conn)
    conn.commit()
    conn.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for module in ("komptine.db", "komptine.api", "komptine.dashboard"):
        monkeypatch.setattr(f"{module}.get_connection", connect)
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.mark.parametrize(
    "path",
    [
        "/export/trial-balance.xlsx",
        "/export/journal.xlsx?year=2025",
        "/dashboard/bank/export.xlsx?year=2025",
    ],
)
def test_a_download_leaves_no_file_behind(client, path):
    folder = utils.export_file(".probe").parent
    before = set(folder.iterdir())
    response = client.get(path)
    assert response.status_code == 200, response.text[:200]
    assert len(response.content) > 0
    assert set(folder.iterdir()) == before
