"""Tests for role-based authentication and authorization."""

from __future__ import annotations

import hashlib
import runpy

import pytest

from tests.dbtemplate import apply_schema

#: A stored file's MD5 (its id and storage key), computed from synthetic bytes.
FILE_MD5 = hashlib.md5(b"synthetic receipt").hexdigest()


@pytest.fixture()
def users_file(tmp_path, monkeypatch):
    """Create a temporary users.json and point KOMPTINE_USERS_FILE at it."""
    path = tmp_path / "users.json"
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(path))
    return path


def test_new_passwords_use_the_production_work_factor(monkeypatch):
    from komptine import auth

    # Load a fresh copy so the test suite's cheaper hash does not mask the production setting.
    monkeypatch.setenv("KOMPTINE_HASH_ITERATIONS", "1000")
    production = runpy.run_path(auth.__file__)
    stored = production["hash_password"]("example password")
    assert stored.split("$", 1)[0] == "pbkdf2:sha256:600000"
    legacy_hash = auth.hash_password("example password")
    assert legacy_hash.startswith("pbkdf2:sha256:1000$")
    assert production["verify_password"]("example password", legacy_hash)


class TestNormalizeEntry:
    def test_bare_string_becomes_superuser(self):
        from komptine.auth import _normalize_entry

        result = _normalize_entry("pbkdf2:sha256:600000$salt$hash")
        assert result == {"password": "pbkdf2:sha256:600000$salt$hash", "role": "superuser"}

    def test_dict_passes_through(self):
        from komptine.auth import _normalize_entry

        entry = {"password": "pbkdf2:sha256:600000$salt$hash", "role": "user"}
        assert _normalize_entry(entry) == entry


class TestGetUserRole:
    def test_superuser_role(self, users_file):
        from komptine.auth import get_user_role, hash_password, save_users

        save_users({"admin": {"password": hash_password("pw"), "role": "superuser"}})
        assert get_user_role("admin") == "superuser"

    def test_normal_user_role(self, users_file):
        from komptine.auth import get_user_role, hash_password, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        assert get_user_role("clerk") == "user"

    def test_legacy_bare_string_is_superuser(self, users_file):
        from komptine.auth import get_user_role, hash_password, save_users

        save_users({"legacy": hash_password("pw")})
        assert get_user_role("legacy") == "superuser"

    def test_missing_user_returns_user(self, users_file):
        from komptine.auth import get_user_role, save_users

        save_users({})
        assert get_user_role("nobody") == "user"


class TestIsSuperuser:
    def test_none_is_superuser(self):
        from komptine.auth import is_superuser

        assert is_superuser(None) is True

    def test_superuser_role(self, users_file):
        from komptine.auth import hash_password, is_superuser, save_users

        save_users({"admin": {"password": hash_password("pw"), "role": "superuser"}})
        assert is_superuser("admin") is True

    def test_normal_user_not_superuser(self, users_file):
        from komptine.auth import hash_password, is_superuser, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        assert is_superuser("clerk") is False


class TestAuthenticateUser:
    def test_authenticate_with_dict_entry(self, users_file):
        from komptine.auth import authenticate_user, hash_password, save_users

        save_users({"admin": {"password": hash_password("secret"), "role": "superuser"}})
        assert authenticate_user("admin", "secret") is True
        assert authenticate_user("admin", "wrong") is False

    def test_authenticate_with_legacy_entry(self, users_file):
        from komptine.auth import authenticate_user, hash_password, save_users

        save_users({"legacy": hash_password("secret")})
        assert authenticate_user("legacy", "secret") is True

    def test_authenticate_missing_user(self, users_file):
        from komptine.auth import authenticate_user, save_users

        save_users({})
        assert authenticate_user("nobody", "pw") is False


class TestIsDashboardAllowed:
    def test_superuser_can_access_everything(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"admin": {"password": hash_password("pw"), "role": "superuser"}})
        assert is_dashboard_allowed("/dashboard/balance-sheet", "admin") is True
        assert is_dashboard_allowed("/dashboard/pnl", "admin") is True
        assert is_dashboard_allowed("/dashboard/journal", "admin") is True
        assert is_dashboard_allowed("/dashboard/sanity", "admin") is True

    def test_normal_user_allowed_pages(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        allowed = [
            "/dashboard/explications",
            "/dashboard/documents",
            "/dashboard/documents?year=2021",
            "/dashboard/documents/upload",
            "/dashboard/document/abc123",
            "/dashboard/entities",
            "/dashboard/entity/42",
            "/dashboard/bank",
            "/dashboard/bank/99",
            "/dashboard/feedback",
            "/dashboard/matching",
        ]
        for path in allowed:
            assert is_dashboard_allowed(path, "clerk") is True, f"Should allow: {path}"

    def test_normal_user_may_view_fixed_asset_register(self, users_file):
        """Read-only access to the register; its writes are gated in-route."""
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        assert is_dashboard_allowed("/dashboard/fixed-assets", "clerk") is True

    def test_normal_user_blocked_pages(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        blocked = [
            "/dashboard/balance-sheet",
            "/dashboard/pnl",
            "/dashboard/journal",
            "/dashboard/ledger",
            "/dashboard/ledger/600",
            "/dashboard/vat",
            "/dashboard/vat/detail",
            "/dashboard/fx",
            "/dashboard/entity-accounts",
            "/dashboard/sanity",
        ]
        for path in blocked:
            assert is_dashboard_allowed(path, "clerk") is False, f"Should block: {path}"

    def test_non_dashboard_always_allowed(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"clerk": {"password": hash_password("pw"), "role": "user"}})
        assert is_dashboard_allowed("/documents", "clerk") is True
        assert is_dashboard_allowed("/bank/transactions", "clerk") is True

    def test_none_user_is_superuser(self):
        from komptine.auth import is_dashboard_allowed

        assert is_dashboard_allowed("/dashboard/balance-sheet", None) is True


class TestFiscalisteRole:
    def test_is_fiscaliste(self, users_file):
        from komptine.auth import hash_password, is_fiscaliste, is_superuser, save_users

        save_users(
            {
                "viewer": {"password": hash_password("pw"), "role": "fiscaliste"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
                "admin": {"password": hash_password("pw"), "role": "superuser"},
            }
        )
        assert is_fiscaliste("viewer") is True
        assert is_fiscaliste("clerk") is False
        assert is_fiscaliste("admin") is False
        assert is_fiscaliste(None) is False
        # A fiscaliste user is not a superuser
        assert is_superuser("viewer") is False

    def test_fiscaliste_allowed_pages(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"viewer": {"password": hash_password("pw"), "role": "fiscaliste"}})
        allowed = [
            "/dashboard/pnl-by-year",
            "/dashboard/pnl",
            "/dashboard/balance-sheet",
            # root redirect is permitted (it lands on an allowed page)
            "/dashboard/",
            "/dashboard",
        ]
        for path in allowed:
            assert is_dashboard_allowed(path, "viewer") is True, f"Should allow: {path}"

    def test_fiscaliste_blocked_pages(self, users_file):
        from komptine.auth import hash_password, is_dashboard_allowed, save_users

        save_users({"viewer": {"password": hash_password("pw"), "role": "fiscaliste"}})
        blocked = [
            # drill-down from the annual-accounts pages
            "/dashboard/ledger/600",
            "/dashboard/ledger",
            # the by-entity tab is NOT in the allowed set (exact-match guards it
            # against the /dashboard/pnl prefix)
            "/dashboard/pnl-by-entity",
            # everything else a normal user or superuser can reach
            "/dashboard/documents",
            "/dashboard/bank",
            "/dashboard/matching",
            "/dashboard/entry/5",
            "/dashboard/journal",
            "/dashboard/vat",
            "/dashboard/sanity",
        ]
        for path in blocked:
            assert is_dashboard_allowed(path, "viewer") is False, f"Should block: {path}"

    def test_fiscaliste_non_dashboard_paths_go_to_the_api_matrix(self, users_file):
        # The dashboard matrix judges /dashboard pages only; every other path
        # is the API role matrix's (tests/test_api_role_matrix.py).
        from komptine.auth import hash_password, is_api_allowed, is_dashboard_allowed, save_users

        save_users({"viewer": {"password": hash_password("pw"), "role": "fiscaliste"}})
        assert is_dashboard_allowed("/reports/balance-sheet", "viewer") is True
        assert is_api_allowed("GET", "/reports/balance-sheet", "viewer") is True
        # The JSON P&L carries the BizTax decisions' texts: not fiscaliste's.
        assert is_api_allowed("GET", "/reports/pnl", "viewer") is False
        assert is_api_allowed("GET", "/journal/entries", "viewer") is False
        assert is_api_allowed("POST", "/accounts", "viewer") is False


# ---------------------------------------------------------------------------
# DB-backed sessions (stateful, revocable)
# ---------------------------------------------------------------------------


@pytest.fixture()
def sessions_conn():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    apply_schema(conn)
    yield conn
    conn.close()


class TestSessions:
    """Session lifecycle: create/verify/revoke/list, user-store coupling."""

    def _mkuser(self, users_file, name="alice", role="superuser"):
        from komptine.auth import hash_password, save_users

        save_users({name: {"password": hash_password("pw"), "role": role}})

    def test_create_and_verify(self, users_file, sessions_conn):
        from komptine.auth import create_session, verify_session

        self._mkuser(users_file)
        token = create_session(sessions_conn, "alice", ip="1.2.3.4", user_agent="pytest")
        assert verify_session(sessions_conn, token) == "alice"
        row = sessions_conn.execute("SELECT * FROM sessions").fetchone()
        assert row["username"] == "alice"
        assert row["ip"] == "1.2.3.4"
        assert row["user_agent"] == "pytest"
        # only the hash is stored, never the plaintext
        assert token not in (row["token_hash"] or "")
        assert row["expires_at"] > row["created_at"]

    def test_garbage_token_rejected(self, users_file, sessions_conn):
        from komptine.auth import verify_session

        self._mkuser(users_file)
        assert verify_session(sessions_conn, "not-a-token") is None

    def test_revoked_session_rejected(self, users_file, sessions_conn):
        from komptine.auth import create_session, revoke_session, verify_session

        self._mkuser(users_file)
        token = create_session(sessions_conn, "alice")
        sid = sessions_conn.execute("SELECT id FROM sessions").fetchone()["id"]
        revoke_session(sessions_conn, sid)
        assert verify_session(sessions_conn, token) is None

    def test_expired_session_rejected(self, users_file, sessions_conn):
        from komptine.auth import create_session, verify_session

        self._mkuser(users_file)
        token = create_session(sessions_conn, "alice")
        sessions_conn.execute("UPDATE sessions SET expires_at = datetime('now', '-1 day')")
        sessions_conn.commit()
        assert verify_session(sessions_conn, token) is None

    def test_deleted_user_session_rejected(self, users_file, sessions_conn):
        # mirrors validate_bearer_token: removing the user kills the session
        from komptine.auth import create_session, save_users, verify_session

        self._mkuser(users_file)
        token = create_session(sessions_conn, "alice")
        save_users({})
        assert verify_session(sessions_conn, token) is None

    def test_revoke_by_token_is_idempotent(self, users_file, sessions_conn):
        from komptine.auth import create_session, revoke_session_by_token, verify_session

        self._mkuser(users_file)
        token = create_session(sessions_conn, "alice")
        revoke_session_by_token(sessions_conn, token)
        revoke_session_by_token(sessions_conn, token)  # no error on second call
        revoke_session_by_token(sessions_conn, "unknown-token")  # nor on unknown
        assert verify_session(sessions_conn, token) is None

    def test_revoke_ownership_enforced(self, users_file, sessions_conn):
        from komptine.auth import create_session, hash_password, revoke_session, save_users

        save_users(
            {
                "alice": {"password": hash_password("pw"), "role": "superuser"},
                "bob": {"password": hash_password("pw"), "role": "user"},
            }
        )
        create_session(sessions_conn, "alice")
        sid = sessions_conn.execute("SELECT id FROM sessions").fetchone()["id"]
        with pytest.raises(ValueError):
            revoke_session(sessions_conn, sid, username="bob")

    def test_revoke_all_spares_excepted(self, users_file, sessions_conn):
        from komptine.auth import (
            create_session,
            get_session_id,
            revoke_all_sessions,
            verify_session,
        )

        self._mkuser(users_file)
        keep = create_session(sessions_conn, "alice")
        kill1 = create_session(sessions_conn, "alice")
        kill2 = create_session(sessions_conn, "alice")
        keep_id = get_session_id(sessions_conn, keep)
        assert revoke_all_sessions(sessions_conn, "alice", except_id=keep_id) == 2
        assert verify_session(sessions_conn, keep) == "alice"
        assert verify_session(sessions_conn, kill1) is None
        assert verify_session(sessions_conn, kill2) is None

    def test_list_sessions_active_only(self, users_file, sessions_conn):
        from komptine.auth import create_session, list_sessions, revoke_all_sessions

        self._mkuser(users_file)
        create_session(sessions_conn, "alice", ip="9.9.9.9")
        create_session(sessions_conn, "alice")
        assert len(list_sessions(sessions_conn, "alice")) == 2
        revoke_all_sessions(sessions_conn, "alice")
        assert list_sessions(sessions_conn, "alice") == []

    def test_set_password_preserves_role(self, users_file):
        from komptine.auth import (
            authenticate_user,
            get_user_role,
            hash_password,
            save_users,
            set_password,
        )

        save_users({"carol": {"password": hash_password("old-password"), "role": "user"}})
        set_password("carol", "new-password-123")
        assert authenticate_user("carol", "new-password-123") is True
        assert authenticate_user("carol", "old-password") is False
        assert get_user_role("carol") == "user"

    def test_set_password_unknown_user(self, users_file):
        from komptine.auth import save_users, set_password

        save_users({})
        with pytest.raises(ValueError):
            set_password("ghost", "whatever-password")


class TestAccountPage:
    """End-to-end: login creates a DB session; /dashboard/account manages it."""

    @pytest.fixture
    def account_app(self, tmp_path, monkeypatch):
        import sqlite3

        from komptine.api import create_app
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "account_mw.db"

        def fake(*_args, **_kwargs):
            conn = sqlite3.connect(str(db_file))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        conn.commit()
        conn.close()

        save_users(
            {
                "boss": {"password": hash_password("pw"), "role": "superuser"},
                "norm": {"password": hash_password("pw"), "role": "user"},
            }
        )
        return create_app(), fake

    @pytest.fixture
    def client(self, account_app):
        from fastapi.testclient import TestClient

        app, _fake = account_app
        with TestClient(app, base_url="https://testserver") as c:
            yield c

    def _login(self, client, username="boss", password="pw"):
        r = client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        assert r.status_code == 302, r.text
        token = r.cookies.get("komptine_session")
        assert token
        return token

    def test_login_creates_session_row(self, client, account_app):
        _app, fake = account_app
        self._login(client)
        conn = fake()
        row = conn.execute("SELECT * FROM sessions").fetchone()
        conn.close()
        assert row is not None
        assert row["username"] == "boss"
        assert row["revoked_at"] is None
        assert row["user_agent"]  # captured from the request

    def test_session_cookie_authenticates(self, client):
        self._login(client)
        r = client.get("/dashboard/account")
        assert r.status_code == 200
        assert "Active sessions" in r.text
        assert "this session" in r.text

    def test_logout_revokes_server_side(self, client, account_app):
        _app, fake = account_app
        token = self._login(client)
        # A link cannot log out: only the form's POST does.
        linked = client.get("/logout", follow_redirects=False)
        assert linked.status_code == 302 and linked.headers["location"] == "/dashboard/"
        assert client.get("/dashboard/account", follow_redirects=False).status_code == 200
        client.post("/logout", follow_redirects=False)
        # replaying the stolen/copied token must fail: the row is revoked
        client.cookies.set("komptine_session", token)
        r = client.get("/dashboard/account", follow_redirects=False)
        assert r.status_code == 302
        assert r.headers["location"] == "/login"
        conn = fake()
        row = conn.execute("SELECT revoked_at FROM sessions").fetchone()
        conn.close()
        assert row["revoked_at"] is not None

    def test_account_allowed_for_normal_user(self, client):
        self._login(client, "norm")
        r = client.get("/dashboard/account")
        assert r.status_code == 200

    def test_change_password_wrong_current(self, client, account_app):
        self._login(client)
        r = client.post(
            "/dashboard/account/change-password",
            data={
                "current_password": "wrong",
                "new_password": "a-long-new-password",
                "confirm_password": "a-long-new-password",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "error=" in r.headers["location"]
        from komptine.auth import authenticate_user

        assert authenticate_user("boss", "pw") is True  # unchanged

    def test_change_password_revokes_other_sessions(self, account_app):
        from fastapi.testclient import TestClient

        from komptine.auth import authenticate_user

        app, fake = account_app
        with (
            TestClient(app, base_url="https://testserver") as phone,
            TestClient(app, base_url="https://testserver") as laptop,
        ):
            phone_token = self._login(phone)
            self._login(laptop)
            r = laptop.post(
                "/dashboard/account/change-password",
                data={
                    "current_password": "pw",
                    "new_password": "a-long-new-password",
                    "confirm_password": "a-long-new-password",
                },
                follow_redirects=False,
            )
            assert r.status_code == 303
            assert "msg=" in r.headers["location"]
            # password changed in the user store
            assert authenticate_user("boss", "a-long-new-password") is True
            assert authenticate_user("boss", "pw") is False
            # the changing session survives; the other is cut off
            assert laptop.get("/dashboard/account").status_code == 200
            phone.cookies.set("komptine_session", phone_token)
            r = phone.get("/dashboard/account", follow_redirects=False)
            assert r.status_code == 302

    def test_change_password_too_short(self, client):
        self._login(client)
        r = client.post(
            "/dashboard/account/change-password",
            data={
                "current_password": "pw",
                "new_password": "short",
                "confirm_password": "short",
            },
            follow_redirects=False,
        )
        assert "error=" in r.headers["location"]

    def test_revoke_other_session_by_id(self, account_app):
        from fastapi.testclient import TestClient

        app, fake = account_app
        with (
            TestClient(app, base_url="https://testserver") as phone,
            TestClient(app, base_url="https://testserver") as laptop,
        ):
            phone_token = self._login(phone)
            self._login(laptop)
            conn = fake()
            ids = [r["id"] for r in conn.execute("SELECT id FROM sessions ORDER BY id")]
            conn.close()
            phone_sid = ids[0]
            r = laptop.post(
                f"/dashboard/account/sessions/{phone_sid}/revoke", follow_redirects=False
            )
            assert r.status_code == 303
            phone.cookies.set("komptine_session", phone_token)
            assert phone.get("/dashboard/account", follow_redirects=False).status_code == 302
            # laptop (the revoker) is untouched
            assert laptop.get("/dashboard/account").status_code == 200

    def test_cannot_revoke_someone_elses_session(self, account_app):
        from fastapi.testclient import TestClient

        app, fake = account_app
        with (
            TestClient(app, base_url="https://testserver") as boss_c,
            TestClient(app, base_url="https://testserver") as norm_c,
        ):
            self._login(boss_c, "boss")
            self._login(norm_c, "norm")
            conn = fake()
            boss_sid = conn.execute("SELECT id FROM sessions WHERE username = 'boss'").fetchone()[
                "id"
            ]
            conn.close()
            r = norm_c.post(
                f"/dashboard/account/sessions/{boss_sid}/revoke", follow_redirects=False
            )
            assert "error=" in r.headers["location"]
            # boss session still alive
            assert boss_c.get("/dashboard/account").status_code == 200


def test_the_users_file_is_replaced_whole_and_private(tmp_path, monkeypatch):
    """A failed write leaves the old file, never half a file; the file is its owner's alone."""
    import json
    import os

    from komptine import auth

    path = tmp_path / "users.json"
    auth.save_users({"anna": {"password": "h1", "role": "user"}}, path)
    assert auth.load_users(path) == {"anna": {"password": "h1", "role": "user"}}
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", broken)
    with pytest.raises(OSError, match="disk full"):
        auth.save_users({"bob": {"password": "h2", "role": "user"}}, path)
    monkeypatch.undo()

    assert auth.load_users(path) == {"anna": {"password": "h1", "role": "user"}}
    assert [p.name for p in tmp_path.iterdir()] == ["users.json"]  # no temporary file left
