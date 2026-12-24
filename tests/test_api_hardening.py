"""What an error answer says, and how many keys the login limiter keeps."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from komptine.api import AttemptLimiter, create_app
from komptine.db import init_db


@pytest.fixture
def client(tmp_path, monkeypatch):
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
    with TestClient(create_app(), raise_server_exceptions=False) as test_client:
        yield test_client


def test_an_unexpected_error_answers_a_reference_not_its_text(client, monkeypatch):
    """A file path or an SQL message in an exception stays in the log."""

    def broken(*args, **kwargs):
        raise RuntimeError("cannot open /srv/books/private.db")

    monkeypatch.setattr("komptine.doctor.diagnose", broken)
    response = client.get("/doctor?year=2025")
    assert response.status_code == 500
    body = response.json()
    assert "private.db" not in response.text
    assert "RuntimeError" not in response.text
    assert body["error_id"] and body["error_id"] in body["detail"]


def test_a_value_error_keeps_its_message(client, monkeypatch):
    """The engines raise ValueError with a sentence written for the reader."""

    def refused(*args, **kwargs):
        raise ValueError("2025 is not the final year of a fiscal exercise")

    monkeypatch.setattr("komptine.doctor.diagnose", refused)
    response = client.get("/doctor?year=2025")
    assert response.status_code == 500
    assert "not the final year of a fiscal exercise" in response.json()["detail"]


def test_the_limiter_blocks_after_its_maximum_and_forgets_after_its_window():
    clock = [1000.0]
    limiter = AttemptLimiter(max_attempts=3, window=60, now=lambda: clock[0])
    for _ in range(3):
        assert not limiter.limited("ip:user")
        limiter.record("ip:user")
    assert limiter.limited("ip:user")
    clock[0] += 61
    assert not limiter.limited("ip:user")
    assert len(limiter) == 0  # an expired key is dropped, not kept empty


def test_the_limiter_keeps_a_bounded_number_of_keys():
    """The key holds the typed username: a caller that invents names must not fill memory."""
    clock = [1000.0]
    limiter = AttemptLimiter(max_attempts=3, window=60, max_keys=5, now=lambda: clock[0])
    for i in range(50):
        clock[0] += 1
        limiter.record(f"ip:name-{i}")
    assert len(limiter) <= 5
    assert not limiter.limited("ip:name-0")  # the oldest went first
    limiter.record("ip:name-49")
    limiter.record("ip:name-49")
    assert limiter.limited("ip:name-49")  # the recent ones are still counted


def test_a_success_clears_the_key():
    limiter = AttemptLimiter(max_attempts=1, window=60)
    limiter.record("ip:user")
    assert limiter.limited("ip:user")
    limiter.reset("ip:user")
    assert not limiter.limited("ip:user")
