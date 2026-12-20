"""A server that started with users never opens up when its users file goes away.

``auth_enabled`` reads the users file on every request. Without ``KOMPTINE_AUTH=1``, a server
whose file went missing or empty let every caller in as a superuser;
``komptine serve`` pins the flag when it starts with users.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine.auth import keep_auth_on
from tests.dbtemplate import apply_schema


@pytest.fixture
def users_file(tmp_path, monkeypatch):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"admin": {"password": "x", "role": "superuser"}}), "utf-8")
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(path))
    monkeypatch.delenv("KOMPTINE_AUTH", raising=False)
    return path


def test_the_flag_is_pinned_when_the_server_starts_with_users(users_file, monkeypatch):
    import os

    keep_auth_on()
    assert os.environ["KOMPTINE_AUTH"] == "1"


def test_an_open_development_server_stays_open(users_file, monkeypatch):
    import os

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    keep_auth_on()
    assert os.environ["KOMPTINE_AUTH"] == "0"


def test_without_users_nothing_is_pinned(users_file, monkeypatch):
    import os

    users_file.unlink()
    keep_auth_on()
    assert "KOMPTINE_AUTH" not in os.environ


def test_an_emptied_users_file_refuses_every_request(users_file, tmp_path, monkeypatch):
    from komptine.api import create_app

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.commit()
    seed.close()
    for target in ("komptine.db.get_connection", "komptine.api.get_connection"):
        monkeypatch.setattr(target, _connect)

    keep_auth_on()  # what `komptine serve` does when it starts
    with TestClient(create_app()) as client:
        assert client.get("/accounts").status_code == 401
        users_file.write_text("{}", "utf-8")
        assert client.get("/accounts").status_code == 401  # refused, not let in
        users_file.unlink()
        assert client.get("/accounts").status_code == 401
