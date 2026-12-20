"""Feedback becomes an issue in a non-public repository, titled without any model.

The text goes to GitHub and nowhere else: no model writes the title,
and a public repository is refused before anything is filed. Neither Anthropic nor
GitHub is reached: both are stubbed.
"""

from __future__ import annotations

import sqlite3
import urllib.error
import urllib.request

import pytest
from fastapi.testclient import TestClient

from tests.dbtemplate import apply_schema
from tests.github_stub import stub_github_issues


@pytest.fixture
def client(tmp_path, monkeypatch):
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
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as c:
        yield c


def test_the_title_is_the_first_line_and_no_model_is_asked(client, monkeypatch):
    import anthropic

    def _no_model(*_args, **_kwargs):
        pytest.fail("feedback must not reach a model")

    monkeypatch.setattr(anthropic, "Anthropic", _no_model)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    sent = stub_github_issues(monkeypatch)

    text = "The export page fails on the 2025 accounts.\nIt shows a blank page after a while."
    response = client.post("/issues", json={"body": text})
    assert response.status_code == 200, response.text
    assert [s["payload"]["title"] for s in sent] == [
        "The export page fails on the 2025 accounts. (anonymous)"
    ]
    assert sent[0]["payload"]["body"] == text


def test_a_long_first_line_is_cut_and_keeps_who_sent_it(client, monkeypatch):
    sent = stub_github_issues(monkeypatch)
    response = client.post("/issues", json={"body": "word " * 60})
    assert response.status_code == 200, response.text
    title = sent[0]["payload"]["title"]
    assert len(title) <= 100
    assert title.endswith("... (anonymous)")


def test_a_public_repository_is_refused_before_anything_is_filed(client, monkeypatch):
    sent = stub_github_issues(monkeypatch, private=False)
    response = client.post("/issues", json={"body": "A question about the 2025 accounts."})
    assert response.status_code == 500
    assert "public" in response.json()["detail"]
    assert sent == []


def test_when_github_cannot_say_nothing_is_filed(client, monkeypatch):
    sent: list[str] = []

    def _urlopen(request, timeout):
        sent.append(request.get_method())
        raise urllib.error.URLError("unreachable")

    monkeypatch.setenv("GITHUB_ISSUES_TOKEN", "test-token")
    monkeypatch.setenv("KOMPTINE_ISSUES_REPO", "exemple/books")
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    response = client.post("/issues", json={"body": "A question about the 2025 accounts."})
    assert response.status_code == 502
    assert sent == ["GET"]
