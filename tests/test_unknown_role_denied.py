"""A users.json role komptine does not know gets no access at all.

A retired role may still sit in a server's users.json. Without a deny it would
fall through every ``is_*`` check and be served as an ordinary user, API writes
included. These tests pin the deny for a retired role and for an arbitrary unknown
role, on the API and the dashboard, for reads and writes, and for every credential
type.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from click.testing import CliRunner

from komptine.auth import (
    KNOWN_ROLES,
    create_session,
    has_known_role,
    hash_password,
    issue_token,
    save_users,
)
from tests.dbtemplate import apply_schema

DENIED = ("assistant", "stranger", "nullrole", "listrole")


@pytest.fixture
def users_file(tmp_path, monkeypatch):
    path = tmp_path / "users.json"
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(path))
    return path


def _users() -> dict:
    return {
        "boss": {"password": hash_password("pw"), "role": "superuser"},
        "clerk": {"password": hash_password("pw"), "role": "user"},
        "assistant": {"password": hash_password("pw"), "role": "retired"},
        "stranger": {"password": hash_password("pw"), "role": "auditor"},
        "nullrole": {"password": hash_password("pw"), "role": None},
        "listrole": {"password": hash_password("pw"), "role": ["superuser"]},
    }


class TestHasKnownRole:
    def test_the_known_roles(self):
        known = frozenset({"superuser", "user", "fiscaliste", "lecteur"})
        # Exactly these: a new role takes a new name, a retired one stays unknown.
        assert known == KNOWN_ROLES

    def test_known_and_legacy_entries(self, users_file):
        save_users(
            {
                "s": {"password": "h", "role": "superuser"},
                "u": {"password": "h", "role": "user"},
                "l": {"password": "h", "role": "fiscaliste"},
                "legacy": "pbkdf2:sha256:1000$salt$hash",
                "norole": {"password": "h"},
            }
        )
        for name in ("s", "u", "l", "legacy", "norole"):
            assert has_known_role(name), name

    def test_unknown_and_malformed_entries(self, users_file):
        save_users(
            {
                "retired": {"password": "h", "role": "retired"},
                "auditor": {"password": "h", "role": "auditor"},
                "empty": {"password": "h", "role": ""},
                "cased": {"password": "h", "role": "Superuser"},
                "none": {"password": "h", "role": None},
                "list": {"password": "h", "role": ["superuser"]},
                "number": 7,
            }
        )
        for name in ("retired", "auditor", "empty", "cased", "none", "list", "number", "missing"):
            assert not has_known_role(name), name
        assert not has_known_role(None)


@pytest.fixture
def app_env(tmp_path, monkeypatch, users_file):
    db_file = tmp_path / "roles.db"

    def fake(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    monkeypatch.setenv("KOMPTINE_AUTH", "1")
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)
    conn = fake()
    apply_schema(conn)
    conn.commit()
    conn.close()
    save_users(_users())
    return fake, users_file


@pytest.fixture
def client(app_env):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _count(fake, table: str) -> int:
    conn = fake()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("user", DENIED)
def test_api_get_is_refused(client, user):
    response = client.get("/documents", auth=(user, "pw"))
    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


@pytest.mark.parametrize("user", DENIED)
def test_api_post_is_refused_and_writes_nothing(client, app_env, user):
    fake, _users_path = app_env
    before = _count(fake, "documents")
    response = client.post(
        "/documents",
        auth=(user, "pw"),
        json={"supplier_or_customer": "X", "document_type": "purchase_invoice"},
    )
    assert response.status_code == 403
    assert client.post("/match/auto", auth=(user, "pw")).status_code == 403
    assert client.delete("/files/" + "a" * 32, auth=(user, "pw")).status_code == 403
    assert _count(fake, "documents") == before


@pytest.mark.parametrize("user", DENIED)
def test_dashboard_get_is_refused(client, user):
    for path in ("/dashboard/documents", "/dashboard/", "/dashboard/account"):
        response = client.get(path, auth=(user, "pw"), follow_redirects=False)
        assert response.status_code == 403, path
        assert response.headers["content-type"].startswith("text/html")


@pytest.mark.parametrize("user", DENIED)
def test_dashboard_post_is_refused_and_changes_nothing(client, app_env, user):
    _fake, users_path = app_env
    before = users_path.read_text(encoding="utf-8")
    response = client.post(
        "/dashboard/account/change-password",
        auth=(user, "pw"),
        data={
            "current_password": "pw",
            "new_password": "a-long-new-password",
            "confirm_password": "a-long-new-password",
        },
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert users_path.read_text(encoding="utf-8") == before


def test_known_roles_still_pass(client):
    assert client.get("/documents", auth=("boss", "pw")).status_code == 200
    assert client.get("/documents", auth=("clerk", "pw")).status_code == 200
    assert client.get("/dashboard/documents", auth=("clerk", "pw")).status_code == 200


def test_session_and_token_of_an_unknown_role_are_refused(client, app_env):
    fake, _users_path = app_env
    conn = fake()
    try:
        session = create_session(conn, "assistant")
        _record, token = issue_token(conn, "stranger", "left over")
    finally:
        conn.close()

    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/documents", headers=headers).status_code == 403
    assert client.post("/match/auto", headers=headers).status_code == 403

    client.cookies.set("komptine_session", session)
    try:
        assert client.get("/documents").status_code == 403
        assert client.get("/dashboard/documents", follow_redirects=False).status_code == 403
        assert client.post("/match/auto").status_code == 403
    finally:
        client.cookies.clear()


@pytest.mark.parametrize("user", DENIED)
def test_login_opens_no_session(client, app_env, user):
    fake, _users_path = app_env
    before = _count(fake, "sessions")
    response = client.post(
        "/login", data={"username": user, "password": "pw"}, follow_redirects=False
    )
    assert response.status_code == 401
    assert "komptine_session" not in response.cookies
    assert _count(fake, "sessions") == before


def test_known_login_still_opens_a_session(client):
    response = client.post(
        "/login", data={"username": "clerk", "password": "pw"}, follow_redirects=False
    )
    assert response.status_code == 302
    assert "komptine_session" in response.cookies


def test_the_live_coverage_api_is_gone(client):
    assert client.get("/integration/coverage", auth=("assistant", "pw")).status_code == 403
    assert client.get("/integration/coverage", auth=("boss", "pw")).status_code == 404
    lookup = client.post(
        "/integration/coverage/lookup", auth=("boss", "pw"), json={"fingerprints": []}
    )
    assert lookup.status_code in (404, 405)
    guide = client.get("/guide", auth=("boss", "pw"))
    assert guide.status_code == 200
    assert "coverage_export" not in guide.text
    assert "/integration/coverage" not in guide.text


def test_cli_refuses_a_retired_role(users_file):
    from komptine.cli import main

    save_users({"someone": {"password": hash_password("pw"), "role": "user"}})
    result = CliRunner().invoke(main, ["auth", "set-role", "someone", "retired"])
    assert result.exit_code == 2
    assert json.loads(users_file.read_text(encoding="utf-8"))["someone"]["role"] == "user"
    added = CliRunner().invoke(
        main, ["auth", "add-user", "other", "--role", "retired"], input="x\nx\n"
    )
    assert added.exit_code == 2
    assert "other" not in json.loads(users_file.read_text(encoding="utf-8"))


def test_cli_assigns_the_lecteur_role(users_file):
    from komptine.cli import main

    added = CliRunner().invoke(
        main, ["auth", "add-user", "reader", "--role", "lecteur"], input="x\nx\n"
    )
    assert added.exit_code == 0, added.output
    assert json.loads(users_file.read_text(encoding="utf-8"))["reader"]["role"] == "lecteur"
    save_users({"someone": {"password": hash_password("pw"), "role": "user"}})
    changed = CliRunner().invoke(main, ["auth", "set-role", "someone", "lecteur"])
    assert changed.exit_code == 0, changed.output
    assert json.loads(users_file.read_text(encoding="utf-8"))["someone"]["role"] == "lecteur"
